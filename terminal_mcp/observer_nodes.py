"""Read-only clients for the OTHER nodes, for the public observer only.

The observer (observer_app.py) is the one surface reachable from the
internet, so its read-only promise has to hold for remote nodes too. A
node agent's bearer token is a FULL token: with it, RemoteNodeClient can
send keys, create and kill sessions, put files and restart the agent. The
observer therefore never holds a RemoteNodeClient itself. Every remote
client its ControllerService builds is a ReadOnlyNodeClient, which:

1. **Has no write method at all.** It exposes a fixed allowlist of read
   calls (READ_ONLY_CLIENT_METHODS). Anything else -- send_text, send_keys,
   create_session, kill_session, put_file, self_heal, set_permissions,
   worktree_cleanup, fleet_exchange, memory_request ... -- does not exist
   on the object, so a controller path that would write raises
   AttributeError (and the many `getattr(client, "x", None)` probes in the
   controller simply see "this client cannot do that").
2. **Can only send GET.** The wrapped transport refuses any other HTTP
   method before a byte leaves the process, so even a read method that
   someday grew a POST could not reach the node through this object.
3. **Only names repo operations from repo_read.OPERATIONS.** The node
   agent enforces the same table; checking here as well means a bad name
   never travels.

Layer 1 is the guarantee; 2 and 3 are belts on the same braces, each
covered by tests/test_observer_remote_nodes.py.
"""
from __future__ import annotations

from typing import Any

from . import repo_read
from .node_client import DEFAULT_HTTP_TIMEOUT_SECONDS, NodeClientError, RemoteNodeClient

# The exact read surface. Written out, like observer_app.OBSERVER_TOOL_NAMES,
# because "what can the public endpoint ask another machine to do" must only
# ever change by a deliberate edit with a reviewer looking at it. Every one
# of these is a GET on the node agent.
READ_ONLY_CLIENT_METHODS = frozenset({
    # session reads -- what terminal_list_sessions / status / tail /
    # capture / batch_inspect route to
    "list_sessions",
    "status",
    "tail",
    "capture",
    "get_task_label",
    "registry_list",
    "list_killed_sessions",
    # node health -- what NodeHealthService.evaluate probes to decide
    # whether a node is ONLINE (self_heal is deliberately absent)
    "health",
    "execution_probe",
    "metrics",
    "ping",
    # repo reads -- what repo_service routes the repo_* tools to
    "resolve_cwd",
    "repo_evidence",
    "repo_op",
})


class ReadOnlyTransportError(NodeClientError):
    """Raised when anything tries to send a non-GET request through a
    ReadOnlyNodeClient. Never expected in practice; its existence is the
    point."""


class _GetOnlyRemoteClient(RemoteNodeClient):
    """The transport underneath ReadOnlyNodeClient: a RemoteNodeClient whose
    single network chokepoint refuses every method but GET."""

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if method.upper() != "GET":
            raise ReadOnlyTransportError(
                f"read-only observer refused {method} {path}: only GET reaches another node",
                error_code="READ_ONLY")
        return super()._request(method, path, **kwargs)


class ReadOnlyNodeClient:
    """A remote node as the public observer sees it: reads only.

    Built through read_only_remote_client(), which matches the
    (endpoint, token, *, timeout) shape ControllerService passes to its
    remote_client_factory."""

    __slots__ = ("_inner", "base_url")

    def __init__(self, base_url: str, token: str, *,
                 timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> None:
        self._inner = _GetOnlyRemoteClient(base_url, token, timeout=timeout)
        self.base_url = self._inner.base_url

    # -- session reads ----------------------------------------------------

    def list_sessions(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        return self._inner.list_sessions(timeout_seconds=timeout_seconds)

    def status(self, session: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        return self._inner.status(session, timeout_seconds=timeout_seconds)

    def tail(self, session: str, lines: int | None = None, *, ansi: bool = False) -> dict[str, Any]:
        return self._inner.tail(session, lines, ansi=ansi)

    def capture(self, session: str, start_line: int | None = None) -> dict[str, Any]:
        return self._inner.capture(session, start_line)

    def get_task_label(self, session: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        return self._inner.get_task_label(session, timeout_seconds=timeout_seconds)

    def registry_list(self, *, recoverable_only: bool = False) -> dict[str, Any]:
        return self._inner.registry_list(recoverable_only=recoverable_only)

    def list_killed_sessions(self) -> dict[str, Any]:
        return self._inner.list_killed_sessions()

    # -- node health --------------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self._inner.health()

    def execution_probe(self, timeout_seconds: float = 3.0) -> dict[str, Any]:
        return self._inner.execution_probe(timeout_seconds)

    def metrics(self) -> dict[str, Any]:
        return self._inner.metrics()

    def ping(self) -> tuple[bool, float | None, str | None]:
        return self._inner.ping()

    # -- repo reads -----------------------------------------------------------

    def resolve_cwd(self, cwd: str | None = None) -> dict[str, Any]:
        return self._inner.resolve_cwd(cwd)

    def repo_evidence(self, cwd: str) -> dict[str, Any]:
        return self._inner.repo_evidence(cwd)

    def repo_op(self, op: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
        if op not in repo_read.OPERATIONS:
            return {"error": repo_read.INVALID_ARGUMENT, "op": op,
                    "detail": f"unknown repo operation; known: {', '.join(repo_read.OPERATION_NAMES)}"}
        return self._inner.repo_op(op, path, params)

    def __repr__(self) -> str:  # never shows the token
        return f"ReadOnlyNodeClient({self.base_url!r})"


def read_only_remote_client(endpoint: str, token: str, *,
                            timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS) -> ReadOnlyNodeClient:
    """ControllerService's remote_client_factory for the observer."""
    return ReadOnlyNodeClient(endpoint, token, timeout=timeout)
