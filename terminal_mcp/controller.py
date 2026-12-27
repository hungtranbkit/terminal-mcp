"""The multi-node controller: composes NodeRegistry + one NodeClient per
registered node + a session-location cache, and exposes the SAME
operations TerminalService already does (terminal_tail/status/send/
create/kill/reopen/...), transparently routed to whichever node actually
holds the named session -- ChatGPT/the dashboard keep saying `mesflow`,
never `dell/mesflow`, unless two nodes genuinely have a same-named
session (see resolve_session below).

Phase A/B guarantee (task item 11): with only the local node registered
(today's exact deployment, nothing else configured), every method here
resolves to the SAME TerminalService instance dashboard.py/mcp_app.py
already use directly -- this class adds routing, never re-implements the
tmux/permission/audit logic TerminalService already owns. A response's
shape is the exact same dict TerminalService would have returned, with
`node_id`/`node_name` merged in (additive only, task item 9's own "nên
include node_id/node_name để debug" -- never a breaking shape change).
"""
from __future__ import annotations

import concurrent.futures
import logging
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import contract, endpoint_policy, fleet_audit, host_metrics

from . import host_metrics
from .fleet_registry_read import NodeSource, matches_query, merge_sources, paginate
from .node_client import LocalNodeClient, NodeClient, NodeClientError, RemoteNodeClient
from .node_models import (
    NODE_ONLINE,
    Node,
)
from .node_health import NodeHealthPolicy, NodeHealthService
from .node_registry import NodeRegistry
from .session_ownership import (ACTIVE as OWNER_ACTIVE, KILLED as OWNER_KILLED,
                                MISSING as OWNER_MISSING, SessionOwnershipStore, epoch_from_iso)
from .session_resource import (ContextPolicy, build_resource_block,
                              parse_session_resources)
from .config import NodeHealthConfig
from .connection_manager import ConnectionManager
from .lease import ResourceLockStore
from .scheduler import PlacementResult, agent_disk_block_reason, choose_node
from .ephemeral_state import ephemeral_state_dir

if TYPE_CHECKING:
    from .core import TerminalService

LOCAL_NODE_ID = "local"
MAX_BOUNDED_NODE_PROBE_SECONDS = 3.0
MIN_BOUNDED_NODE_PROBE_SECONDS = 0.05
# resolve_session under a caller deadline: the fleet health pass may use at most
# this slice; a probe still running falls back to the last-known node state.
RESOLVE_HEALTH_BUDGET_SECONDS = 1.0
RESOLVE_HEALTH_BUDGET_FRACTION = 0.25
# A node-local task label mirror is best-effort and rides on a send/create
# response, so a slow node must not hold that response for the full HTTP
# timeout.
TASK_LABEL_SYNC_TIMEOUT_SECONDS = 3.0

_LOGGER = logging.getLogger(__name__)

#: Default wall-clock ceiling for one fleet-wide fan-out (session listing,
#: node health). Measured live on hp-linux against a five-node fleet: the
#: SERIAL form of terminal_list_sessions took 3.6s-25.4s depending on which
#: node was slow that second, and a router whose whole synchronous budget is
#: 12s therefore spent all of it listing and dispatched zero ticks. A fan-out
#: is naturally max(node) rather than sum(node), and this bounds even that.
DEFAULT_FLEET_FANOUT_BUDGET_SECONDS = 6.0

#: Never fan out with fewer threads than this, and never more: one thread per
#: node is the whole point, and a fleet of three does not want a pool of
#: thirty-two sitting idle.
_MIN_FANOUT_WORKERS = 1
_MAX_FANOUT_WORKERS = 16


def _fanout(work, *, budget_seconds: float | None, label: str, wait_for_all: bool = False):
    """Run one callable per node concurrently, bounded by ONE wall clock.

    `work` is a sequence of (key, callable) pairs. Returns
    {key: (ok, value_or_exception)} -- a key whose callable had not finished
    when the budget ran out comes back as (False, TimeoutError(...)) rather
    than being waited on, because the caller's own deadline is the thing this
    exists to protect. The unfinished future is abandoned, not cancelled: a
    node round-trip already in flight will complete harmlessly in its thread
    and its result is simply not used.

    SERIAL IS THE BUG THIS REPLACES. Fanning out does not make any single node
    faster; it stops the SLOWEST node from being added to every other node's
    time. That is the difference between a bounded routing decision and one
    whose cost is the sum of the fleet.

    `wait_for_all=True` drops the wall clock entirely (budget_seconds is
    ignored): every callable is waited on until it returns or raises. That is
    for callers whose serial predecessor had NO budget -- each node call is
    then bounded only by its own client timeout, exactly as before, and the
    fan-out changes the cost from sum(node) to max(node) without turning a
    slow-but-answering node into a timeout it never used to be.
    """
    items = list(work)
    if not items:
        return {}
    if len(items) == 1:
        # One node is the overwhelmingly common single-host deployment. A
        # thread pool for it would be pure overhead and would also change the
        # thread the local TerminalService is touched from, so it is run
        # inline exactly as it always was.
        key, call = items[0]
        try:
            return {key: (True, call())}
        except Exception as exc:  # noqa: BLE001 -- normalised for the caller
            return {key: (False, exc)}
    workers = max(_MIN_FANOUT_WORKERS, min(_MAX_FANOUT_WORKERS, len(items)))
    deadline = None if wait_for_all else time.monotonic() + float(
        budget_seconds if budget_seconds is not None else DEFAULT_FLEET_FANOUT_BUDGET_SECONDS)
    results: dict[Any, tuple[bool, Any]] = {}
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers,
                                                     thread_name_prefix=f"fleet-{label}")
    try:
        pending = {executor.submit(call): key for key, call in items}
        while pending:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            done, _not_done = concurrent.futures.wait(
                list(pending), timeout=remaining,
                return_when=concurrent.futures.FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                key = pending.pop(future)
                try:
                    results[key] = (True, future.result())
                except Exception as exc:  # noqa: BLE001 -- one node never breaks the fan-out
                    results[key] = (False, exc)
        for future, key in pending.items():
            future.cancel()
            results[key] = (False, TimeoutError(
                f"node did not answer within the {budget_seconds or DEFAULT_FLEET_FANOUT_BUDGET_SECONDS}s "
                f"fleet {label} budget"))
    finally:
        # Never block on an abandoned in-flight node call: shutdown(wait=True)
        # here would re-introduce exactly the unbounded wait the budget exists
        # to remove.
        executor.shutdown(wait=False, cancel_futures=True)
    return results


class _SessionReadFanout:
    """Bound overlapping fleet listings without sharing results or write capacity."""

    def __init__(self) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=_MAX_FANOUT_WORKERS, thread_name_prefix="fleet-read")
        self._ready = threading.Condition()
        self._active: set[str] = set()

    def _released(self, node_id: str) -> None:
        with self._ready:
            self._active.remove(node_id)
            self._ready.notify_all()

    def _available(self, node_id: str) -> bool:
        return node_id not in self._active and len(self._active) < _MAX_FANOUT_WORKERS

    @staticmethod
    def _read(call, deadline: float):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("fleet session read deadline expired before RPC")
        return call(remaining)

    def list(self, work, *, budget_seconds: float):
        deadline = time.monotonic() + budget_seconds
        queued = dict(work)
        pending = {}
        results = {}
        with self._ready:
            while queued or pending:
                for node_id, future in list(pending.items()):
                    if future.done():
                        try:
                            results[node_id] = (True, future.result())
                        except Exception as exc:  # noqa: BLE001 -- keep partial fleet results
                            results[node_id] = (False, exc)
                        del pending[node_id]
                if time.monotonic() >= deadline or not (queued or pending):
                    break
                for node_id in list(queued):
                    if not self._available(node_id):
                        continue
                    if time.monotonic() >= deadline:
                        break
                    future = self._pool.submit(self._read, queued.pop(node_id), deadline)
                    self._active.add(node_id)
                    pending[node_id] = future
                    future.add_done_callback(lambda _, key=node_id: self._released(key))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if not any(future.done() for future in pending.values()):
                    self._ready.wait(remaining)
        for node_id in queued:
            results[node_id] = (False, TimeoutError("fleet session read admission deadline expired"))
        for node_id in pending:
            results[node_id] = (False, TimeoutError("node did not answer within the fleet session read budget"))
        return results


@dataclass
class SessionLocation:
    node_id: str
    cached_at: float


# Fields that carry pane text and therefore must be re-redacted here.
_OUTPUT_FIELDS = ("output", "last_output")


def _reredact(result: dict[str, Any]) -> dict[str, Any]:
    """Redact a routed result again, on THIS controller, before it leaves.

    A remote node redacts with the rules ITS build shipped with. On this
    fleet four of five node agents run an older release -- audited 2026-09-12,
    contract_version 0 against the controller's 1 -- so trusting a node's
    sanitizer means the weakest build in the fleet decides what leaves the
    controller. Re-running the current rules here costs one pass over text we
    already hold and removes that dependency entirely.

    Idempotent: redacting already-redacted text is a no-op, so a modern node
    is not penalised and `<REDACTED>` never nests.
    """
    if not isinstance(result, dict):
        return result
    from .core import _public_report, _REDACTION_TELEMETRY
    from .redaction import redact_output, redaction_marker

    for field in _OUTPUT_FIELDS:
        value = result.get(field)
        if not isinstance(value, str) or not value:
            continue
        text, report = redact_output(value)
        _REDACTION_TELEMETRY.observe(report)
        if report.get("redactions") or report.get("credential_files"):
            marker = redaction_marker(report)
            # Only append a marker the node did not already add, so a hop
            # through the controller does not stack two of them.
            if marker and "[REDACTED]" not in text:
                text = text + "\n" + marker
            existing = result.get("redaction") or {}
            merged = _public_report(report)
            if isinstance(existing, dict) and existing.get("values_redacted"):
                merged["values_redacted"] += int(existing.get("values_redacted") or 0)
                merged["redacted_by_node"] = True
            result["redaction"] = merged
        result[field] = text
    return result


class ControllerService:
    def __init__(self, registry: NodeRegistry, *, local_node_id: str = LOCAL_NODE_ID,
                local_client: NodeClient | None = None, local_display_name: str = "Local",
                local_hostname: str | None = None, local_workspace_root: str = "/",
                node_health_config: NodeHealthConfig | None = None,
                node_health: NodeHealthService | None = None,
                session_health: Any = None,
                ownership: SessionOwnershipStore | None = None,
                remote_client_factory: Callable[..., NodeClient] | None = None) -> None:
        self.registry = registry
        # How every remote node's client is built. The default is the full
        # RemoteNodeClient. The public read-only observer passes
        # observer_nodes.read_only_remote_client instead, so no client this
        # controller ever holds for a remote node can send input, create,
        # kill or write -- the guarantee holds at construction, not by the
        # observer remembering which controller methods it calls.
        self._remote_client_factory = remote_client_factory or RemoteNodeClient
        self.local_client = local_client
        # Durable positive ownership (session_ownership.py): the routing
        # evidence that survives cache expiry, a failed listing and a
        # controller restart. Lives next to nodes.db, like leases.db.
        self.ownership = ownership or SessionOwnershipStore(registry.path.with_name("session_ownership.db"))
        # TMCP-SESSION-HEALTH-001: thresholds for the controller-side
        # enrichment below (_with_resource_health). Taken from THIS process's
        # own AppConfig via the local client when not passed explicitly, so a
        # deployment that customizes session_health gets the same policy on
        # the remote path as on the local one, with no new argument at any
        # existing call site.
        resolved_health = session_health
        if resolved_health is None:
            app_config = getattr(getattr(local_client, "terminal", None), "config", None)
            resolved_health = getattr(app_config, "session_health", None)
        self.session_health = resolved_health
        self.local_node_id = local_node_id
        self.local_workspace_root = local_workspace_root
        self._clients: dict[str, NodeClient] = {}
        self._session_reads = _SessionReadFanout()
        self._session_location_cache: dict[str, SessionLocation] = {}
        # Rename Session feature: old_bare_name -> current_bare_name, so a
        # stale caller (an old dashboard tab, a bookmarked binding call)
        # still resolves instead of a flat SESSION_NOT_FOUND right after a
        # rename -- see resolve_session's own use of this below. Kept
        # in-memory only, same lifetime posture as _session_location_cache
        # itself (also never persisted): a controller restart loses the
        # redirect, not any real data -- every store that actually OWNS
        # session-keyed data (queue/integration/bindings/grants/session_
        # registry) already got the rename written to disk by
        # rename_session below, so nothing is lost, a caller just has to
        # use the current name again after a restart instead of the old one.
        self._rename_aliases: dict[str, str] = {}
        # Cache TTL: short enough that a session created/killed/moved
        # elsewhere is noticed quickly, long enough that a chatty MCP
        # client (many tool calls in a row for the same session) doesn't
        # re-probe every node on every single call.
        self.session_cache_ttl_seconds = 20.0
        self.node_health = node_health or NodeHealthService(
            registry, ResourceLockStore(registry.path.with_name("leases.db")),
            node_health_config or NodeHealthConfig(),
        )
        self.connection_manager = ConnectionManager()

        if local_client is not None:
            self._clients[local_node_id] = local_client
        import socket
        hostname = local_hostname or socket.gethostname()
        self.registry.register(local_node_id, display_name=local_display_name, hostname=hostname, endpoint="local")
        self.retire_legacy_local_node()

    def retire_legacy_local_node(self) -> dict[str, Any]:
        """Drop the placeholder `local` node row once this controller is named.

        A controller that has never been given an identity registers itself as
        `local`. Naming it later (TERMINAL_MCP_LOCAL_NODE_ID=hp-linux) writes a
        SECOND row and leaves the first one behind for good -- nothing else in
        the system ever deletes a node. Found live on hp-linux (2026-09-20):

            hp-linux  online   endpoint=local
            local     offline  endpoint=local   "heartbeat is not fresh"

        That ghost is not cosmetic. It is permanently OFFLINE (nothing
        heartbeats it), so it is a standing blocker in every node-health
        summary; it is a node with no client, so any session resolution that
        lands on it answers NODE_UNREACHABLE/BACKEND_UNAVAILABLE rather than
        routing to the real local node; and it inflates the fleet fan-out with
        a node that can never answer.

        REFUSES to touch anything that could be real. Only a row whose id is
        exactly the placeholder, whose endpoint is the local sentinel, that is
        NOT this controller's own id and that has no client registered for it
        is removed -- so a deployment that genuinely calls its local node
        `local` (every single-host install) is completely unaffected, and a
        REMOTE node someone happened to name `local` keeps its endpoint and is
        left alone.
        """
        if self.local_node_id == LOCAL_NODE_ID:
            return {"retired": False, "reason": "this controller IS the local node"}
        if LOCAL_NODE_ID in self._clients:
            return {"retired": False, "reason": "a client is registered for it"}
        try:
            ghost = self.registry.get(LOCAL_NODE_ID)
        except Exception:  # noqa: BLE001 -- never block startup on registry repair
            _LOGGER.exception("controller: could not read the legacy local node row")
            return {"retired": False, "reason": "registry unreadable"}
        if ghost is None:
            return {"retired": False, "reason": "no legacy row"}
        if (ghost.endpoint or "") != "local":
            return {"retired": False, "reason": f"endpoint is {ghost.endpoint!r}, not the local sentinel"}
        try:
            removed = self.registry.deregister(LOCAL_NODE_ID)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("controller: could not retire the legacy local node row")
            return {"retired": False, "reason": "deregister failed"}
        if removed:
            _LOGGER.info("controller: retired the legacy %r node row; this controller is %r",
                         LOCAL_NODE_ID, self.local_node_id)
        return {"retired": bool(removed), "local_node_id": self.local_node_id}

    # -- node registration (remote nodes) ---------------------------------

    def register_remote_node(self, node_id: str, *, display_name: str, hostname: str, endpoint: str,
                             token: str, max_sessions: int | None = None,
                             timeout: float = 10.0, allow_public_http: bool = False,
                             self_heal_enabled: bool = False,
                             self_heal_action: str = "none") -> None:
        """Raises EndpointPolicyError for an endpoint this controller must
        not send a bearer token to.

        This is the chokepoint on purpose: config, dashboard connect routes,
        onboarding and startup re-hydration all arrive here. Execution-health
        policy is additive and never bypasses endpoint validation.
        """
        endpoint_policy.validate_node_endpoint(endpoint, context=f"node {node_id!r} endpoint",
                                               allow_public_http=allow_public_http)
        self.registry.register(node_id, display_name=display_name, hostname=hostname, endpoint=endpoint,
                               auth_token_ref=f"node:{node_id}", max_sessions=max_sessions)
        self._clients[node_id] = self._remote_client_factory(endpoint, token, timeout=timeout)
        self.node_health.set_policy(node_id, NodeHealthPolicy(
            self_heal_enabled=self_heal_enabled, self_heal_action=self_heal_action))

    def node_repo_evidence(self, node_id: str, cwd: str) -> dict[str, Any] | None:
        """Read-only repo evidence for ``cwd`` on ``node_id`` through that node's
        own client (the same /v1/repo-evidence probe create_session uses).
        None when the node has no client or cannot answer -- never a guess."""
        client = self._clients.get(node_id)
        if client is None:
            return None
        try:
            result = client.repo_evidence(cwd)
        except Exception:  # noqa: BLE001 -- unavailable evidence is None, not a value
            return None
        return result if isinstance(result, dict) else None

    def _note_transport_failure(self, node_id: str, client: Any, exc: NodeClientError) -> None:
        """Feed a routed operation's network failure into node health so the
        next list_nodes agrees with what create/send just saw. HTTP-level
        answers (4xx/5xx) are the agent responding, not a reachability fact."""
        if node_id == self.local_node_id or getattr(exc, "http_status", None) is not None:
            return
        try:
            node = self.registry.get(node_id)
            if node is not None:
                self.node_health.record_operation_failure(node, client, exc)
        except Exception:  # noqa: BLE001 -- bookkeeping must never mask the real error
            _LOGGER.debug("controller: could not record transport failure for %s", node_id, exc_info=True)

    def client_for(self, node_id: str) -> NodeClient | None:
        return self._clients.get(node_id)

    def update_remote_token(self, node_id: str, token: str | None) -> bool:
        """Swap the credential this controller PRESENTS to a node agent.

        The outbound half of token rotation (blg_a3cc401d8275): the
        registry row, endpoint and every other piece of that node's
        configuration stay exactly as they are -- only the bearer token
        changes. `None` clears it, which is what revocation needs: a
        refused credential must stop being used in both directions, not
        just the inbound one.

        Returns False when this controller holds no client for the node
        (nothing to update), so a caller can tell "changed" from
        "nothing there" instead of assuming."""
        client = self._clients.get(node_id)
        setter = getattr(client, "set_token", None)
        if client is None or setter is None:
            return False
        setter(token or "")
        return True

    # -- local self-heartbeat ----------------------------------------------
    # No background thread: cheap enough (a few /proc reads + one
    # shutil.disk_usage call) to compute fresh at the top of any route/
    # tool call that is about to make a scheduling or dashboard-rendering
    # decision -- see refresh_local_heartbeat's own callers below and in
    # dashboard.py/mcp_app.py. A remote node's heartbeat, by contrast,
    # MUST be push-based (task item 2) -- see node_agent.py.
    def refresh_local_heartbeat(self, *, tmux_session_count: int, agent_counts: dict[str, int],
                                agent_types: tuple[str, ...], agent_version: str | None) -> Node | None:
        from .capability_probe import probe_capabilities
        metrics = host_metrics.collect(workspace_path=self.local_workspace_root)
        return self.registry.heartbeat(
            self.local_node_id, metrics=metrics, tmux_session_count=tmux_session_count,
            agent_counts=agent_counts, agent_types=agent_types, agent_version=agent_version,
            labels=(), latency_ms=0.0,
            # The local node probes itself the same way a remote agent does.
            capabilities=probe_capabilities(),
            # ...and reports the SAME protocol generation a remote agent does.
            # Without this the controller's own node read as legacy v0, which
            # is both wrong and the most confusing possible starting point for
            # diagnosing a real skew elsewhere.
            **contract.describe_for_heartbeat(),
        )

    def receive_remote_heartbeat(self, node_id: str, *, metrics: host_metrics.NodeMetrics,
                                 tmux_session_count: int, agent_counts: dict[str, int],
                                 agent_types: tuple[str, ...], agent_version: str | None,
                                 labels: tuple[str, ...], platform: str = "linux",
                                 capabilities: tuple[str, ...] = (),
                                 contract_version: int = 0,
                                 contract_capabilities: tuple[str, ...] = (),
                                 session_backend: str = "tmux", shell_capabilities: tuple[str, ...] = (),
                                 wsl_available: bool = False) -> Node | None:
        """Called by the heartbeat-receiving HTTP route (dashboard.py) once
        the pushing node agent's bearer token has already been verified
        against this node_id -- this method itself does no auth, it
        trusts its caller entirely, exactly like every other internal
        TerminalService-shaped method in this project. platform/
        session_backend/shell_capabilities/wsl_available (multi-node
        Windows support) are whatever the pushing node agent itself
        reported -- this method never infers or overrides them (the
        registry normalises `darwin`/`macos` spelling on write; that is
        a rename of one reported value, not an inference of a new one)."""
        return self.registry.heartbeat(node_id, metrics=metrics, tmux_session_count=tmux_session_count,
                                       agent_counts=agent_counts, agent_types=agent_types,
                                       agent_version=agent_version, labels=labels, platform=platform,
                                       session_backend=session_backend, shell_capabilities=shell_capabilities,
                                       wsl_available=wsl_available, capabilities=capabilities,
                                       contract_version=contract_version,
                                       contract_capabilities=contract_capabilities)

    def describe_session_permissions(self, session: str) -> dict[str, Any]:
        """Routed to the session's HOME NODE, which is authoritative for its
        grants. No second copy is kept here: a cached permission is a
        permission that can be wrong at exactly the wrong moment."""
        return self._route(session, "describe_permissions", lambda client, name: client.describe_permissions(name))

    def set_session_permissions(self, session: str, *, read: bool | None = None,
                                input: bool | None = None, expected_revision: int | None = None,
                                actor: str | None = None) -> dict[str, Any]:
        return self._route(session, "set_permissions", lambda client, name: client.set_permissions(
            name, read=read, input=input, expected_revision=expected_revision, actor=actor))

    def repair_stale_session_pin(self, session: str, *, actor: str | None = None) -> dict[str, Any]:
        """Re-pin one explicit grant to the session instance that exists now.

        This never invents permissions: it re-applies exactly the stored
        requested read/input booleans, guarded by the revision we just read.
        If the row is not stale it is a no-op.
        """
        current = self.describe_session_permissions(session)
        if "error" in current:
            return current
        if not current.get("stale_identity_pin"):
            return {"session": session, "repaired": False, "reason": "NOT_STALE",
                    "permissions": current}
        requested = current.get("requested") or {}
        if requested.get("read") is None:
            return {"session": session, "repaired": False, "reason": "NO_EXPLICIT_GRANT",
                    "permissions": current}
        repaired = self.set_session_permissions(
            session, read=bool(requested.get("read")), input=bool(requested.get("input")),
            expected_revision=current.get("revision"), actor=actor or "stale-pin-repair",
        )
        if "error" in repaired:
            return repaired
        return {"session": session, "repaired": not bool(repaired.get("stale_identity_pin")),
                "reason": "REPinned" if not repaired.get("stale_identity_pin") else "STILL_STALE",
                "permissions": repaired}

    def fleet_environment(self, roles: tuple[str, ...] = ("node",)) -> dict[str, Any]:
        """Ask every node what it is missing, in one pass.

        The point is to stop discovering at failover time that a surviving
        node has no Claude login or no Tailscale. A node that cannot answer is
        reported as UNAVAILABLE with the reason -- never as passing, and never
        as a hard error that hides the nodes that DID answer. A node running a
        build older than the environment audit is exactly that case, and says
        so, which is itself the signal that it needs converging.
        """
        report: list[dict[str, Any]] = []
        for node in self.list_nodes():
            entry: dict[str, Any] = {"node_id": node.id, "status": node.status,
                                     "contract_version": node.contract_version}
            client = self._clients.get(node.id)
            if client is None:
                entry.update({"environment": None, "failover_ready": False,
                              "detail": "no client configured for this node"})
                report.append(entry)
                continue
            try:
                result = client.environment(roles)
            except Exception as exc:  # noqa: BLE001 -- one unreachable node must not hide the rest
                entry.update({"environment": None, "failover_ready": False,
                              "detail": f"environment audit unavailable: {type(exc).__name__}: {exc}"})
                report.append(entry)
                continue
            if not isinstance(result, dict) or "checks" not in result:
                entry.update({"environment": None, "failover_ready": False,
                              "detail": "node did not return an environment audit "
                                        "(it predates this build -- converge it first)"})
                report.append(entry)
                continue
            entry.update({"environment": result,
                          "failover_ready": bool(result.get("failover_ready")),
                          "missing_failover_auth": result.get("missing_failover_auth", []),
                          "blocking": result.get("blocking", []),
                          "profile_fingerprint": result.get("profile_fingerprint")})
            report.append(entry)

        ready = [e["node_id"] for e in report if e["failover_ready"]]
        return {
            "nodes": report,
            "failover_ready_nodes": ready,
            # The number the M910-off gate actually turns on: how many nodes
            # could carry the fleet if this controller went away.
            "failover_ready_count": len(ready),
        }

    def refresh_node_capabilities(self, node_id: str) -> dict[str, Any]:
        """Ask one node to re-probe launchers and update only capabilities.

        This is intentionally separate from heartbeat metrics: a user-level
        Windows PATH may change while the node remains healthy, and a
        capability refresh must not manufacture a new liveness sample.
        """
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": "no client"}
        try:
            result = client.refresh_capabilities()
        except NodeClientError as exc:
            return {"error": "CAPABILITY_REFRESH_UNAVAILABLE", "node_id": node_id, "detail": str(exc)}
        if "error" in result:
            return {**result, "node_id": node_id}
        agent_types = tuple(result.get("agent_types") or ())
        node = self.registry.update_capabilities(node_id, agent_types=agent_types,
                                                 agent_version=result.get("agent_version"))
        if node is None:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        return {"ok": True, "node_id": node_id, "agent_types": list(agent_types),
                "launcher_paths": result.get("launcher_paths") or {}}

    # -- session location resolution ---------------------------------------

    def invalidate_session_location(self, session: str) -> None:
        self._session_location_cache.pop(session, None)

    def _cache_listed_locations(self, listings: dict[str, set[str]], *, now: float) -> None:
        """Cache every bare name found on exactly ONE of these node listings.

        `listings` must hold only COMPLETE listings (node answered with an
        inventory); error/timeout answers prove nothing and are never passed.
        Same TTL and posture as resolve_session's own target caching. A name
        on two or more listed nodes is never cached, and any existing entry
        for it is evicted, so the next bare-name call re-probes and reports
        AMBIGUOUS_SESSION instead of being masked by a stale single-node
        entry. Absence is not evidence (a node may not have been listed), so
        nothing is evicted for a name that simply is not present.

        Why: production HP (release-9c04498fae4b, 2026-12-27) measured
        list_sessions ~1s then inspect of 8 bare names cold 14.2s vs 266ms
        warm -- the cache was per name and only filled by a full fleet
        probe per name, even right after a listing that had already seen
        every one of them.
        """
        seen_on: dict[str, list[str]] = {}
        for node_id, names in listings.items():
            for name in names:
                if isinstance(name, str) and name:
                    seen_on.setdefault(name, []).append(node_id)
        for name, node_ids in seen_on.items():
            if len(node_ids) == 1:
                self._session_location_cache[name] = SessionLocation(node_id=node_ids[0], cached_at=now)
            else:
                self._session_location_cache.pop(name, None)

    def resolve_session(self, session: str, *, now: float | None = None,
                        timeout_seconds: float | None = None) -> dict[str, Any]:
        """Returns {"node_id": ..., "client": ...} or {"error": ...}.
        `node/session` qualified names are checked first (never ambiguous
        by construction); a bare name is resolved via the location cache,
        falling back to probing every ONLINE node's own session list on a
        cache miss. Two nodes genuinely holding the same bare name is
        reported as AMBIGUOUS_SESSION -- never routed by guessing (task
        item 3's own explicit requirement).

        SESSION_NOT_FOUND means "every node answered and none has it".
        SESSION_LOCATION_UNKNOWN means "the nodes that answered do not have
        it, and some node could not be asked" -- see the block below for the
        live failure that distinction fixes."""
        now = time.monotonic() if now is None else now
        deadline = None
        if timeout_seconds is not None:
            if timeout_seconds <= 0:
                return {"error": "RESOLUTION_TIMEOUT", "session": session}
            deadline = time.monotonic() + float(timeout_seconds)
        if "/" in session:
            node_id, _, bare = session.partition("/")
            # Backward compatibility: persisted/UI-qualified targets may still
            # use the historical local/<session> form after the controller has
            # migrated to a canonical local node id (for example hp-linux).
            # Treat local as an alias only; never re-register a duplicate node.
            if node_id == LOCAL_NODE_ID and self.local_node_id != LOCAL_NODE_ID:
                node_id = self.local_node_id
            node = (self.node_status(node_id) if deadline is None else self.node_status_bounded(
                node_id, budget_seconds=min(RESOLVE_HEALTH_BUDGET_SECONDS,
                                            RESOLVE_HEALTH_BUDGET_FRACTION * float(timeout_seconds))))
            if node is None:
                return {"error": "NODE_NOT_FOUND", "node_id": node_id}
            # The controller has an in-process client for its own local node;
            # a stale heartbeat must not make that directly reachable client
            # unroutable (notably during startup/tests and immediately after
            # canonical local-id migration). Remote nodes still require ONLINE.
            if node.status != NODE_ONLINE and node_id != self.local_node_id:
                return {"error": "NODE_UNREACHABLE", "node_id": node_id,
                        "health_state": node.health_state,
                        "detail": node.last_error or "node execution health is not OK"}
            return {"node_id": node_id, "session": bare}

        cached = self._session_location_cache.get(session)
        if cached is not None and (now - cached.cached_at) < self.session_cache_ttl_seconds:
            return {"node_id": cached.node_id, "session": session}

        found_on: list[str] = []
        probed_ok: set[str] = set()
        # Nodes this pass could NOT look inside. Previously all three of these
        # `continue`s were silent, so an incomplete probe was indistinguishable
        # from a complete one -- see the SESSION_NOT_FOUND block below for the
        # real failure that produced.
        unprobed: list[dict[str, str]] = []
        complete_listings: dict[str, set[str]] = {}
        # Exceptions other than NodeClientError propagated out of the old
        # serial unbounded loop; the fan-out captures them, so they are
        # re-raised below to keep that behaviour.
        reraise_unexpected = deadline is None
        if deadline is None:
            nodes = self.list_nodes()
            # Unbounded probe, now fanned out. Measured on production HP
            # (release-9c04498fae4b, 2026-12-27): this loop listed each online
            # node one after another (~2s per bare name on a 7-node fleet),
            # and terminal_batch_inspect resolves every target through here,
            # so 8 cold bare names cost 14.2s (TokenGuard inspect p50 15.28s,
            # threshold 10s). wait_for_all keeps the old "no budget" posture:
            # every node is still bounded only by its own client timeout, so
            # a slow node that answers is still probed, never newly unprobed.
            # One online node still runs inline (_fanout), keeping the local
            # client on the calling thread.
            work = []
            for node in nodes:
                client = self._clients.get(node.id)
                if node.status == NODE_ONLINE and client is not None:
                    work.append((node.id, client.list_sessions))
            listings = _fanout(work, budget_seconds=None, label="resolve", wait_for_all=True)
        else:
            # Caller-owned budget (terminal_status_bounded / supervised
            # observation). Live dt_cd02570022ff4dd0 on HP 591b411: the whole
            # 8 s slice was spent here before the owning node's /status was
            # ever called, because list_nodes() ran with NO budget (fleet
            # health fan-out waits up to DEFAULT_FLEET_FANOUT_BUDGET_SECONDS
            # for any node due a probe) and the listings below then ran one
            # node after another. Routing only needs the last-known node
            # state, which list_nodes already returns for a probe that does
            # not finish in time, so health gets a small slice and the
            # listings fan out under the remaining deadline.
            remaining = deadline - time.monotonic()
            if remaining <= MIN_BOUNDED_NODE_PROBE_SECONDS:
                return {"error": "RESOLUTION_TIMEOUT", "session": session}
            nodes = self.list_nodes(budget_seconds=max(
                MIN_BOUNDED_NODE_PROBE_SECONDS,
                min(RESOLVE_HEALTH_BUDGET_SECONDS, remaining * RESOLVE_HEALTH_BUDGET_FRACTION)))
            remaining = deadline - time.monotonic()
            if remaining <= MIN_BOUNDED_NODE_PROBE_SECONDS:
                return {"error": "RESOLUTION_TIMEOUT", "session": session}
            work = []
            for node in nodes:
                client = self._clients.get(node.id)
                if node.status == NODE_ONLINE and client is not None:
                    work.append((node.id, (lambda c=client, r=min(MAX_BOUNDED_NODE_PROBE_SECONDS, remaining):
                                           c.list_sessions(timeout_seconds=r))))
            listings = _fanout(work, budget_seconds=remaining, label="resolve")
        for node in nodes:
            if node.status != NODE_ONLINE:
                unprobed.append({"node_id": node.id, "reason": f"node status={node.status}"})
                continue
            client = self._clients.get(node.id)
            if client is None:
                unprobed.append({"node_id": node.id, "reason": "no client configured for this node"})
                continue
            ok, listing = listings.get(node.id, (False, TimeoutError("no answer")))
            if not ok:
                if reraise_unexpected and not isinstance(listing, NodeClientError):
                    raise listing
                unprobed.append({"node_id": node.id, "reason": f"session listing failed: {listing}"})
                continue
            if not isinstance(listing, dict) or "error" in listing or "sessions" not in listing:
                # An error-shaped answer is not a listing: it proves nothing
                # about absence (e.g. TMUX_ERROR), so the node stays unprobed.
                unprobed.append({"node_id": node.id, "reason": "session listing returned no inventory: "
                                 f"{(listing or {}).get('error') if isinstance(listing, dict) else listing!r}"})
                continue
            probed_ok.add(node.id)
            self._reconcile_ownership(node.id, listing)
            names = {row["name"] for row in listing.get("sessions", [])}
            complete_listings[node.id] = names
            if session in names:
                found_on.append(node.id)
        # Every other unambiguous name this probe saw is cached too: the probe
        # already paid for the whole fleet's inventory, and a batch of N
        # distinct bare names otherwise re-pays it N times.
        self._cache_listed_locations(complete_listings, now=now)

        if not found_on:
            # Rename Session feature: a bare name that was renamed away
            # (no qualified "node/name" was given, so this genuinely
            # wasn't found anywhere just now) may still be a stale
            # caller using the OLD name -- redirect transparently rather
            # than a flat SESSION_NOT_FOUND, exactly once (aliases are
            # collapsed to their final target at rename time, so this
            # never chains more than one hop).
            redirect = self._rename_aliases.get(session)
            if redirect is not None and redirect != session:
                remaining_timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
                resolved = self.resolve_session(redirect, now=now, timeout_seconds=remaining_timeout)
                if "error" not in resolved:
                    resolved = dict(resolved)
                    resolved["redirected_from"] = session
                    return resolved
            # An INCOMPLETE probe may never claim the session does not exist.
            #
            # The real failure (live, this fleet, 2026-09-19): a generic shell
            # session created moments earlier started coming back
            # SESSION_NOT_FOUND from every routed tool, while the session was
            # sitting there perfectly alive on its own node. The location
            # cache holds a positive answer for only session_cache_ttl_seconds
            # (20s); the very next call re-probes, and a re-probe skips any
            # node that is momentarily not ONLINE, has no client, or whose
            # list_sessions call raises -- a remote node's heartbeat is
            # push-based, so a single missed beat or one slow HTTP listing is
            # enough. All three cases then fell into this branch and reported
            # the session as GONE: the one answer a caller cannot recover
            # from, for a node that was merely not looked at.
            #
            # Two honest answers replace it, and neither ever invents a
            # location out of nothing:
            #   * the (now expired) cache entry names a node this pass could
            #     not probe -- that is positive prior evidence the session
            #     lived there and no evidence at all that it has since gone,
            #     so route there and say the location is stale. If it really
            #     is gone, that node's own tmux says so, which is a true
            #     SESSION_NOT_FOUND from the only place that can know.
            #   * otherwise, SESSION_LOCATION_UNKNOWN, carrying exactly which
            #     nodes could not be probed -- the same discipline
            #     terminal_list_sessions already applies with its
            #     `unreachable_nodes`, which is where the wording came from.
            # A probe that DID reach every node and found nothing still
            # reports SESSION_NOT_FOUND, unchanged.
            unprobed_ids = {entry["node_id"] for entry in unprobed}
            # Durable ownership (session_ownership.py) -- the same "known
            # location" argument as the cache below, but it survives TTL
            # expiry and restarts: a known owner that could not be probed is
            # routed to, never forgotten.
            owners = self._owners(session)
            known = [row for row in owners if row.state == OWNER_ACTIVE and row.node_id in unprobed_ids]
            if len(known) > 1:
                return {"error": "AMBIGUOUS_SESSION", "session": session,
                        "nodes": [row.node_id for row in known], "unprobed_nodes": unprobed,
                        "detail": f"session {session!r} is recorded on several nodes that could not be "
                                  f"probed -- use a qualified name like '{known[0].node_id}/{session}'"}
            if known:
                return {"node_id": known[0].node_id, "session": session, "stale_location": True,
                        "known_owner": known[0].public(), "unprobed_nodes": unprobed}
            if cached is not None and cached.node_id in unprobed_ids:
                # Deliberately not re-cached: the original timestamp stays, so
                # the next call re-probes for real instead of pinning a stale
                # location for another full TTL.
                return {"node_id": cached.node_id, "session": session,
                        "stale_location": True, "unprobed_nodes": unprobed}
            # The known owner itself answered and no longer has it: a
            # definite answer about THAT node, with its identity attached --
            # not a lost mapping, whatever other nodes could not be asked.
            confirmed = [row for row in owners if row.node_id in probed_ok
                         and row.state in (OWNER_MISSING, OWNER_KILLED)]
            if confirmed:
                newest = max(confirmed, key=lambda row: row.updated_at)
                deleted = newest.state == OWNER_KILLED
                return {"error": "SESSION_DELETED" if deleted else "SESSION_RUNTIME_MISSING",
                        "session": session, "node_id": newest.node_id, "known_owner": newest.public(),
                        "unprobed_nodes": unprobed,
                        "detail": (f"session {session!r} was explicitly deleted on {newest.node_id!r}"
                                   if deleted else
                                   f"the owning node {newest.node_id!r} answered and no longer runs "
                                   f"{session!r} (its process exited or was killed outside this controller)")}
            if unprobed:
                return {"error": "SESSION_LOCATION_UNKNOWN", "session": session,
                        "unprobed_nodes": unprobed,
                        "detail": f"session {session!r} was not found on any node this call could "
                                  f"probe, and {len(unprobed)} node(s) could not be probed at all "
                                  f"-- the session may still exist on one of them"}
            return {"error": "SESSION_NOT_FOUND", "session": session}
        if len(found_on) > 1:
            return {"error": "AMBIGUOUS_SESSION", "session": session, "nodes": found_on,
                    "detail": f"session {session!r} exists on multiple nodes {found_on!r} -- "
                             f"use a qualified name like '{found_on[0]}/{session}'"}
        self._session_location_cache[session] = SessionLocation(node_id=found_on[0], cached_at=now)
        return {"node_id": found_on[0], "session": session}

    # -- durable ownership helpers (never raise: routing must not break on them) --

    def _owners(self, session: str) -> list[Any]:
        try:
            return self.ownership.owners(session)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("controller: ownership store unreadable for %s", session)
            return []

    def _reconcile_ownership(self, node_id: str, listing: dict[str, Any]) -> None:
        """Apply one COMPLETE node listing to the ownership store."""
        try:
            self.ownership.reconcile_node(node_id, {
                str(row["name"]): epoch_from_iso(row.get("created"))
                for row in listing.get("sessions", []) if isinstance(row, dict) and row.get("name")})
        except Exception:  # noqa: BLE001
            _LOGGER.exception("controller: ownership reconcile failed for node %s", node_id)

    def _tombstone_ownership(self, node_id: str, bare: str, result: dict[str, Any]) -> None:
        receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
        instance = receipt.get("instance")
        created = None
        if isinstance(instance, str) and "@" in instance:
            tail = instance.rsplit("@", 1)[1]
            created = int(tail) if tail.isdigit() else None
        try:
            row = self.ownership.tombstone(bare, node_id, instance_id=instance, created_epoch=created)
            receipt = dict(receipt)
            receipt["controller_ownership"] = row.public()
            result["receipt"] = receipt
        except Exception as exc:  # noqa: BLE001 -- the node already acted; report it
            result.setdefault("warnings", []).append(f"ownership tombstone failed: {exc}")
        self._session_location_cache.pop(bare, None)

    # -- routed operations ---------------------------------------------------
    # Each one: resolve -> get client -> call -> merge node_id/node_name in.
    # A session-not-found/ambiguous resolution short-circuits with the
    # SAME error shape resolve_session already produced, before ever
    # touching a node client.

    def _route(self, session: str, op: str, call) -> dict[str, Any]:
        resolution = self.resolve_session(session)
        if "error" in resolution:
            if op in ("delete", "kill") and resolution.get("error") in ("SESSION_DELETED",
                                                                         "SESSION_RUNTIME_MISSING"):
                # Idempotent delete: the known owner says it is gone. Let the
                # owner answer already_gone and write its own tombstone.
                resolution = {"node_id": resolution["node_id"], "session": resolution["session"]}
            else:
                return resolution
        node_id, bare = resolution["node_id"], resolution["session"]
        context = {key: resolution[key] for key in ("known_owner", "stale_location", "unprobed_nodes")
                   if key in resolution}
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "session": bare,
                    "detail": "no client configured for this node", **context}
        node = self.node_status(node_id)
        if node is None or (node.status != NODE_ONLINE and node_id != self.local_node_id):
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "session": bare,
                    "health_state": node.health_state if node else "UNKNOWN",
                    "detail": (node.last_error if node else None) or "node execution health is not OK",
                    **context}
        try:
            result = call(client, bare)
        except NodeClientError as exc:
            self._note_transport_failure(node_id, client, exc)
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "session": bare, "detail": str(exc),
                    **context}
        if op in ("delete", "kill") and isinstance(result, dict) and "error" not in result:
            self._tombstone_ownership(node_id, bare, result)
        if isinstance(result, dict):
            result.setdefault("node_id", node_id)
            result.setdefault("node_name", node.display_name if node else node_id)
            if "redirected_from" in resolution:
                result.setdefault("redirected_from", resolution["redirected_from"])
            # The call was routed on a last-known (expired) location because
            # the node holding it could not be re-probed. Surfaced so a caller
            # reading a successful result knows the routing decision itself was
            # made on prior evidence, not a fresh listing.
            if resolution.get("stale_location"):
                result.setdefault("stale_location", True)
        return result

    def terminal_tail(self, session: str, lines: int | None = None, *, ansi: bool = False) -> dict[str, Any]:
        return _reredact(self._route(session, "tail",
                                     lambda client, name: client.tail(name, lines, ansi=ansi)))

    def terminal_status(self, session: str) -> dict[str, Any]:
        return self._with_resource_health(
            _reredact(self._route(session, "status",
                                  lambda client, name: client.status(name))))

    def _with_resource_health(self, result: dict[str, Any]) -> dict[str, Any]:
        """Add `resource` to a status payload whose node did not produce one.

        THE CENTRAL HOST DOES THE PARSING. A remote node running an older
        build returns the footer inside `last_output` but no `resource`
        block -- and requiring every node in the fleet to be upgraded before
        the controller can read a number that is already sitting in the
        response it is holding would be a deployment coupling with nothing
        to justify it. So the controller parses what the node sent it. A node
        that DID enrich keeps its own block untouched (checked first), which
        is what makes this forward-compatible rather than a second, competing
        source of truth.

        `git` is deliberately all-null on this path. The cwd in a remote
        payload names a directory on ANOTHER machine; probing it here would
        report THIS host's git state under that path -- exactly the
        confidently-wrong number this feature exists to avoid. Unknown git
        makes the rollover hook refuse (GIT_STATE_UNKNOWN), the safe
        direction. `agent` is null for the same reason: the remote payload
        does not carry the pane's command, and it is never guessed from the
        footer.

        Never raises: a status read must not fail because a footer was odd.
        """
        if not isinstance(result, dict) or "error" in result:
            return result
        if isinstance(result.get("resource"), dict):
            return result
        config = self.session_health
        if config is not None and not getattr(config, "enabled", True):
            return result
        text = result.get("last_output")
        if not isinstance(text, str):
            return result
        try:
            policy = (ContextPolicy(
                watch_percent=config.watch_percent,
                prepare_rollover_percent=config.prepare_rollover_percent,
                finish_rollover_percent=config.finish_rollover_percent,
                checkpoint_only_percent=config.checkpoint_only_percent)
                if config is not None else None)
            result["resource"] = build_resource_block(
                agent=None, parsed=parse_session_resources(text),
                git={"repo": None, "branch": None, "dirty": None},
                checkpoint={"task_id": None, "resume_token": None, "branch": None,
                            "last_commit": None, "conversation_id": None,
                            "worktree_path": None, "cwd": result.get("cwd"),
                            "last_checkpoint_at": None},
                policy=policy)
        except Exception:  # noqa: BLE001 -- enrichment never breaks a status read
            return result
        return result

    def terminal_status_bounded(self, session: str, timeout_seconds: float) -> dict[str, Any]:
        """Status read whose resolution + node I/O share one caller-owned time budget.

        wait/resume tools use this path so a bare-name fleet scan or one slow node
        cannot extend a synchronous MCP request beyond its advertised slice.
        """
        started = time.monotonic()
        if timeout_seconds <= MIN_BOUNDED_NODE_PROBE_SECONDS:
            return {"error": "STATUS_PROBE_TIMEOUT", "session": session,
                    "detail": "status probe budget below minimum"}
        resolution = self.resolve_session(session, timeout_seconds=timeout_seconds)
        if "error" in resolution:
            if resolution.get("error") == "RESOLUTION_TIMEOUT":
                return {"error": "STATUS_PROBE_TIMEOUT", "session": session,
                        "detail": "session resolution exceeded wait slice"}
            return resolution
        node_id, bare = resolution["node_id"], resolution["session"]
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id,
                    "detail": "no client configured for this node"}
        remaining = float(timeout_seconds) - (time.monotonic() - started)
        if remaining <= MIN_BOUNDED_NODE_PROBE_SECONDS:
            return {"error": "STATUS_PROBE_TIMEOUT", "session": session, "node_id": node_id,
                    "detail": "session resolution consumed status probe budget"}
        node = self.node_status_bounded(node_id, budget_seconds=min(
            RESOLVE_HEALTH_BUDGET_SECONDS, RESOLVE_HEALTH_BUDGET_FRACTION * remaining))
        if node is None or node.status != NODE_ONLINE:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id,
                    "health_state": node.health_state if node else "UNKNOWN",
                    "detail": (node.last_error if node else None) or "node execution health is not OK"}
        remaining = float(timeout_seconds) - (time.monotonic() - started)
        if remaining <= MIN_BOUNDED_NODE_PROBE_SECONDS:
            return {"error": "STATUS_PROBE_TIMEOUT", "session": session, "node_id": node_id,
                    "detail": "session resolution consumed status probe budget"}
        try:
            result = client.status(bare, timeout_seconds=min(MAX_BOUNDED_NODE_PROBE_SECONDS, remaining))
        except NodeClientError as exc:
            if (time.monotonic() - started) >= float(timeout_seconds) - MIN_BOUNDED_NODE_PROBE_SECONDS:
                return {"error": "STATUS_PROBE_TIMEOUT", "session": session, "node_id": node_id,
                        "detail": "node status request exceeded remaining time budget"}
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        if isinstance(result, dict):
            result.setdefault("node_id", node_id)
            result.setdefault("node_name", node.display_name if node else node_id)
            if "redirected_from" in resolution:
                result.setdefault("redirected_from", resolution["redirected_from"])
        return self._with_resource_health(_reredact(result))

    def terminal_capture(self, session: str, start_line: int | None = None) -> dict[str, Any]:
        return _reredact(self._route(session, "capture",
                                     lambda client, name: client.capture(name, start_line)))

    def terminal_send_text(self, session: str, text: str, press_enter: bool = False, dry_run: bool = False,
                           **kwargs: Any) -> dict[str, Any]:
        return self._route(session, "send_text",
                           lambda client, name: client.send_text(name, text, press_enter, dry_run, **kwargs))

    def terminal_send_keys(self, session: str, keys: list[str], confirm_sensitive: bool = False) -> dict[str, Any]:
        return self._route(session, "send_keys", lambda client, name: client.send_keys(name, keys, confirm_sensitive))

    def terminal_input_context(self, session: str | None = None, binding: str | None = None) -> dict[str, Any]:
        if session is None:
            # Binding-only lookup -- bindings are local-node-scoped in
            # this phase (task's own documented Phase A/B limitation, see
            # docs/multi-node.md); routed to the local node directly.
            client = self._clients.get(self.local_node_id)
            result = client.input_context(session, binding) if client else {"error": "NODE_UNREACHABLE"}
            if isinstance(result, dict):
                result.setdefault("node_id", self.local_node_id)
            return result
        return self._route(session, "input_context", lambda client, name: client.input_context(name, binding))

    def terminal_detach_session(self, name: str) -> dict[str, Any]:
        return self._route(name, "detach", lambda client, bare: client.detach_session(bare))

    def terminal_set_task_label(self, target: str, *, summary: str, source: str = "title",
                                task_id: str | None = None,
                                request_key: str | None = None) -> dict[str, Any]:
        """Mirror a session's current task label onto the node that owns it
        (task_labels.py NODE-LOCAL MIRROR). Bare names resolve fleet-wide,
        `node/session` routes directly. Never raises: an offline node, an
        old agent without the endpoint (404) or any other failure comes back
        as {"error": ...} -- callers treat this as best-effort only."""
        return self._task_label_call(target, "set_task_label", lambda client, bare: client.set_task_label(
            bare, summary, source=source, task_id=task_id, request_key=request_key,
            timeout_seconds=TASK_LABEL_SYNC_TIMEOUT_SECONDS))

    def terminal_clear_task_label(self, target: str) -> dict[str, Any]:
        return self._task_label_call(target, "clear_task_label", lambda client, bare: client.clear_task_label(
            bare, timeout_seconds=TASK_LABEL_SYNC_TIMEOUT_SECONDS))

    def _task_label_call(self, target: str, op: str, call) -> dict[str, Any]:
        def guarded(client, bare):
            if not hasattr(client, op):
                return {"error": "ACTION_UNAVAILABLE", "detail": f"node client has no {op}"}
            return call(client, bare)
        try:
            return self._route(target, op, guarded)
        except Exception as exc:  # noqa: BLE001 -- a label mirror never breaks the caller
            return {"error": "TASK_LABEL_SYNC_FAILED", "detail": f"{type(exc).__name__}: {exc}"}

    def terminal_delete_session(self, name: str, *, confirm: bool = False,
                                requested_by: str | None = None,
                                confirm_token: str | None = None) -> dict[str, Any]:
        if confirm_token is None:
            return self._route(name, "delete", lambda client, bare: client.delete_session(
                bare, confirm=confirm, requested_by=requested_by))
        return self._route(name, "delete", lambda client, bare: client.delete_session(
            bare, confirm=False, requested_by=requested_by, confirm_token=confirm_token))

    def terminal_kill_session(self, name: str, confirm_name: str, *, requested_by: str | None = None) -> dict[str, Any]:
        return self._route(name, "kill", lambda client, bare: client.kill_session(
            bare, confirm_name.split("/", 1)[-1] if "/" in confirm_name else confirm_name, requested_by=requested_by,
        ))

    def terminal_registry_reopen(self, name: str, *, agent_type: str | None = None, cwd: str | None = None,
                                 grant_mode: str = "none", requested_by: str | None = None) -> dict[str, Any]:
        """Fleet-aware Persistent Session Registry reopen (Phase 0 node-
        agent restart-safety audit, 2026-09-06) -- previously local-node-
        only (mcp_app.py called `terminal.terminal_registry_reopen`
        directly, never routed through here), meaning a session on a
        REMOTE node (e.g. dell-5530) had NO working recovery path at all
        after a node-agent restart: reopen_session above needs an
        explicit prior Kill (killed_sessions.py), which a restart never
        performs. `name` MUST be the qualified `node_id/session` form for
        a session that is no longer live -- resolve_session's own bare-
        name lookup only searches CURRENTLY-listed sessions, which a
        MISSING/OFFLINE session by definition is not; the qualified form
        skips that liveness check entirely (see resolve_session's own
        docstring), exactly what recovering a gone session needs."""
        return self._route(name, "registry_reopen", lambda client, bare: client.registry_reopen(
            bare, agent_type=agent_type, cwd=cwd, grant_mode=grant_mode, requested_by=requested_by))

    def registry_list(self, node_id: str, *, recoverable_only: bool = False) -> dict[str, Any]:
        """Auto Recovery follow-up (2026-09-07): the fleet-aware read a
        reconciliation engine needs -- session_registry.py is per-node-
        agent-process-local (each node has its OWN session_registry.db),
        so this is the only way to see a REMOTE node's own registry rows
        at all. Node-keyed (not session-keyed like _route above), since
        this reads a whole node's registry, not one session's routed
        operation -- NODE_UNREACHABLE for an unregistered/unreachable
        node, never a silent empty list that could be mistaken for
        "this node genuinely has zero registry rows"."""
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": "no client configured for this node"}
        try:
            result = client.registry_list(recoverable_only=recoverable_only)
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        if isinstance(result, dict):
            node = self.registry.get(node_id)
            result.setdefault("node_id", node_id)
            result.setdefault("node_name", node.display_name if node else node_id)
        return result

    # -- Fleet-aware registry reads (task blg_84f09bbc1798) ----------------
    # session_registry.py is per-node-local, so "where is my session?"
    # could only ever be answered one node at a time. These two fan out
    # across the fleet and hand the results to fleet_registry.py, which
    # owns every merge/dedupe/precedence/freshness rule (and is pure, so
    # those rules are tested without a network).
    #
    # The LOCAL entry points are deliberately untouched: TerminalService.
    # terminal_registry_list/_search and `/v1/registry` stay local-only.
    # Making the local read fleet-aware would be a recursion bug, not a
    # feature -- `/v1/registry` is served by LocalNodeClient.registry_
    # list, so every node would fan out to every other node on every
    # controller poll.

    def _collect_registry_sources(self, *, recoverable_only: bool = False,
                                  node_ids: tuple[str, ...] | None = None,
                                  include_offline: bool = True) -> list[NodeSource]:
        """One NodeSource per node: the controller's OWN direct local read
        first, then every configured client. A node that fails to answer
        yields `records=None` (never an empty list -- see fleet_registry's
        rule 3) so the merge can report "could not look" distinctly from
        "nothing there"."""
        from .node_models import NODE_OFFLINE, NODE_ONLINE

        nodes_by_id = {node.id: node for node in self.list_nodes()}
        fetched_at = datetime.now(timezone.utc).isoformat()
        sources: list[NodeSource] = []

        def node_status(node_id: str) -> tuple[str, str]:
            node = nodes_by_id.get(node_id)
            if node is None:
                return NODE_OFFLINE, node_id
            return node.status, node.display_name or node_id

        wanted = set(node_ids) if node_ids else None

        # The controller's own local read -- authoritative for this node,
        # and one hop shorter than routing through its own client.
        if wanted is None or self.local_node_id in wanted:
            status, name = node_status(self.local_node_id)
            local_client = self._clients.get(self.local_node_id)
            try:
                if local_client is None:
                    raise NodeClientError("no local client configured")
                result = local_client.registry_list(recoverable_only=recoverable_only)
                records = tuple(result.get("records") or []) if isinstance(result, dict) else ()
                error = result.get("error") if isinstance(result, dict) else None
                sources.append(NodeSource(
                    node_id=self.local_node_id, node_name=name,
                    # The local node is read in-process; a stale heartbeat
                    # says nothing about whether THIS read succeeded, so it
                    # is reported ONLINE when it genuinely answered.
                    status=NODE_ONLINE if error is None else status,
                    records=None if error else records, error=error,
                    fetched_at=fetched_at, is_local=True))
            except NodeClientError as exc:
                sources.append(NodeSource(node_id=self.local_node_id, node_name=name, status=status,
                                          records=None, error=str(exc), fetched_at=fetched_at,
                                          is_local=True))

        for node_id, client in self._clients.items():
            if node_id == self.local_node_id:
                continue
            if wanted is not None and node_id not in wanted:
                continue
            status, name = node_status(node_id)
            if not include_offline and status == NODE_OFFLINE:
                # Skipped by explicit request -- still reported, so the
                # caller never mistakes "not asked" for "nothing there".
                sources.append(NodeSource(node_id=node_id, node_name=name, status=status,
                                          records=None, error="SKIPPED_OFFLINE_NODE",
                                          fetched_at=fetched_at))
                continue
            try:
                result = client.registry_list(recoverable_only=recoverable_only)
            except NodeClientError as exc:
                sources.append(NodeSource(node_id=node_id, node_name=name, status=status,
                                          records=None, error=str(exc), fetched_at=fetched_at))
                continue
            if not isinstance(result, dict) or result.get("error"):
                detail = result.get("error") if isinstance(result, dict) else "MALFORMED_NODE_RESPONSE"
                sources.append(NodeSource(node_id=node_id, node_name=name, status=status,
                                          records=None, error=str(detail), fetched_at=fetched_at))
                continue
            sources.append(NodeSource(node_id=node_id, node_name=name, status=status,
                                      records=tuple(result.get("records") or []),
                                      fetched_at=fetched_at))
        return sources

    def registry_list_fleet(self, *, recoverable_only: bool = False,
                            node_ids: tuple[str, ...] | None = None,
                            include_offline: bool = True,
                            limit: int | None = None, cursor: int | None = None) -> dict[str, Any]:
        """Every node's registry rows, merged, deduped, and annotated with
        authoritative node identity + freshness. See fleet_registry.py for
        every rule applied here."""
        sources = self._collect_registry_sources(recoverable_only=recoverable_only,
                                                 node_ids=node_ids, include_offline=include_offline)
        merged = merge_sources(sources)
        page = paginate(merged["records"], limit=limit, cursor=cursor)
        return {**merged, **page, "scope": "fleet", "recoverable_only": recoverable_only}

    def registry_search_fleet(self, query: str, *, node_ids: tuple[str, ...] | None = None,
                              include_offline: bool = True,
                              limit: int | None = None, cursor: int | None = None) -> dict[str, Any]:
        """Fleet-wide equivalent of terminal_registry_search. The match
        rule is fleet_registry.matches_query, which is deliberately
        identical to session_registry.search's own -- a remote node
        exposes only a plain `/v1/registry` listing, so there is no remote
        search to delegate to and the semantics have to be kept in step
        by construction (a test pins them against each other)."""
        if not query or not query.strip():
            return {"records": [], "nodes": [], "unavailable_nodes": [], "scope": "fleet",
                    "query": query, "counts": {"total": 0, "local": 0, "remote": 0, "deduped": 0,
                                               "nodes_reporting": 0, "nodes_unavailable": 0},
                    "limit": 0, "cursor": 0, "next_cursor": None, "total": 0, "has_more": False}
        sources = self._collect_registry_sources(node_ids=node_ids, include_offline=include_offline)
        merged = merge_sources(sources)
        matched = [record for record in merged["records"] if matches_query(record, query)]
        page = paginate(matched, limit=limit, cursor=cursor)
        return {**merged, **page, "records": page["records"], "scope": "fleet", "query": query,
                "counts": {**merged["counts"], "matched": len(matched)}}

    def terminal_rename_session(self, name: str, new_name: str, *,
                                requested_by: str | None = None) -> dict[str, Any]:
        """Rename Session feature, fleet-aware: `name` resolves to a real,
        currently-existing session exactly like every other routed call;
        `new_name` is additionally required to resolve to NOTHING
        anywhere in the fleet right now (task item 3's own "same-node
        collision" requirement, widened to same-FLEET -- two different
        nodes ending up with the same bare session name is exactly the
        AMBIGUOUS_SESSION situation resolve_session already refuses to
        silently guess through, so a rename must never create one).
        Node-level mechanics + local-store propagation (bindings/grants/
        session_registry) all happen inside the target node's own
        terminal_rename_session (core.py) via the routed call below --
        this method's own job is purely fleet-level: collision-check,
        route to the right node, then keep the location cache and the
        old-name redirect (see resolve_session) in sync with what just
        happened."""
        resolution = self.resolve_session(name)
        if "error" in resolution:
            return resolution
        # A same-name "rename" trivially "collides" with itself (name
        # resolves to the exact session new_name would also resolve to)
        # -- let it fall through to the routed call instead, so core.py's
        # own real SAME_NAME check answers it, rather than this method
        # reporting a confusing NAME_COLLISION against itself.
        if new_name != name:
            collision = self.resolve_session(new_name)
            if "error" not in collision:
                return {"error": "NAME_COLLISION", "session": name, "new_name": new_name,
                        "detail": f"a session named {new_name!r} already exists on node {collision['node_id']!r}"}
        node_id, bare_old = resolution["node_id"], resolution["session"]
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": "no client configured for this node"}
        bare_new = new_name.split("/", 1)[-1] if "/" in new_name else new_name
        node = self.registry.get(node_id)
        try:
            result = client.rename_session(bare_old, bare_new, requested_by=requested_by)
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        if isinstance(result, dict) and "error" not in result:
            self._session_location_cache.pop(bare_old, None)
            self._session_location_cache[bare_new] = SessionLocation(node_id=node_id, cached_at=time.monotonic())
            try:
                self.ownership.rename(bare_old, bare_new, node_id)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("controller: ownership rename failed %s -> %s", bare_old, bare_new)
            # Collapse any EXISTING alias chain pointing at bare_old onto
            # bare_new too (A renamed to B, B now renamed to C -> a
            # caller still using "A" should redirect straight to "C",
            # never to the now-stale "B").
            for old_alias, target in list(self._rename_aliases.items()):
                if target == bare_old:
                    self._rename_aliases[old_alias] = bare_new
            self._rename_aliases[bare_old] = bare_new
        if isinstance(result, dict):
            result.setdefault("node_id", node_id)
            result.setdefault("node_name", node.display_name if node else node_id)
        return result

    # -- Session Knowledge Store (session_knowledge.py) -----------------------
    # timeline/recover/checkpoint are single-session -- routed exactly like
    # tail/status above (resolve the session's own node, forward there).
    # search is fleet-wide (task item 10: "output remote được ingest về
    # controller... mất mạng không mất dữ liệu") -- queries every currently
    # ONLINE node's own knowledge store and merges; an unreachable/offline
    # node just contributes zero results (never fails the whole search, and
    # never loses anything that node captured -- it stays on that node's
    # own disk, searchable again the moment it's reachable).

    def terminal_knowledge_timeline(self, session: str, *, since: str | None = None, until: str | None = None,
                                    limit: int = 200) -> dict[str, Any]:
        return self._route(session, "knowledge_timeline",
                           lambda client, name: client.knowledge_timeline(name, since=since, until=until, limit=limit))

    def terminal_knowledge_recover(self, session: str) -> dict[str, Any]:
        return self._route(session, "knowledge_recover", lambda client, name: client.knowledge_recover(name))

    def terminal_knowledge_checkpoint(self, session: str, summary: str) -> dict[str, Any]:
        return self._route(session, "knowledge_checkpoint",
                           lambda client, name: client.knowledge_checkpoint(name, summary))

    def terminal_knowledge_search_fleet(self, query: str, *, session_name: str | None = None,
                                        project: str | None = None, since: str | None = None,
                                        until: str | None = None, limit: int = 20) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        for node in self.list_nodes():
            if node.status != NODE_ONLINE:
                errors[node.id] = node.last_error or f"node health={node.health_state}"
                continue
            client = self._clients.get(node.id)
            if client is None:
                continue
            try:
                response = client.knowledge_search(query, session_name=session_name, project=project,
                                                   since=since, until=until, limit=limit)
            except NodeClientError as exc:
                errors[node.id] = str(exc)
                continue
            if "error" in response:
                errors[node.id] = str(response["error"])
                continue
            for row in response.get("results", []):
                # Real bug fixed here: a plain setdefault() is a no-op --
                # each row already carries its OWN "node_id" from
                # session_knowledge.py's own DB column, which is always
                # the string "local" from THAT remote node's own private
                # per-process point of view (core.py's REGISTRY_LOCAL_
                # NODE_ID convention -- see its own docstring), never this
                # controller's real node_id for it. Every remote node's
                # results were silently mislabeled "local" until this was
                # an explicit overwrite instead.
                row["node_id"] = node.id
                results.append(row)
        results.sort(key=lambda r: r.get("captured_at", ""), reverse=True)
        return {"query": query, "results": results[:limit], "node_errors": errors,
                "untrusted_output": True, "untrusted_fields": ["results"]}

    def terminal_audit_fleet(self, *, limit: int = fleet_audit.DEFAULT_LIMIT, binding: str | None = None,
                             session: str | None = None, cursor: str | None = None) -> dict[str, Any]:
        """Fleet-wide input audit (backlog blg_178d7b6506b7).

        Scatter-gather over the SAME transport/registry loop every other
        fleet read uses (see terminal_knowledge_search_fleet above) -- no
        replication, no aggregation store, nothing written anywhere. Each
        node's audit.db stays its own source of truth; this only reads.

        The LOCAL node needs no special case: ControllerService.__init__
        registers it like any other node with a LocalNodeClient, so a
        single-node deployment takes this exact path and gets its own rows
        back, provenance and all.

        Per-node failure is tolerated the way the backlog item asks: an
        offline or erroring node contributes zero rows, is reported by id
        in `nodes`/`node_errors`, and flips `complete` to False -- it never
        fails the read. Each node is asked for a FULL `limit` (not limit/N)
        because the merge cannot know in advance which node holds the
        newest rows; under-asking would silently truncate a busy node."""
        position = fleet_audit.decode_cursor(cursor)
        at_or_before = position[0] if position is not None else None

        per_node: dict[str, list[dict[str, Any]]] = {}
        reports: list[fleet_audit.NodeReport] = []
        for node in self.registry.list():
            fetched_at = datetime.now(timezone.utc).isoformat()
            if node.status != NODE_ONLINE:
                reports.append(fleet_audit.NodeReport(node_id=node.id, ok=False, status=node.status,
                                                      error=f"node is {node.status}", fetched_at=fetched_at))
                continue
            client = self._clients.get(node.id)
            if client is None:
                reports.append(fleet_audit.NodeReport(node_id=node.id, ok=False, status=node.status,
                                                      error="no_client", fetched_at=fetched_at))
                continue
            try:
                response = client.audit_list(limit=limit, binding=binding, session=session,
                                             at_or_before=at_or_before)
            except NodeClientError as exc:
                reports.append(fleet_audit.NodeReport(node_id=node.id, ok=False, status=node.status,
                                                      error=str(exc), fetched_at=fetched_at))
                continue
            if isinstance(response, dict) and "error" in response:
                reports.append(fleet_audit.NodeReport(node_id=node.id, ok=False, status=node.status,
                                                      error=str(response["error"]), fetched_at=fetched_at))
                continue
            rows = (response or {}).get("events") or []
            per_node[node.id] = rows
            reports.append(fleet_audit.NodeReport(node_id=node.id, ok=True, status=node.status,
                                                  rows=len(rows), fetched_at=fetched_at))

        merged, next_cursor = fleet_audit.merge_pages(per_node, limit=limit, cursor=cursor)
        page = fleet_audit.FleetAuditPage(rows=merged, nodes=reports, next_cursor=next_cursor,
                                          complete=all(report.ok for report in reports))
        return page.to_dict()

    def discover_projects(self) -> dict[str, Any]:
        """Auto-detect the GIT PROJECTS this fleet is actually working on,
        from data every node already records -- no new tracking, no
        scanning, no config.

        Each node's session registry already stores repo_root/git_remote/
        git_branch per session (session_registry.probe_project_info fills
        them at capture time). Normalising each git_remote through
        project_identity collapses every checkout of one repository --
        worktrees, scratch clones, a different path on every machine --
        onto ONE canonical project_id. Measured on this deployment: 7
        checkouts of terminal-mcp across 3 nodes resolve to a single id.

        This is what makes a project-keyed backlog possible: "which
        project is this session working on" is answerable for a REMOTE
        session without the controller ever touching that node's
        filesystem (it cannot -- those paths do not exist here)."""
        from .project_identity import normalise_git_remote

        projects: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        for node in self.list_nodes():
            if node.status != NODE_ONLINE:
                errors[node.id] = node.last_error or f"node health={node.health_state}"
                continue
            client = self._clients.get(node.id)
            if client is None:
                continue
            try:
                response = client.registry_list(recoverable_only=False)
            except NodeClientError as exc:
                errors[node.id] = str(exc)
                continue
            if "error" in response:
                errors[node.id] = str(response["error"])
                continue
            for row in response.get("records", []):
                repo_root = row.get("repo_root")
                if not repo_root:
                    continue  # a session not in a repo belongs to no project
                remote = normalise_git_remote(row.get("git_remote"))
                project_id = f"git:{remote}" if remote else f"path:{repo_root}"
                entry = projects.setdefault(project_id, {
                    "project_id": project_id, "is_portable": bool(remote),
                    "name": (remote.rsplit("/", 1)[-1] if remote else Path(repo_root).name),
                    "git_remote": row.get("git_remote"), "nodes": set(),
                    "checkouts": set(), "branches": set(), "sessions": [],
                })
                # Every remote node labels its own rows "local" (core.py's
                # REGISTRY_LOCAL_NODE_ID convention) -- overwrite with the
                # real node id, exactly like the fleet knowledge search
                # has to.
                entry["nodes"].add(node.id)
                entry["checkouts"].add(repo_root)
                if row.get("git_branch"):
                    entry["branches"].add(row["git_branch"])
                entry["sessions"].append({"node_id": node.id, "session_name": row.get("session_name"),
                                          "status": row.get("status")})
        result = []
        for entry in projects.values():
            entry["nodes"] = sorted(entry["nodes"])
            entry["checkouts"] = sorted(entry["checkouts"])
            entry["branches"] = sorted(entry["branches"])
            entry["session_count"] = len(entry["sessions"])
            result.append(entry)
        result.sort(key=lambda e: (-e["session_count"], e["project_id"]))
        return {"projects": result, "node_errors": errors}

    def resolve_project_for_session(self, node_id: str, session_name: str) -> dict[str, Any]:
        """"Which project is THIS session working on?" -- answered from the
        owning node's own registry record, never from the controller's
        filesystem. That distinction is the whole point: a session on m910
        or dell-5530 has a repo_root this controller cannot stat."""
        from .project_identity import normalise_git_remote

        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        try:
            response = client.registry_list(recoverable_only=False)
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        for row in response.get("records", []):
            if row.get("session_name") != session_name:
                continue
            repo_root = row.get("repo_root")
            if not repo_root:
                return {"error": "SESSION_NOT_IN_A_REPO", "node_id": node_id, "session": session_name}
            remote = normalise_git_remote(row.get("git_remote"))
            return {
                "project_id": f"git:{remote}" if remote else f"path:{repo_root}",
                "name": (remote.rsplit("/", 1)[-1] if remote else Path(repo_root).name),
                "source": "git_remote" if remote else "path",
                "git_remote": row.get("git_remote"), "git_branch": row.get("git_branch"),
                "repo_root": repo_root, "is_portable": bool(remote),
                "node_id": node_id, "session": session_name,
            }
        return {"error": "SESSION_NOT_FOUND", "node_id": node_id, "session": session_name}

    def terminal_grant_session_read(self, name: str, enabled: bool, *, granted_by: str | None = None) -> dict[str, Any]:
        """Node-aware equivalent of TerminalService.grant_session_read --
        real bug fixed here (found live against a Windows session named
        'window' on a remote node): the dashboard's grant-read/grant-
        input routes used to call the LOCAL TerminalService's own grant
        store directly, no matter which node the session actually lived
        on -- silently a no-op (SESSION_NOT_FOUND from the wrong node)
        for any non-local session. Routed through the exact same
        resolve_session/_route every other multi-node-aware operation
        here already uses, so a same-named session on two different
        nodes is refused as AMBIGUOUS_SESSION (task item 3) rather than
        guessed, exactly like kill/detach/delete already behave."""
        return self._route(name, "grant_read", lambda client, bare: client.grant_read(
            bare, enabled, granted_by=granted_by))

    def terminal_grant_session_input(self, name: str, enabled: bool, *, granted_by: str | None = None) -> dict[str, Any]:
        """Node-aware equivalent of TerminalService.grant_session_input -- see
        terminal_grant_session_read's own docstring just above for why this
        exists."""
        return self._route(name, "grant_input", lambda client, bare: client.grant_input(
            bare, enabled, granted_by=granted_by))

    def _find_killed_session_node(self, name: str) -> tuple[str | None, dict[str, Any] | None]:
        """Which ONLINE node's own killed-sessions list actually contains
        `name`, plus that entry's own row (agent_type/working_directory/
        metadata_complete) -- (None, None) if none do. A killed session's
        metadata lives wherever it was killed (killed_sessions.py is
        per-process/per-node, exactly like each node's own bindings/audit
        stores already are), so this is genuinely the only correct way to
        find it -- never a live-session lookup (resolve_session/_route),
        which is wrong here by construction: a killed session is, by
        definition, not in ANY node's live tmux listing, so that
        resolution would always report SESSION_NOT_FOUND for exactly the
        case this exists to handle. Real bug caught while wiring the
        dashboard's own reopen route through this class for the first
        time (task's own multi-node create-session UX work) -- the
        previous _route-based implementation would have silently broken
        reopen for any session whose 20s session-location cache entry had
        already expired, on a single-node deployment too, not only multi-
        node."""
        for node in self.list_nodes():
            if node.status != NODE_ONLINE:
                continue
            client = self._clients.get(node.id)
            if client is None:
                continue
            try:
                listing = client.list_killed_sessions()
            except NodeClientError:
                continue
            for row in listing.get("killed_sessions", []):
                if row.get("name") == name:
                    return node.id, row
        return None, None

    def terminal_reopen_session(self, name: str, *, agent_type: str | None = None, cwd: str | None = None,
                                grant_mode: str = "none", requested_by: str | None = None,
                                node: str | None = None) -> dict[str, Any]:
        """Reopens on the SAME node it was killed on by default (node=
        None, task item 9's own "mặc định reopen trên node cũ") --
        resolved via _find_killed_session_node, never live-session
        resolution (see that method's own docstring for why). An explicit
        `node` moves it elsewhere instead (task item 9's "cho phép đổi
        node nếu user chọn Move/Reopen elsewhere") -- the killed
        session's own remembered agent_type/cwd are used as defaults
        exactly like the same-node path, `agent_type`/`cwd` given here
        still override them field-by-field; this is functionally a fresh
        terminal_create_session on the new node, so it gets that method's
        own full safety guarantees (NEVER falls back to the old node on
        failure, an incompatible target agent_type/platform fails clearly
        before anything is touched -- unlike terminal_move_session, there
        is no "source" here to protect since the session is already
        killed, but the same "target-first, fail loud" posture applies)."""
        killed_node_id, killed_row = self._find_killed_session_node(name)
        if killed_node_id is None:
            return {"error": "SESSION_NOT_FOUND", "session": name,
                    "detail": "not found in any online node's own killed-sessions list"}
        effective_agent_type = agent_type or (killed_row or {}).get("agent_type")
        effective_cwd = cwd if cwd is not None else (killed_row or {}).get("working_directory")

        if node is None or node == killed_node_id:
            client = self._clients.get(killed_node_id)
            if client is None:
                return {"error": "NODE_UNREACHABLE", "node_id": killed_node_id}
            try:
                result = client.reopen_session(name, agent_type=agent_type, cwd=cwd, grant_mode=grant_mode,
                                               requested_by=requested_by)
            except NodeClientError as exc:
                return {"error": "NODE_UNREACHABLE", "node_id": killed_node_id, "detail": str(exc)}
            if isinstance(result, dict):
                result.setdefault("node_id", killed_node_id)
                node_row = self.registry.get(killed_node_id)
                result.setdefault("node_name", node_row.display_name if node_row else killed_node_id)
                if "error" not in result:
                    self._session_location_cache[name] = SessionLocation(node_id=killed_node_id, cached_at=time.monotonic())
            return result

        if not effective_agent_type:
            return {"error": "REOPEN_METADATA_INCOMPLETE", "session": name, "missing": "agent_type",
                    "detail": "killed session's saved metadata has no agent_type -- supply one explicitly to reopen elsewhere"}
        # Real bug caught by this feature's own test suite: terminal_
        # create_session's own SESSION_ALREADY_EXISTS check calls
        # resolve_session(name) -- which, on a cache HIT, trusts the
        # cached location WITHOUT re-verifying the session is still
        # there (by design, for the common case -- see resolve_session's
        # own docstring). A session just killed on `killed_node_id`
        # within the last session_cache_ttl_seconds still has exactly
        # that stale, no-longer-true cache entry, so create_session would
        # incorrectly report SESSION_ALREADY_EXISTS on the node it's
        # KILLED on instead of creating on the new one. Never true here:
        # this whole branch only runs once _find_killed_session_node has
        # already confirmed the session is gone from that node's own
        # killed-sessions bookkeeping's perspective.
        self.invalidate_session_location(name)
        result = self.terminal_create_session(name, effective_agent_type, effective_cwd, node=node,
                                              grant_mode=grant_mode, requested_by=requested_by)
        if isinstance(result, dict) and "error" not in result:
            result["moved_from"] = killed_node_id
        return result

    # -- move (task item 7): explicit prepare/create-on-target/verify/stop-
    # source workflow. NEVER live migration -- no process memory, no
    # scrollback, no shell history crosses nodes; a fresh process is
    # created on the target from an explicit agent_type/cwd, exactly like
    # terminal_reopen_session already does for "same node, new process
    # under an old name", just landing on a different node instead.
    #
    # Deliberately requires the CALLER to supply agent_type/cwd rather
    # than attempting to auto-detect them from the source's live pane --
    # this project's NodeClient surface has no "peek observed command/cwd
    # without killing" operation (task item 2's own "không expose
    # arbitrary shell endpoint" kept this feature from growing a new,
    # narrowly-scoped-but-still-new HTTP method for it), and the
    # project's own standing rule (terminal_reopen_session's fail-closed
    # posture) is to ask explicitly rather than ever guess. This mirrors
    # exactly what an operator already does for a same-node kill+reopen
    # with incomplete metadata.
    #
    # Workspace sync is explicitly OUT OF SCOPE for this method: it never
    # copies files between nodes itself (git clone/rsync is the
    # operator's own job, run manually or via deploy tooling, BEFORE
    # calling this) -- `cwd` must already resolve on the TARGET node's
    # own config.session_lifecycle.allowed_cwd_roots, exactly like any
    # other terminal_create_session call; a path that only exists on the
    # source fails exactly like any other invalid cwd (CWD_NOT_FOUND/
    # CWD_NOT_ALLOWED), not a special "sync it for me" behavior.
    #
    # Ordering is CREATE-ON-TARGET FIRST, verify READY, THEN stop the
    # source -- not the reverse. A failed create leaves the source
    # completely untouched (a failed move is a no-op, never a data-loss
    # event); stopping the source first would risk leaving nothing
    # working anywhere if the target creation then failed. See
    # docs/multi-node.md for the full rationale and Known Limitations.
    def terminal_move_session(self, name: str, target_node_id: str, *, agent_type: str = "shell",
                              cwd: str | None = None, requested_by: str | None = None) -> dict[str, Any]:
        resolution = self.resolve_session(name)
        if "error" in resolution:
            return resolution
        source_node_id, bare = resolution["node_id"], resolution["session"]
        if source_node_id == target_node_id:
            return {"error": "ALREADY_ON_THAT_NODE", "session": name, "node_id": source_node_id}
        target_node = self.registry.get(target_node_id)
        if target_node is None:
            return {"error": "NODE_NOT_FOUND", "node_id": target_node_id}
        if target_node.status != NODE_ONLINE:
            return {"error": "NODE_UNREACHABLE", "node_id": target_node_id,
                    "detail": f"target node status={target_node.status}"}
        if target_node.draining:
            return {"error": "NODE_DRAINING", "node_id": target_node_id,
                    "detail": "target node is draining -- not accepting new sessions"}
        if agent_type not in ("shell", *target_node.agent_types):
            # Cross-platform (or same-platform) capability mismatch --
            # task's own explicit "nếu không tương thích phải fail rõ
            # ràng trước khi dừng source": failed here, BEFORE the
            # source is ever touched, exactly like every other
            # incompatibility this method rejects. A cheap local check
            # (target_node.agent_types is already known from the last
            # heartbeat, no network round-trip needed) -- cwd
            # compatibility has no such local shortcut and is instead
            # caught by create_session's own real resolve_cwd check on
            # the target below, with the exact same "target first, never
            # touch source on failure" guarantee.
            return {"error": "AGENT_TYPE_NOT_AVAILABLE_ON_TARGET", "node_id": target_node_id,
                    "detail": f"agent_type={agent_type!r} not available on {target_node_id!r} "
                              f"(has {target_node.agent_types!r}) -- move refused, source untouched"}
        if agent_type in ("codex", "claude"):
            # A fresh composer cannot prove tool permissions. This one-shot
            # move has no verified-tool continuation: refuse before creating
            # a duplicate destination or stopping the working source.
            return {"error": "MOVE_REQUIRES_TOOL_PREFLIGHT", "node_id": target_node_id,
                    "phase": "preflight", "input_required": True,
                    "detail": "Agent moves require owner-verified tool readiness on the destination; "
                              "source and destination were left untouched.",
                    "next_action": "Create a separately named destination, verify an authorized tool "
                                   "there, then explicitly decide whether to stop the source."}
        target_client = self._clients.get(target_node_id)
        if target_client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": target_node_id, "detail": "no client configured for this node"}
        source_client = self._clients.get(source_node_id)
        if source_client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": source_node_id, "detail": "no client configured for this node"}

        try:
            create_result = target_client.create_session(bare, agent_type, cwd, requested_by=requested_by)
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": target_node_id, "detail": str(exc), "phase": "create_on_target"}
        if "error" in create_result:
            create_result.setdefault("phase", "create_on_target")
            create_result.setdefault("node_id", target_node_id)
            return create_result
        if create_result.get("state") != "READY":
            # CREATED-but-still-starting or FAILED -- never proceed to
            # stop the source on anything less than a confirmed-READY
            # target. The disposable session this attempt made on the
            # target (if any) is left as-is for the caller to inspect or
            # clean up -- never silently deleted, never guessed about.
            return {"error": "MOVE_TARGET_NOT_READY", "phase": "create_on_target", "node_id": target_node_id,
                    "target_state": create_result.get("state"), "detail": create_result}

        try:
            stop_result = source_client.kill_session(bare, bare, requested_by=requested_by)
        except NodeClientError as exc:
            return {"error": "MOVE_STOP_SOURCE_FAILED", "phase": "stop_source", "node_id": source_node_id,
                    "detail": str(exc), "target_node_id": target_node_id, "create_result": create_result,
                    "warning": "the session now exists on BOTH nodes -- stopping the source failed; "
                              "stop it manually once you've confirmed the target is working correctly"}
        if "error" in stop_result:
            stop_result.setdefault("phase", "stop_source")
            stop_result["warning"] = ("the session now exists on BOTH nodes -- stopping the source failed; "
                                      "stop it manually once you've confirmed the target is working correctly")
            stop_result["create_result"] = create_result
            return stop_result

        self._session_location_cache[bare] = SessionLocation(node_id=target_node_id, cached_at=time.monotonic())
        try:
            self.ownership.tombstone(bare, source_node_id)
            self.ownership.record_created(bare, target_node_id, instance_id=None,
                                          created_epoch=epoch_from_iso(create_result.get("created_epoch")))
        except Exception:  # noqa: BLE001
            _LOGGER.exception("controller: ownership update failed for moved session %s", bare)
        return {
            "session": bare, "moved_from": source_node_id, "moved_to": target_node_id,
            "node_id": target_node_id, "node_name": target_node.display_name,
            "create_result": create_result, "stop_source_result": stop_result,
        }

    # -- create (needs a node CHOICE, not a resolution) ---------------------

    def terminal_put_file(self, path: str, content_b64: str, *, node: str | None = None,
                          overwrite: bool = False, mode: str | None = None,
                          requested_by: str | None = None) -> dict[str, Any]:
        """Route one file write to a node. `node` defaults to the LOCAL node
        rather than auto-placing: a file is written so that something on a
        specific machine can read it, so guessing the destination host would
        be a silently wrong answer. The node performs its own allowed_cwd_roots
        and allow_put_file checks -- this layer only resolves the target and
        reports transport failure honestly."""
        node_id = node or self.local_node_id
        known = self.node_status(node_id)
        if known is None:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id,
                    "detail": "no client configured for this node"}
        try:
            result = client.put_file(path, content_b64, overwrite=overwrite,
                                     mode=mode, requested_by=requested_by)
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        if isinstance(result, dict):
            # OVERRIDE, not setdefault. The node reports its OWN
            # REGISTRY_LOCAL_NODE_ID, which on a self-hosting node is the
            # literal string "local" -- so a caller that asked for
            # node="dell-linux" got back node_id="local" and could not tell
            # which machine the file actually landed on. The routed id is the
            # caller's frame of reference; the node's name for itself is kept
            # alongside rather than thrown away.
            reported = result.get("node_id")
            if reported is not None and reported != node_id:
                result["node_reported_id"] = reported
            result["node_id"] = node_id
        return result

    def terminal_create_session(self, name: str, agent_type: str = "shell", cwd: str | None = None, *,
                                node: str = "auto", platform: str | None = None, initial_prompt: str | None = None,
                                grant_mode: str = "none", binding: str | None = None,
                                requested_by: str | None = None, show_on_desktop: bool = False,
                                required_tools: tuple[str, ...] = ()) -> dict[str, Any]:
        existing = self.resolve_session(name)
        if "error" not in existing:
            return {"error": "SESSION_ALREADY_EXISTS", "session": name, "node_id": existing["node_id"]}

        # One authenticated registry read is the admission snapshot for the
        # whole request.  Do not choose from one read and dispatch against a
        # second, potentially different row (or silently fall back from an
        # explicit target).
        snapshot = self.list_nodes()
        required_tools = tuple(dict.fromkeys(str(tool).strip() for tool in required_tools if str(tool).strip()))
        if node == "auto":
            placement = choose_node(snapshot, required_agent_type=agent_type,
                                    required_platform=platform,
                                    required_capabilities=required_tools)
            if placement.node_id is None:
                return {"error": "NO_ELIGIBLE_NODE", "session": name, "reason": placement.reason,
                        "excluded": list(placement.excluded)}
            node_id = placement.node_id
        else:
            # Keep the historical explicit `node="local"` spelling working
            # after this controller adopts its canonical host id. Session
            # lookup already applies the same alias; create must resolve it
            # before the exact NodeRegistry lookup too.
            node_id = (self.local_node_id if node == LOCAL_NODE_ID
                       and self.local_node_id != LOCAL_NODE_ID else node)
            explicit_node = next((row for row in snapshot if row.id == node_id), None)
            if explicit_node is None:
                # Name the answering controller and what it does know. Two
                # controllers serving one ChatGPT tunnel made list_nodes
                # (answered by one) and create_session (answered by the
                # other) disagree; without this the split looked like a node
                # flapping rather than a misrouted call.
                return {"error": "NODE_NOT_FOUND", "node_id": node_id,
                        "controller_node_id": self.local_node_id,
                        "known_node_ids": [known.id for known in self.registry.list()]}
            if platform is not None and explicit_node.platform != platform:
                # An explicit node_id that doesn't match an explicitly
                # required platform is a caller error, never silently
                # honored -- fail clearly rather than place a Windows-
                # only workload on a Linux node just because its id was
                # named directly.
                return {"error": "PLATFORM_MISMATCH", "node_id": node_id,
                        "detail": f"node {node_id!r} is platform={explicit_node.platform!r}, required {platform!r}"}
            if explicit_node.status != NODE_ONLINE:
                # Real gap found wiring the dashboard's own multi-node
                # create-session UX through here for the first time: this
                # branch had no online check at all, unlike auto placement
                # (choose_node's own _eligible gate) and terminal_move_
                # session's target-node check just below -- an operator
                # explicitly picking a node the UI itself would have shown
                # as offline got no clear, fast failure here, only
                # whatever NodeClientError (or, worse, silent apparent
                # success against a stale/nonexistent client) the actual
                # network call happened to produce. Fails BEFORE the
                # network call now, same "target-first, fail loud" posture
                # as move -- task item 5's own explicit "không silently
                # fallback... Fail rõ ràng" requirement.
                return {"error": "NODE_UNREACHABLE", "node_id": node_id,
                        "controller_node_id": self.local_node_id,
                        "health_state": explicit_node.health_state,
                        "detail": f"node status={explicit_node.status!r}, not online"}
            if agent_type != "shell" and agent_type not in explicit_node.agent_types:
                # Keep explicit-node creation honest too.  The dashboard
                # normally disables this choice from the same capability
                # field, but an API caller must not bypass the gate and then
                # discover a launcher failure on the remote node.
                return {"error": "AGENT_TYPE_NOT_AVAILABLE_ON_TARGET", "node_id": node_id,
                        "detail": f"agent_type={agent_type!r} not available on {node_id!r} "
                                  f"(has {explicit_node.agent_types!r})"}
            if not explicit_node.last_heartbeat_at:
                return {"error": "NODE_EVIDENCE_INCOMPLETE", "node_id": node_id,
                        "detail": "fresh snapshot has no heartbeat evidence"}
            missing_tools = tuple(tool for tool in required_tools if tool not in explicit_node.capabilities)
            if missing_tools:
                return {"error": "REQUIRED_TOOL_UNAVAILABLE", "node_id": node_id,
                        "missing": list(missing_tools),
                        "available": list(explicit_node.capabilities)}
            disk_reason = agent_disk_block_reason(explicit_node, required_agent_type=agent_type)
            if disk_reason:
                return {"error": "NODE_DISK_CAPACITY_BLOCKED", "session": name,
                        "node_id": node_id, "detail": disk_reason}
            explicit_placement = choose_node([explicit_node], required_agent_type=agent_type,
                                             required_platform=platform,
                                             required_capabilities=required_tools)
            if explicit_placement.node_id is None:
                return {"error": "NODE_NOT_ELIGIBLE", "node_id": node_id,
                        "reason": explicit_placement.reason,
                        "excluded": [list(item) for item in explicit_placement.excluded]}

        # Capacity in a heartbeat is only useful for the filesystem that the
        # session will actually use.  Ask the authenticated node agent to
        # resolve/allow the requested cwd and return fresh statvfs evidence
        # before any create request.  Auto placement may try another already
        # eligible node; an explicit target remains pinned and fails closed.
        volume_excluded: list[str] = []
        while True:
            client = self._clients.get(node_id)
            effective_cwd = cwd
            target_volume = None
            reason = "missing or invalid statvfs evidence"
            if client is None:
                reason = "node client unavailable"
            else:
                try:
                    if effective_cwd is None:
                        resolved = client.resolve_cwd()
                        if isinstance(resolved, dict) and resolved.get("resolved") is True:
                            path = resolved.get("cwd")
                            if isinstance(path, str) and path:
                                effective_cwd = path
                        reason = "missing or invalid node cwd resolution"
                    if effective_cwd is not None:
                        target_volume = client.repo_evidence(effective_cwd)
                except Exception as exc:
                    reason = type(exc).__name__
                    if isinstance(exc, NodeClientError) and getattr(exc, "http_status", None) is None:
                        # A transport failure is a reachability fact, not a volume
                        # answer: feed it to node health exactly like the create
                        # call below does, so the next list_nodes agrees with what
                        # this create just saw (2026-10-06 flapping regression).
                        # HTTP-level answers (old agent 404, bad evidence) are the
                        # agent responding and stay TARGET_VOLUME_UNVERIFIED.
                        self._note_transport_failure(node_id, client, exc)
                        if node != "auto":
                            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc),
                                    "stage": "target_volume_admission"}
            valid_probe = (
                effective_cwd is not None
                and isinstance(target_volume, dict)
                and target_volume.get("exists") is True
                and target_volume.get("readable") is True
                and target_volume.get("cwd") == effective_cwd
                and isinstance(target_volume.get("device"), int)
                and not isinstance(target_volume.get("device"), bool)
                and isinstance(target_volume.get("statvfs_free_bytes"), int)
                and not isinstance(target_volume.get("statvfs_free_bytes"), bool)
                and target_volume.get("statvfs_free_bytes") >= 1024 * 1024 * 1024
                and isinstance(target_volume.get("statvfs_free_inodes"), int)
                and not isinstance(target_volume.get("statvfs_free_inodes"), bool)
                and target_volume.get("statvfs_free_inodes") > 0
            )
            if valid_probe:
                node_row = next((row for row in snapshot if row.id == node_id), None)
                break
            if node != "auto":
                if client is None:
                    return {"error": "NODE_UNREACHABLE", "node_id": node_id}
                if isinstance(target_volume, dict):
                    reason = target_volume.get("error", reason)
                return {"error": "TARGET_VOLUME_UNVERIFIED", "node_id": node_id,
                        "cwd": effective_cwd, "detail": reason}
            volume_excluded.append(node_id)
            placement = choose_node(snapshot, required_agent_type=agent_type,
                                    required_platform=platform,
                                    required_capabilities=required_tools,
                                    excluded_node_ids=tuple(volume_excluded))
            if placement.node_id is None:
                return {"error": "NO_ELIGIBLE_NODE", "session": name, "reason": placement.reason,
                        "excluded": list(placement.excluded)}
            node_id = placement.node_id
        capacity_snapshot = {
            "node_id": node_id,
            "status": node_row.status if node_row else "unknown",
            "capacity_status": node_row.capacity_status if node_row else "unknown",
            "tmux_session_count": node_row.tmux_session_count if node_row else None,
            "max_sessions": node_row.max_sessions if node_row else None,
            "overload_reasons": list(node_row.overload_reasons) if node_row else [],
        }
        if target_volume is not None:
            capacity_snapshot["target_volume"] = {
                "cwd": target_volume.get("cwd", effective_cwd),
                "device": target_volume.get("device"),
                "statvfs_free_bytes": target_volume.get("statvfs_free_bytes"),
                "statvfs_free_inodes": target_volume.get("statvfs_free_inodes"),
            }
        audit_terminal = getattr(self.local_client, "terminal", None)
        audit = getattr(audit_terminal, "audit", None)
        if audit is not None:
            try:
                import json

                audit.record(action="session_create_capacity_check", session=name, result="TARGET_SELECTED",
                             reason=json.dumps(capacity_snapshot, sort_keys=True, separators=(",", ":")),
                             actor=requested_by or "controller", node_id=node_id)
            except Exception as exc:  # noqa: BLE001 -- do not create without the requested admission audit
                return {"error": "CAPACITY_AUDIT_FAILED", "session": name, "node_id": node_id,
                        "detail": type(exc).__name__}
        try:
            result = client.create_session(name, agent_type, effective_cwd, initial_prompt=initial_prompt,
                                           grant_mode=grant_mode, binding=binding, requested_by=requested_by,
                                           show_on_desktop=show_on_desktop)
        except NodeClientError as exc:
            self._note_transport_failure(node_id, client, exc)
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        if isinstance(result, dict) and "error" not in result:
            result.setdefault("node_id", node_id)
            result.setdefault("node_name", node_row.display_name if node_row else node_id)
            result["capacity_snapshot"] = capacity_snapshot
            # Success is not reported until ownership is DURABLE: the cache
            # below expires in 20s and dies with the process.
            session_id, created_epoch = result.get("session_id"), result.get("created_epoch")
            instance = f"{session_id}@{created_epoch}" if session_id and created_epoch else None
            try:
                row = self.ownership.record_created(name, node_id, instance_id=instance,
                                                    created_epoch=epoch_from_iso(created_epoch))
            except Exception as exc:  # noqa: BLE001
                return {"error": "OWNERSHIP_NOT_RECORDED", "session": name, "node_id": node_id,
                        "session_created": True, "detail": f"{type(exc).__name__}: {exc}",
                        "next_action": f"address it as '{node_id}/{name}' until ownership is recorded"}
            result["ownership"] = row.public()
            self._session_location_cache[name] = SessionLocation(node_id=node_id, cached_at=time.monotonic())
        return result

    # -- fleet-wide views -----------------------------------------------------

    def terminal_list_sessions(self, *, budget_seconds: float | None = None) -> dict[str, Any]:
        """Merges every ONLINE node's own session list, tagging each row
        with node_id/node_name -- OFFLINE/DEGRADED nodes are reported
        separately (never silently dropped -- a caller checking why a
        session isn't listed needs to see "that node is offline", not an
        empty list indistinguishable from "no sessions exist there").

        CONCURRENT AND BOUNDED. Independent online nodes run in parallel.
        Overlapping requests wait for admission under their own deadline;
        an unadmitted or unanswered node is reported as `status: "timeout"`.
        Found live on hp-linux (2026-09-20): the serial form took 3.6s-25.4s
        across a five-node fleet and consumed the task router's entire 12s
        synchronous budget before a single dispatch tick could run.

        `budget_seconds=None` uses DEFAULT_FLEET_FANOUT_BUDGET_SECONDS. The
        answer is always a listing, never an exception: a partial fleet view
        with the gaps named is strictly more useful than a 500.
        """
        sessions: list[dict[str, Any]] = []
        unreachable: list[dict[str, Any]] = []
        started = time.monotonic()
        budget = float(budget_seconds if budget_seconds is not None
                       else DEFAULT_FLEET_FANOUT_BUDGET_SECONDS)
        # Health probing gets at most HALF the budget. Without that split a
        # fleet where several nodes are simultaneously due a probe could spend
        # the whole clock deciding who is online and leave nothing to ask them
        # anything -- every node would then be reported `timeout` and the
        # listing would come back empty, which is the worst possible answer.
        nodes = self.list_nodes(budget_seconds=max(MIN_BOUNDED_NODE_PROBE_SECONDS, budget / 2))
        askable: list[tuple[str, Any]] = []
        by_id: dict[str, Any] = {}
        complete_listings: dict[str, set[str]] = {}
        for node in nodes:
            by_id[node.id] = node
            if node.status != NODE_ONLINE:
                unreachable.append({"node_id": node.id, "node_name": node.display_name, "status": node.status})
                continue
            client = self._clients.get(node.id)
            if client is None:
                unreachable.append({"node_id": node.id, "node_name": node.display_name, "status": "no_client"})
                continue
            askable.append((node.id, client))
        remaining = max(MIN_BOUNDED_NODE_PROBE_SECONDS, budget - (time.monotonic() - started))
        if len(askable) == 1 and isinstance(askable[0][1], LocalNodeClient):
            node_id, client = askable[0]
            answers = _fanout([(node_id, self._session_lister(client, remaining))],
                              budget_seconds=remaining, label="sessions")
        else:
            answers = self._session_reads.list(
                [(node_id, lambda seconds, client=client: self._session_lister(client, seconds)())
                 for node_id, client in askable], budget_seconds=remaining)
        for node_id, _client in askable:
            node = by_id[node_id]
            ok, value = answers.get(node_id, (False, TimeoutError("no answer")))
            if not ok:
                status = "timeout" if isinstance(value, TimeoutError) else "error"
                unreachable.append({"node_id": node.id, "node_name": node.display_name,
                                    "status": status, "detail": str(value)})
                continue
            listing = value if isinstance(value, dict) else {}
            if "sessions" in listing and "error" not in listing:
                self._reconcile_ownership(node.id, listing)
                complete_listings[node.id] = {
                    row["name"] for row in listing.get("sessions", [])
                    if isinstance(row, dict) and isinstance(row.get("name"), str)}
            for row in listing.get("sessions", []):
                row = dict(row)
                row.setdefault("node_id", node.id)
                row.setdefault("node_name", node.display_name)
                # `allowed` is a DEPRECATED alias of read authorization, kept
                # only so older callers keep working. A remote agent old
                # enough to still compute it from its own session-name
                # whitelist reports False for sessions this fleet can plainly
                # read -- which is exactly the contradictory
                # "allowed=false next to effective_read=true" state the
                # default-open model exists to remove, and it survived here
                # because the local listing was normalised and this merge was
                # not. Never widens access: it only restates the answer
                # effective_read already gave.
                if "effective_read" in row:
                    row["allowed"] = bool(row["effective_read"])
                sessions.append(row)
        # list-then-inspect is the TokenGuard / Code Mode pattern: without
        # this, every bare name inspected after a listing paid its own cold
        # fleet probe (8 panes: 14.2s cold vs 266ms warm, production HP
        # 2026-12-27).
        self._cache_listed_locations(complete_listings, now=time.monotonic())
        unreachable.sort(key=lambda entry: str(entry.get("node_id") or ""))
        return {"sessions": sessions, "unreachable_nodes": unreachable,
                "listed_in_seconds": round(time.monotonic() - started, 3)}

    @staticmethod
    def _session_lister(client: Any, timeout_seconds: float):
        """One node's listing call, with its own per-node socket timeout.

        The fan-out budget stops US waiting; this stops the SOCKET waiting,
        which is what keeps an abandoned future from holding a connection open
        long after the answer stopped being wanted.
        """
        def call() -> dict[str, Any]:
            try:
                return client.list_sessions(
                    timeout_seconds=min(MAX_BOUNDED_NODE_PROBE_SECONDS * 2, timeout_seconds))
            except TypeError:
                # A client old enough not to accept a timeout still works --
                # it is simply bounded by the fan-out budget alone.
                return client.list_sessions()
        return call

    def terminal_list_killed_sessions(self) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        for node in self.list_nodes():
            if node.status != NODE_ONLINE:
                continue
            client = self._clients.get(node.id)
            if client is None:
                continue
            try:
                listing = client.list_killed_sessions()
            except NodeClientError:
                continue
            for row in listing.get("killed_sessions", []):
                row = dict(row)
                row.setdefault("node_id", node.id)
                row.setdefault("node_name", node.display_name)
                entries.append(row)
        return {"killed_sessions": entries}

    # -- node views (dashboard/doctor) ---------------------------------------

    def list_nodes(self, *, budget_seconds: float | None = None) -> list[Node]:
        # Watchdog (task: "theo dõi và noti khi node rớt đột ngột"): every
        # fleet-wide status read already happening here (dashboard's own
        # periodic /dashboard/api/nodes poll) doubles as the reconcile
        # pass that detects an ONLINE -> DEGRADED/OFFLINE transition --
        # zero extra network cost, same discipline session_registry's own
        # reconcile-as-a-listing-side-effect already uses. Never let a
        # registry bug break node listing itself.
        try:
            self.registry.sync_status_transitions()
        except Exception:  # noqa: BLE001
            pass
        registered = list(self.registry.list())
        # NodeHealthService.evaluate already answers from cache inside its
        # probe interval or failure backoff. Failed nodes must reach evaluate
        # again so expired backoff can trigger recovery. The fan-out
        # is for the OTHER case: when several nodes are all due a probe, each
        # one is a real network round trip and doing them in a row is how a
        # fleet listing becomes seconds long. Order is restored afterwards so
        # the answer stays the registry's own stable order.
        work = []
        cached: dict[str, Node] = {}
        for node in registered:
            client = self._clients.get(node.id)
            if client is None:
                cached[node.id] = self.node_health._cached(node)
                continue
            work.append((node.id, self._node_evaluator(node, client)))
        answers = _fanout(work, budget_seconds=budget_seconds, label="health")
        result: list[Node] = []
        for node in registered:
            if node.id in cached:
                result.append(cached[node.id])
                continue
            ok, value = answers.get(node.id, (False, TimeoutError("no answer")))
            if ok and isinstance(value, Node):
                result.append(value)
                continue
            # A probe that timed out or raised is NOT evidence the node is
            # gone -- it is evidence we did not find out in time. The durable
            # last-known state is the honest answer, and the next pass (or an
            # explicit force_probe) will settle it.
            _LOGGER.debug("controller: health probe for node %s did not complete (%s)", node.id, value)
            result.append(self.node_health._cached(node))
        return result

    def _node_evaluator(self, node: Node, client: Any):
        def call() -> Node:
            return self.node_health.evaluate(node, client)
        return call

    def node_status_bounded(self, node_id: str, *, budget_seconds: float) -> Node | None:
        """node_status that cannot spend more than `budget_seconds` on a probe.

        When the owner's execution-health probe is due, node_status runs it
        inline: a transport /v1/health plus an execution probe, each with its
        own multi-second HTTP timeout. A bounded status read (start preflight,
        wait slices) must not inherit that. The probe keeps running on a
        daemon thread (holding the node-health lock, so no duplicate starts)
        and persists its verdict for the next caller; this caller uses the
        last-known state, the same rule list_nodes applies under a deadline.
        """
        box: dict[str, Any] = {}
        done = threading.Event()

        def run() -> None:
            try:
                box["node"] = self.node_status(node_id)
            except Exception as exc:  # noqa: BLE001 -- last-known state answers instead
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=run, daemon=True, name=f"node-health-{node_id}").start()
        if done.wait(max(0.0, float(budget_seconds))) and "error" not in box:
            return box["node"]
        _LOGGER.debug("controller: owner health for %s not settled within %.2fs; using last-known state",
                      node_id, budget_seconds)
        node = self.registry.get(node_id)
        return None if node is None else self.node_health._cached(node)

    def node_status(self, node_id: str) -> Node | None:
        node = self.registry.get(node_id)
        if node is None:
            return None
        client = self._clients.get(node_id)
        if client is None:
            return self.node_health._cached(node)
        return self.node_health.evaluate(node, client)

    def node_health_status(self, node_id: str | None = None, *, force_probe: bool = False) -> dict[str, Any]:
        if node_id is not None:
            node = self.registry.get(node_id)
            if node is None:
                return {"error": "NODE_NOT_FOUND", "node_id": node_id}
            client = self._clients.get(node_id)
            evaluated = (self.node_health.evaluate(node, client, force_probe=force_probe)
                         if client is not None else self.node_health._cached(node))
            from .node_models import node_to_dict
            return {"node": node_to_dict(evaluated),
                    "summary": self.node_health.summary([evaluated])}
        nodes = []
        for node in self.registry.list():
            client = self._clients.get(node.id)
            nodes.append(self.node_health.evaluate(node, client, force_probe=force_probe)
                         if client is not None else self.node_health._cached(node))
        from .node_models import node_to_dict
        return {"nodes": [node_to_dict(node) for node in nodes],
                "summary": self.node_health.summary(nodes)}

    def node_health_summary(self) -> dict[str, Any]:
        nodes = self.list_nodes()
        return self.node_health.summary(nodes)

    def connection_status(self, node_id: str | None = None, *,
                          force_probe: bool = False) -> dict[str, Any]:
        """One compact connection answer for Commander-like clients/UI.

        All probing remains delegated to NodeHealthService, so this endpoint
        inherits its bounded timeout, durable backoff and per-node probe lock.
        """
        if node_id is not None:
            node = self.registry.get(node_id)
            if node is None:
                return {"error": "NODE_NOT_FOUND", "node_id": node_id}
            client = self._clients.get(node_id)
            evaluated = (self.node_health.evaluate(node, client, force_probe=force_probe)
                         if client is not None else self.node_health._cached(node))
            return {"node": self.connection_manager.node_view(evaluated)}
        nodes = []
        for node in self.registry.list():
            client = self._clients.get(node.id)
            nodes.append(self.node_health.evaluate(node, client, force_probe=force_probe)
                         if client is not None else self.node_health._cached(node))
        return self.connection_manager.fleet_view(nodes)

    def reconcile_remote_node_health(self) -> list[Node]:
        """Periodic remote-only probe pass.

        Local heartbeat refresh stays owned by the existing MCP/dashboard
        request path; the local client has no autonomous recovery action.
        Remote nodes are where opt-in supervised restart can help without an
        operator keeping a status page open.
        """
        results = []
        for node in self.registry.list():
            if node.id == self.local_node_id:
                continue
            client = self._clients.get(node.id)
            results.append(self.node_health.evaluate(node, client)
                           if client is not None else self.node_health._cached(node))
        return results

    def node_sessions(self, node_id: str) -> dict[str, Any]:
        node = self.node_status(node_id)
        if node is None:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        if node.status != NODE_ONLINE:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id,
                    "health_state": node.health_state,
                    "detail": node.last_error or "node execution health is not OK"}
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id}
        try:
            return client.list_sessions()
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}

    # -- watchdog: node online/offline transitions ---------------------------

    def terminal_watchdog_node_events(self, *, unacknowledged_only: bool = False, limit: int = 50) -> dict[str, Any]:
        events = self.registry.list_status_events(unacknowledged_only=unacknowledged_only, limit=limit)
        return {"events": events}

    def terminal_watchdog_acknowledge_node_event(self, event_id: int, *, by: str | None = None) -> dict[str, Any]:
        ok = self.registry.acknowledge_status_event(event_id, by=by)
        if not ok:
            return {"error": "EVENT_NOT_FOUND", "event_id": event_id}
        return {"event_id": event_id, "acknowledged": True}

    # -- watchdog: session-dropped-unexpectedly events, FLEET-WIDE -----------
    # (extends the earlier local-node-only pass, task's own explicit "mở
    # rộng fleet-wide cho session drop"). Each node's own session_
    # registry.db only ever knows about ITS OWN sessions -- there is no
    # shared/central store to query directly (deliberately: a node keeps
    # working and detecting its own drops even fully network-partitioned
    # from the controller) -- so this asks every currently-ONLINE node in
    # parallel-in-spirit (sequentially here, same as terminal_knowledge_
    # search_fleet, since NodeClient calls are already fast local-process
    # calls or short HTTP round-trips) and merges, tolerating one node's
    # failure without losing another's results or failing the whole call.

    def terminal_watchdog_session_events_fleet(self, *, unacknowledged_only: bool = False,
                                               limit: int = 50) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        for node in self.list_nodes():
            if node.status != NODE_ONLINE:
                errors[node.id] = node.last_error or f"node health={node.health_state}"
                continue
            client = self._clients.get(node.id)
            if client is None:
                continue
            try:
                response = client.watchdog_session_events(unacknowledged_only=unacknowledged_only, limit=limit)
            except NodeClientError as exc:
                errors[node.id] = str(exc)
                continue
            if "error" in response:
                errors[node.id] = str(response["error"])
                continue
            for row in response.get("events", []):
                # Same real bug class as terminal_knowledge_search_fleet
                # above (see its own comment): each event row already
                # carries "node_id" from session_registry.py's own DB
                # column, always "local" from THAT node's own private
                # point of view -- an explicit overwrite, never
                # setdefault(), or every remote node's events would be
                # mislabeled "local".
                row["node_id"] = node.id
                results.append(row)
        results.sort(key=lambda e: e.get("detected_at", ""), reverse=True)
        return {"events": results[:limit], "node_errors": errors}

    def terminal_watchdog_acknowledge_session_event(self, node_id: str, event_id: int, *,
                                                    by: str | None = None) -> dict[str, Any]:
        """Unlike the node-level acknowledge above (one shared table, no
        node to route to), a session-drop event only exists on the ONE
        node that detected it -- `node_id` (from the fleet listing's own
        already-corrected tag above) says which."""
        client = self._clients.get(node_id)
        if client is None:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        try:
            result = client.watchdog_acknowledge_session_event(event_id, by=by)
        except NodeClientError as exc:
            return {"error": "NODE_UNREACHABLE", "node_id": node_id, "detail": str(exc)}
        if isinstance(result, dict):
            result.setdefault("node_id", node_id)
        return result

    def test_connection(self, node_id: str) -> dict[str, Any]:
        node = self.registry.get(node_id)
        if node is None:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        if node_id == self.local_node_id:
            return {"ok": True, "latency_ms": 0.0}
        client = self._clients.get(node_id)
        if client is None or not isinstance(client, RemoteNodeClient):
            return {"ok": False, "detail": "no remote client configured for this node"}
        ok, latency_ms, detail = client.ping()
        return {"ok": ok, "latency_ms": latency_ms, "detail": detail}

    def set_draining(self, node_id: str, draining: bool) -> dict[str, Any]:
        ok = self.registry.set_draining(node_id, draining)
        if not ok:
            return {"error": "NODE_NOT_FOUND", "node_id": node_id}
        return {"node_id": node_id, "draining": draining}

    def choose_node_for(self, *, agent_type: str = "shell", platform: str | None = None) -> PlacementResult:
        return choose_node(self.list_nodes(), required_agent_type=agent_type, required_platform=platform)



def build_default_controller(terminal: "TerminalService") -> ControllerService:
    """The single-node fallback used when a caller of build_mcp()/
    register_dashboard() doesn't pass its own ControllerService --
    exercised by every test in this project (30+ call sites predate this
    feature) and by any future ad-hoc embedding of this project's
    services, never by the real production entry point.

    Deliberately backed by a PRIVATE, per-call temp-file registry, never
    NodeRegistry()'s own real default path
    (~/.local/state/terminal-mcp/nodes.db) -- that path is real
    production state; a test (or any other caller not deliberately
    opting into multi-node persistence) constructing a plain
    `register_dashboard(server, service)` must never write a "local" node
    row into it. This is not a hypothetical: exactly that happened once,
    caught by this feature's own test suite run polluting the real file
    on this very host, before this function existed -- see
    docs/multi-node.md. server_http.py's own main() builds and passes an
    EXPLICIT, persistent ControllerService (the real default path) to
    both build_mcp and register_dashboard instead of ever relying on this
    fallback, so the live production deployment is unaffected either way.

    A plain SQLite file (not ":memory:") is used on purpose: NodeRegistry
    opens a fresh connection per call (the same pattern as every other
    store in this project), and SQLite's ":memory:" database is private
    to a single connection -- every value written would vanish the
    instant that connection closes, breaking basic register-then-read
    within the very same test. A real (temp, auto-cleaned-by-the-OS)
    file behaves identically to production, just never in a real
    location."""
    workspace_root = (terminal.config.session_lifecycle.allowed_cwd_roots[0]
                      if terminal.config.session_lifecycle.allowed_cwd_roots else "/")
    temp_dir = str(ephemeral_state_dir("nodes"))
    registry = NodeRegistry(Path(temp_dir) / "nodes.db")
    return ControllerService(registry, local_client=LocalNodeClient(terminal), local_workspace_root=workspace_root,
                             node_health_config=terminal.config.nodes.health)
