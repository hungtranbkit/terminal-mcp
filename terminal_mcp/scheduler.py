"""Auto placement (task item 6) -- deterministic scoring over a list of
candidate Node snapshots, pure function, no I/O of its own (the caller
already fetched the node list from NodeRegistry.list()). Deterministic on
purpose: the exact same input node list always produces the exact same
placement decision, no randomness, so a placement can always be explained
after the fact (`reason` on the result) and reproduced in a test.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .capability_profile import CandidateView, diagnose, match_capabilities
from .node_models import CAPACITY_OVERLOADED, NODE_ONLINE, Node
from .node_registry import valid_nonnegative_integer


@dataclass(frozen=True)
class PlacementResult:
    node_id: str | None
    reason: str
    candidates_considered: int
    excluded: tuple[tuple[str, str], ...] = ()  # (node_id, why-excluded), for diagnostics/doctor
    # Machine-readable counterpart to `reason` (capability_profile.
    # diagnose): "no node registered" / "every node is busy" / "no node has
    # this capability" are three different operator actions, and `reason`
    # is one sentence that a caller would have to parse to tell them apart.
    diagnosis: dict[str, Any] = field(default_factory=dict)


AGENT_MIN_DISK_FREE_BYTES = 20 * 1024 ** 3


def agent_disk_block_reason(node: Node | None, *, required_agent_type: str,
                            min_disk_free_bytes: int = AGENT_MIN_DISK_FREE_BYTES) -> str | None:
    """Conservative admission for new agent sessions, not recovery shells.

    The controller registry is an early placement guard; this is not a
    substitute for a fresh path-specific node-local admission receipt.
    Compute from raw counters so an older collector cannot understate
    pressure through its total-block denominator.
    """
    if required_agent_type == "shell":
        return None
    if node is None or node.disk_used_bytes is None or node.disk_free_bytes is None:
        return "disk capacity unknown"
    used, available = node.disk_used_bytes, node.disk_free_bytes
    if used < 0 or available < 0 or used + available <= 0:
        return "disk capacity invalid"
    if used * 100 >= 90 * (used + available):
        return "effective disk usage >= 90%"
    floor = max(AGENT_MIN_DISK_FREE_BYTES, min_disk_free_bytes)
    if available < floor:
        return f"disk_free_bytes {available} < required {floor}"
    return None


def _eligible(node: Node, *, required_agent_type: str, min_disk_free_bytes: int,
              required_platform: str | None = None,
              required_capabilities: tuple[str, ...] = ()) -> tuple[bool, str | None]:
    """One node's eligibility gate -- ALL must pass before it's even
    scored. Returns (eligible, exclusion_reason)."""
    if node.status != NODE_ONLINE:
        return False, f"status={node.status}"
    if not node.last_heartbeat_at:
        return False, "incomplete heartbeat evidence"
    try:
        heartbeat = datetime.fromisoformat(node.last_heartbeat_at)
        if heartbeat.tzinfo is None:
            return False, "naive heartbeat evidence"
        age = (datetime.now(timezone.utc) - heartbeat).total_seconds()
    except (TypeError, ValueError):
        return False, "invalid heartbeat evidence"
    if age < 0:
        return False, "future heartbeat evidence"
    if node.tmux_session_count is None:
        return False, "incomplete capacity evidence: tmux_session_count unknown"
    if not valid_nonnegative_integer(node.tmux_session_count):
        return False, "invalid capacity evidence: tmux_session_count"
    if node.disk_free_bytes is None:
        return False, "incomplete capacity evidence: disk_free_bytes unknown"
    if not valid_nonnegative_integer(node.disk_free_bytes):
        return False, "invalid capacity evidence: disk_free_bytes"
    if node.max_sessions is not None and not valid_nonnegative_integer(node.max_sessions):
        return False, "invalid capacity evidence: max_sessions"
    if node.draining:
        return False, "draining"
    if node.capacity_status == CAPACITY_OVERLOADED:
        return False, f"overloaded ({', '.join(node.overload_reasons) or 'no reason recorded'})"
    # New work must have a verified task-volume and session-capacity sample.
    # Unknown values are safe for status/maintenance reads, but treating them
    # as zero here would admit a workload precisely when admission evidence is
    # missing.
    if node.disk_free_bytes is None:
        return False, "incomplete capacity evidence: disk_free_bytes unknown"
    if node.tmux_session_count is None:
        return False, "incomplete capacity evidence: tmux_session_count unknown"
    if required_platform is not None and node.platform != required_platform:
        # Multi-node Windows support -- a caller that explicitly needs a
        # specific platform (e.g. a session that only makes sense on
        # Windows, or a Linux-only workflow) is never silently placed on
        # the wrong one. Omitted (the default): any platform is eligible,
        # exactly today's single-platform behavior, unchanged.
        return False, f"platform={node.platform!r} != required {required_platform!r}"
    if required_agent_type not in ("shell", *node.agent_types):
        # "shell" needs no launcher at all -- every node that can run tmux
        # at all can host a plain shell session; claude/codex require the
        # node to have actually reported that capability at heartbeat time.
        return False, f"agent_type={required_agent_type!r} not in node's capabilities {node.agent_types!r}"
    missing = tuple(cap for cap in required_capabilities if cap not in node.capabilities)
    if missing:
        return False, f"missing required tools {missing!r} (has {node.capabilities!r})"
    if node.max_sessions is not None and node.tmux_session_count >= node.max_sessions:
        return False, f"at max_sessions ({node.tmux_session_count}/{node.max_sessions})"
    disk_reason = agent_disk_block_reason(node, required_agent_type=required_agent_type,
                                          min_disk_free_bytes=min_disk_free_bytes)
    if disk_reason:
        return False, disk_reason
    if valid_nonnegative_integer(node.disk_free_bytes) and node.disk_free_bytes < min_disk_free_bytes:
        return False, f"disk_free_bytes {node.disk_free_bytes} < required {min_disk_free_bytes}"
    return True, None


def _node_capability_pool(node: Node) -> tuple[str, ...]:
    """A node's routing keys, NAMESPACED so they cannot collide: a label
    literally called "linux" must never satisfy a platform requirement."""
    return (f"platform:{node.platform}",
            *(f"agent:{agent}" for agent in node.agent_types),
            *(f"tool:{tool}" for tool in node.capabilities),
            *(str(label) for label in node.labels))


def _node_requirements(*, required_agent_type: str, labels_required: tuple[str, ...],
                       required_platform: str | None,
                       required_capabilities: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The same three checks `_eligible` makes, expressed as capability
    keys so the shared diagnosis walk can classify them. "shell" is
    omitted deliberately -- every node that can run tmux can host a plain
    shell session, which is exactly what `_eligible` already says."""
    required = list(labels_required)
    if required_agent_type != "shell":
        required.append(f"agent:{required_agent_type}")
    if required_platform is not None:
        required.append(f"platform:{required_platform}")
    required.extend(f"tool:{cap}" for cap in required_capabilities)
    return tuple(required)


def _capacity_blocked(node: Node, *, min_disk_free_bytes: int, required_agent_type: str) -> bool:
    """Capacity, as opposed to capability: this node could do the work but
    has no room for it right now. Kept separate so an overloaded node that
    ALSO lacks the capability is reported as a capability gap -- the
    blocker an operator actually has to fix."""
    if node.draining or node.capacity_status == CAPACITY_OVERLOADED:
        return True
    if node.max_sessions is not None and valid_nonnegative_integer(node.tmux_session_count) and node.tmux_session_count >= node.max_sessions:
        return True
    if agent_disk_block_reason(node, required_agent_type=required_agent_type,
                               min_disk_free_bytes=min_disk_free_bytes):
        return True
    if valid_nonnegative_integer(node.disk_free_bytes) and node.disk_free_bytes < min_disk_free_bytes:
        return True
    return False


def _score(node: Node) -> tuple[float, float, float, str]:
    """Higher is better on every axis. Returned as a tuple so Python's own
    tuple comparison does lexicographic ranking with NO floating-point
    tie-breaking ambiguity: (RAM headroom, CPU/load headroom, -session
    count) in that priority order, ties broken by node id (the LAST tuple
    element) purely for determinism when every real axis is truly tied --
    never as a meaningful ranking signal of its own."""
    ram_headroom = 100.0 - (node.ram_percent_smoothed if node.ram_percent_smoothed is not None else node.ram_percent or 50.0)
    cpu = node.cpu_percent_smoothed if node.cpu_percent_smoothed is not None else node.cpu_percent
    cpu_headroom = 100.0 - cpu if cpu is not None else 50.0
    session_penalty = -(node.tmux_session_count or 0)
    return (ram_headroom, cpu_headroom, session_penalty, node.id)


def choose_node(nodes: list[Node], *, required_agent_type: str = "shell",
                min_disk_free_bytes: int = 1024 * 1024 * 1024,  # 1 GiB -- a real floor, not zero
                labels_required: tuple[str, ...] = (),
                required_platform: str | None = None,
                required_capabilities: tuple[str, ...] = (),
                excluded_node_ids: tuple[str, ...] = ()) -> PlacementResult:
    """The Auto scheduler (task item 6, extended by multi-node Windows
    support's own "Scheduler Auto phải xét platform requirement"). `nodes`
    should already be the CURRENT NodeRegistry.list() snapshot -- this
    function trusts it entirely and does no additional freshness check
    itself (status is already derived by NodeRegistry.list() at the
    moment it was called). `required_platform` ("linux"/"windows"), when
    given, excludes every node of the other platform before scoring;
    omitted (the default), platform plays no role at all -- identical to
    this function's behavior before Windows nodes existed."""
    excluded: list[tuple[str, str]] = []
    eligible: list[Node] = []
    views: list[CandidateView] = []
    required = _node_requirements(required_agent_type=required_agent_type,
                                  labels_required=labels_required,
                                  required_platform=required_platform,
                                  required_capabilities=required_capabilities)
    for node in nodes:
        if node.id in excluded_node_ids:
            excluded.append((node.id, "excluded after target-volume probe"))
            continue
        ok, reason = _eligible(node, required_agent_type=required_agent_type, min_disk_free_bytes=min_disk_free_bytes,
                               required_platform=required_platform,
                               required_capabilities=required_capabilities)
        if ok and labels_required and not set(labels_required).issubset(node.labels):
            ok, reason = False, f"missing required labels {labels_required!r} (has {node.labels!r})"
        if not ok:
            excluded.append((node.id, reason or "ineligible"))
        else:
            eligible.append(node)
        # The diagnosis view is built for EVERY node, eligible or not, from
        # the same facts -- never a second eligibility rule (the walk above
        # stays authoritative for placement).
        views.append(CandidateView(
            key=node.id, online=node.status == NODE_ONLINE,
            busy=_capacity_blocked(node, min_disk_free_bytes=min_disk_free_bytes, required_agent_type=required_agent_type),
            has_profile=True,
            capability=match_capabilities(required, detected=_node_capability_pool(node)),
            ineligible_reason=None if ok else (reason or "ineligible")))

    if not eligible:
        diagnosis = diagnose(views, required_capabilities=required)
        return PlacementResult(
            node_id=None,
            reason=(f"no eligible node [{diagnosis['code']}]: "
                   + ("; ".join(f"{nid}: {why}" for nid, why in excluded) or "no nodes registered")),
            candidates_considered=len(nodes), excluded=tuple(excluded), diagnosis=diagnosis,
        )

    eligible.sort(key=_score, reverse=True)
    winner = eligible[0]
    return PlacementResult(
        node_id=winner.id,
        reason=(f"selected {winner.id}: RAM headroom={100.0 - (winner.ram_percent_smoothed or winner.ram_percent or 0):.0f}%, "
               f"sessions={winner.tmux_session_count or 0}, capacity={winner.capacity_status}"),
        candidates_considered=len(nodes), excluded=tuple(excluded),
        diagnosis=diagnose(views, required_capabilities=required),
    )
