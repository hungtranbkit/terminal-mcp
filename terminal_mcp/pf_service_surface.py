"""PF service surface: a least-privilege, authenticated write path for ProjectFlow.

Typed blocker AUTHENTICATED_WRITE_SURFACE_ABSENT (PF owner proposal, TMCP #172
comment 7435194952). Production `/mcp` carries no identity: reach is the only
authority, so with pf-fence-v1/v2 ON every fenced call is (correctly)
FENCE_PRINCIPAL_REQUIRED and the ProjectFlow bridge cannot run.

This module adds a SEPARATE surface, never a change to `/mcp`:

- Opt-in, default OFF (`TERMINAL_MCP_PF_SURFACE=1`). Its own listener: loopback
  always, plus only the addresses in `TERMINAL_MCP_PF_SURFACE_BIND`, and an own
  source allowlist (`TERMINAL_MCP_PF_SURFACE_ALLOWED_CIDRS`, default loopback).
  No tunnel route is added anywhere.
- Exactly three tools: `supervise`, `supervise_status`, `supervise_capabilities`.
  Each is a thin wrapper over the SAME `CompactTerminalTools._supervise_turn`
  (the same DirectTaskSupervisor, store and loop as `/mcp`): no second
  scheduler, store or loop. No send/send_keys/create_session/shell.
- Authentication: the MCP SDK `token_verifier` (bearer middleware), backed by
  `ServiceCredentialStore`, a separate-file `NodeCredentialStore` (sha256 at
  rest, token_id fingerprints, ACTIVE/GRACE/REVOKED, rotation). Node tokens and
  observer OAuth live in other stores and can never verify here.
- The service principal is bound SERVER-SIDE: a token maps to its principal id
  in the store, and `TERMINAL_MCP_PF_SURFACE_PRINCIPALS` grants that principal
  its scopes. An unbound principal is refused. The principal becomes
  `AccessToken.client_id`, so `DispatchPrincipal.from_authenticated_mcp`
  yields `service`, which the fence authority binding
  (`TERMINAL_MCP_PF_FENCE_AUTHORITIES`, #172) must still name.
- Scopes per action: `pf.supervise` for supervise, `pf.status` for status and
  capabilities. Every refusal is audited with the token_id only.

Minting, rotation and binding a production credential are admin actions
(`python -m terminal_mcp.pf_service_token`); nothing here creates one.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from .dispatch_principal import DispatchPrincipal
from .node_credentials import NodeCredentialStore, VerifyResult, UNKNOWN, token_hash

_log = logging.getLogger(__name__)

ENV_ENABLED = "TERMINAL_MCP_PF_SURFACE"
ENV_PORT = "TERMINAL_MCP_PF_SURFACE_PORT"
ENV_BIND = "TERMINAL_MCP_PF_SURFACE_BIND"
ENV_ALLOWED_CIDRS = "TERMINAL_MCP_PF_SURFACE_ALLOWED_CIDRS"
ENV_PRINCIPALS = "TERMINAL_MCP_PF_SURFACE_PRINCIPALS"
ENV_CREDENTIALS_DB = "TERMINAL_MCP_PF_SERVICE_CREDENTIALS_DB"

DEFAULT_PORT = 8768
PATH = "/pf/mcp"
SCOPE_SUPERVISE = "pf.supervise"
SCOPE_STATUS = "pf.status"
SCOPES = frozenset({SCOPE_SUPERVISE, SCOPE_STATUS})
TOOL_SCOPES = {"supervise": SCOPE_SUPERVISE, "supervise_status": SCOPE_STATUS,
               "supervise_capabilities": SCOPE_STATUS}
# Only the supervise arguments PF needs; anything else is refused, not ignored.
SUPERVISE_ARG_KEYS = frozenset({"fence", "mode", "steps", "max_continuations", "continue_text"})
LOOPBACK_CIDRS = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))

_PRINCIPAL_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class SurfaceConfigError(ValueError):
    """A PF surface setting is invalid: the surface refuses to start."""


def enabled(environ=None) -> bool:
    return (environ if environ is not None else os.environ).get(ENV_ENABLED, "0") == "1"


def parse_principals(raw: str | None) -> dict[str, frozenset[str]]:
    """`principal=scope+scope,principal2=scope` -> {principal: scopes}. Strict:
    an unknown scope or a malformed entry is a startup error, never ignored."""
    bound: dict[str, frozenset[str]] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, scopes = entry.partition("=")
        name = name.strip()
        parts = frozenset(s.strip() for s in scopes.split("+") if s.strip())
        if not sep or not _PRINCIPAL_RE.match(name) or not parts or not parts <= SCOPES or name in bound:
            raise SurfaceConfigError(f"invalid {ENV_PRINCIPALS} entry {entry!r}")
        bound[name] = parts
    return bound


def parse_allowed_cidrs(raw: str | None) -> tuple:
    if not (raw or "").strip():
        return LOOPBACK_CIDRS
    networks = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=True)
        except ValueError as exc:
            raise SurfaceConfigError(f"invalid {ENV_ALLOWED_CIDRS} entry {item!r}") from exc
        if network.prefixlen == 0:
            raise SurfaceConfigError(f"{ENV_ALLOWED_CIDRS} must not allow every address")
        networks.append(network)
    return tuple(networks) + LOOPBACK_CIDRS


def parse_binds(raw: str | None) -> tuple[str, ...]:
    binds = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            address = ipaddress.ip_address(item)
        except ValueError as exc:
            raise SurfaceConfigError(f"invalid {ENV_BIND} address {item!r}") from exc
        if address.is_unspecified:
            raise SurfaceConfigError(f"{ENV_BIND} must name an address, not {item}")
        if address.version != 4:  # the shared listener builder is IPv4-only
            raise SurfaceConfigError(f"{ENV_BIND} supports IPv4 addresses only, not {item}")
        binds.append(str(address))
    return tuple(binds)


def default_credentials_path() -> Path:
    override = os.environ.get(ENV_CREDENTIALS_DB)
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "pf-service-credentials.db"


class ServiceCredentialStore(NodeCredentialStore):
    """Service tokens: the node-credential model in its OWN file (another trust
    domain), keyed by service principal id, with an audit trail."""

    def __init__(self, path: str | Path | None = None) -> None:
        super().__init__(path if path is not None else default_credentials_path())
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        with self._connection() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS service_auth_audit ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, principal TEXT,"
                " token_id TEXT, event TEXT NOT NULL, detail TEXT)")

    def lookup_verify(self, token: str) -> tuple[str | None, VerifyResult]:
        """Find the principal a token belongs to, then verify it (fail closed)."""
        if not isinstance(token, str) or not token:
            return None, VerifyResult(UNKNOWN, None, "no token presented")
        record = self._by_hash(token_hash(token))
        if record is None:
            return None, VerifyResult(UNKNOWN, None, "token is not recognised")
        return record.node_id, self.verify(record.node_id, token)

    def audit(self, event: str, *, principal: str | None = None, token_id: str | None = None,
              detail: str = "") -> None:
        try:
            with self._connection() as connection:
                connection.execute(
                    "INSERT INTO service_auth_audit (at, principal, token_id, event, detail) VALUES (?,?,?,?,?)",
                    (time.time(), principal, token_id, event, str(detail)[:200]))
        except sqlite3.Error:
            _log.warning("pf surface: audit write failed for event %s", event)

    def audit_rows(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM service_auth_audit ORDER BY id").fetchall()
        return [dict(row) for row in rows]


class PfServiceTokenVerifier:
    """SDK TokenVerifier. Returns an AccessToken whose client_id is the
    server-side bound principal and whose scopes come from the binding, never
    from the client. Anything else returns None (the SDK answers 401)."""

    def __init__(self, store: ServiceCredentialStore, principals: dict[str, frozenset[str]]):
        self.store = store
        self.principals = dict(principals)

    async def verify_token(self, token: str) -> AccessToken | None:
        principal, result = self.store.lookup_verify(token)
        if not result.accepted:
            self.store.audit("VERIFY_REFUSED", principal=principal, token_id=result.token_id,
                             detail=result.verdict)
            return None
        scopes = self.principals.get(principal or "")
        if not scopes:
            self.store.audit("PRINCIPAL_UNBOUND", principal=principal, token_id=result.token_id)
            return None
        # The token field never carries the secret onward, only its fingerprint.
        return AccessToken(token=f"pf-service:{result.token_id}", client_id=principal,
                           scopes=sorted(scopes), expires_at=None)


def build_pf_mcp(compact_tools, verifier: PfServiceTokenVerifier, *, resource_url: str) -> MCPServer:
    """The three-tool surface over the SAME supervisor `compact_tools` uses."""
    server = MCPServer(
        name="terminal-mcp-pf",
        description="ProjectFlow service surface: supervised dispatch only",
        instructions=("Service-to-service surface for the ProjectFlow supervisor. Tools: supervise, "
                      "supervise_status, supervise_capabilities. No terminal, shell or session tools."),
        auth=AuthSettings(issuer_url=resource_url, resource_server_url=resource_url, required_scopes=[]),
        token_verifier=verifier,
    )
    store = verifier.store

    def authorize(tool: str):
        token = get_access_token()
        if token is None:  # the bearer middleware already refused; belt and braces
            return None, {"status": "FAILED", "error": "PF_AUTH_REQUIRED", "action": tool}
        required = TOOL_SCOPES[tool]
        if required not in (token.scopes or []):
            store.audit("SCOPE_DENIED", principal=token.client_id, token_id=token.token.split(":", 1)[-1],
                        detail=f"{tool} needs {required}")
            return None, {"status": "FAILED", "error": "PF_SCOPE_DENIED", "action": tool,
                          "required_scope": required}
        return DispatchPrincipal.from_authenticated_mcp(token), None

    @server.tool()
    def supervise(target: str, text: str | None = None, idempotency_key: str | None = None,
                  title: str | None = None, args: dict | None = None) -> dict:
        """Start (or deduplicate) one supervised task on `target`. args: fence, mode,
        steps, max_continuations, continue_text."""
        principal, refused = authorize("supervise")
        if refused:
            return refused
        args = args if isinstance(args, dict) else {}
        extra = sorted(set(args) - SUPERVISE_ARG_KEYS)
        if extra:
            return {"status": "FAILED", "error": "PF_ARGUMENT_NOT_ALLOWED", "action": "supervise",
                    "arguments": extra}
        # Every dispatch on this surface is fenced and keyed (Codex review of
        # #174 at bb3d053): the shared supervisor checks principal/authority/
        # generation only when a fence is given, so an unfenced start would
        # bypass the authority binding and stale-holder protection.
        if not isinstance(args.get("fence"), dict) or not args["fence"]:
            return {"status": "FAILED", "error": "PF_FENCE_REQUIRED", "action": "supervise"}
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            return {"status": "FAILED", "error": "PF_IDEMPOTENCY_KEY_REQUIRED", "action": "supervise"}
        return compact_tools._supervise_turn("supervise", target=target, text=text, task_id=None,
                                             args=args, idempotency_key=idempotency_key, title=title,
                                             principal=principal)

    @server.tool()
    def supervise_status(task_id: str | None = None, idempotency_key: str | None = None,
                         target: str | None = None) -> dict:
        """Read one supervised task (task_id or idempotency_key) or a target's active tasks."""
        principal, refused = authorize("supervise_status")
        if refused:
            return refused
        # A pure read (Codex review of #174 at 69f2f35, P1): the shared status
        # path refreshes (ticks) the task, which can send a continuation, and
        # pf.status must never cause a pane write. The DirectTaskLoop keeps
        # advancing tasks; this surface only reads the durable state.
        supervisor = compact_tools.direct_tasks

        def read(task):
            # A FINISHED task still gets late-completion detection (Codex review
            # of #174 at 0e60ec4, P2): for a completed task, refresh only reads
            # the pane tail/status and records the marker -- it never writes to
            # the pane. An active task is never refreshed (no tick, no send).
            finished = task is not None and task.get("completed_at") is not None
            return supervisor.get(task["task_id"], refresh=finished) if task is not None else None

        if task_id:
            stored = supervisor.store.get(task_id) if isinstance(task_id, str) else None
            result = read(stored) if stored is not None else supervisor.get(task_id, refresh=False)
        elif idempotency_key:
            stored = supervisor.store.by_idempotency_key(idempotency_key)
            result = read(stored) if stored is not None else supervisor.get_by_key(idempotency_key, refresh=False)
        elif target:
            result = {"status": "OK", "tasks": supervisor.active_for(str(target).strip())}
        else:
            result = {"status": "FAILED", "error": "TASK_ID_REQUIRED",
                      "accepted": ["task_id", "idempotency_key", "target"]}
        return {**result, "action": "supervise_status"}

    @server.tool()
    def supervise_capabilities() -> dict:
        """The receiver's supervise capabilities (read-only)."""
        principal, refused = authorize("supervise_capabilities")
        if refused:
            return refused
        return compact_tools._supervise_turn("supervise_capabilities", target=None, text=None, task_id=None,
                                             args=None, idempotency_key=None, principal=principal)

    return server


class SourceAllowlistMiddleware:
    """Refuse any connection whose source address is outside the allowlist."""

    def __init__(self, app, *, allowed_cidrs):
        self.app = app
        self.allowed = tuple(allowed_cidrs)

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            try:
                address = ipaddress.ip_address(client[0]) if client else None
            except ValueError:
                address = None
            if address is None or not any(address.version == n.version and address in n for n in self.allowed):
                if scope["type"] == "http":
                    await send({"type": "http.response.start", "status": 403,
                                "headers": [(b"content-type", b"text/plain")]})
                    await send({"type": "http.response.body", "body": b"forbidden"})
                return
        await self.app(scope, receive, send)


def build_pf_app(compact_tools, *, store: ServiceCredentialStore, principals: dict[str, frozenset[str]],
                 allowed_cidrs, port: int, binds: tuple[str, ...] = ()):
    """Stateless JSON over streamable HTTP: no server-side session to lose on
    a restart; every call is authenticated on its own. The SDK's DNS-rebinding
    guard accepts only the Host values of this surface's own sockets."""
    resource_url = f"http://127.0.0.1:{port}{PATH}"
    verifier = PfServiceTokenVerifier(store, principals)
    server = build_pf_mcp(compact_tools, verifier, resource_url=resource_url)
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    hosts += [f"[{b}]:{port}" if ":" in b else f"{b}:{port}" for b in binds]
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                         allowed_origins=[])
    app = server.streamable_http_app(streamable_http_path=PATH, json_response=True, stateless_http=True,
                                     transport_security=security)
    app.add_middleware(SourceAllowlistMiddleware, allowed_cidrs=allowed_cidrs)
    return app


def build_from_env(compact_tools, environ=None):
    """(app, port, binds) when enabled, else None. Invalid settings raise
    SurfaceConfigError (the surface does not start; /mcp is unaffected)."""
    environ = environ if environ is not None else os.environ
    if not enabled(environ):
        return None
    principals = parse_principals(environ.get(ENV_PRINCIPALS))
    allowed = parse_allowed_cidrs(environ.get(ENV_ALLOWED_CIDRS))
    binds = parse_binds(environ.get(ENV_BIND))
    try:
        port = int(environ.get(ENV_PORT, str(DEFAULT_PORT)))
    except ValueError as exc:
        raise SurfaceConfigError(f"invalid {ENV_PORT}") from exc
    if not 1024 <= port <= 65535:
        raise SurfaceConfigError(f"{ENV_PORT} must be 1024..65535")
    path = environ.get(ENV_CREDENTIALS_DB)
    store = ServiceCredentialStore(Path(path).expanduser() if path else None)
    app = build_pf_app(compact_tools, store=store, principals=principals, allowed_cidrs=allowed,
                       port=port, binds=binds)
    return app, port, binds
