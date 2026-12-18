"""The public observer may READ the other nodes, never change them.

Before this, the observer only built a LocalNodeClient, so dell-5530, m910
and macbook were listed `no_client` over watch.mesflow.net while the full
server (server_http.py) could reach all three. The observer now registers
the same config-declared nodes through the same function
(node_boot.register_remote_nodes), but every remote client its controller
builds is an observer_nodes.ReadOnlyNodeClient. These tests pin the three
layers of that promise:

1. the client object has no write method at all;
2. its transport refuses every HTTP method but GET;
3. driving the observer's controller against a real (stub) node agent,
   reads work and NOTHING but GET ever reaches the node -- including when
   the controller's own write paths are called directly.
"""
from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from terminal_mcp import observer_app
from terminal_mcp.config import AppConfig, PermissionsConfig, SessionAccessConfig
from terminal_mcp.controller import ControllerService
from terminal_mcp.core import TerminalService
from terminal_mcp.node_client import LocalNodeClient, NodeClient, RemoteNodeClient
from terminal_mcp.host_metrics import NodeMetrics
from terminal_mcp.node_registry import NodeRegistry
from terminal_mcp.observer_nodes import (
    READ_ONLY_CLIENT_METHODS,
    ReadOnlyNodeClient,
    ReadOnlyTransportError,
    read_only_remote_client,
)

UNASSIGNABLE = "192.0.2.10"   # TEST-NET-1: never this host, never routed


def _public_methods(obj) -> set[str]:
    return {name for name in dir(obj) if not name.startswith("_") and callable(getattr(obj, name))}


# -- layer 1: no write method exists ------------------------------------------

def test_read_only_client_exposes_exactly_the_allowlist():
    client = ReadOnlyNodeClient(f"http://{UNASSIGNABLE}:8790", "inert-test-token")
    assert _public_methods(client) == set(READ_ONLY_CLIENT_METHODS)


@pytest.mark.parametrize("method", sorted(
    (_public_methods(RemoteNodeClient) | {n for n in dir(NodeClient) if not n.startswith("_")})
    - set(READ_ONLY_CLIENT_METHODS)))
def test_every_other_node_operation_is_absent(method):
    """send_text, send_keys, create/kill/delete/rename, put_file, self_heal,
    set_permissions, grants, worktree_cleanup, fleet_exchange, memory ... --
    none of them exist on the object the observer holds."""
    client = ReadOnlyNodeClient(f"http://{UNASSIGNABLE}:8790", "inert-test-token")
    assert not hasattr(client, method)
    # The controller's optional-capability probes see "cannot", not a callable.
    assert getattr(client, method, None) is None


def test_allowlist_names_only_methods_the_full_client_reads_with():
    # A typo in the allowlist would silently drop a read; a name that is not
    # a RemoteNodeClient method at all would be a sign someone invented one.
    assert set(READ_ONLY_CLIENT_METHODS) <= _public_methods(RemoteNodeClient)


def test_repr_never_contains_the_token():
    client = ReadOnlyNodeClient(f"http://{UNASSIGNABLE}:8790", "s3cr3t-token-value")
    assert "s3cr3t" not in repr(client)


# -- layer 2: GET only ----------------------------------------------------------

def test_transport_refuses_non_get_before_any_network(monkeypatch):
    sent = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: sent.append(a) or None)
    client = ReadOnlyNodeClient(f"http://{UNASSIGNABLE}:8790", "inert-test-token")
    inner = client._inner   # reaching past the wrapper on purpose: the belt under the braces
    for attempt in (lambda: inner.send_keys("s", ["Enter"]),
                    lambda: inner.kill_session("s", "s"),
                    lambda: inner.self_heal("graceful_agent_restart"),
                    lambda: inner.put_file("/tmp/x", "", overwrite=True)):
        with pytest.raises(ReadOnlyTransportError):
            attempt()
    assert sent == []


def test_unknown_repo_operation_is_refused_without_network(monkeypatch):
    sent = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: sent.append(a) or None)
    client = ReadOnlyNodeClient(f"http://{UNASSIGNABLE}:8790", "inert-test-token")
    result = client.repo_op("checkout", "/repo", {})
    assert result["error"] == "INVALID_ARGUMENT"
    assert sent == []


# -- layer 3: a real controller against a stub node agent ----------------------

class _NodeAgentStub(BaseHTTPRequestHandler):
    """Answers the read routes the way node_agent.py does and records every
    request line it receives, so a test can assert what reached the node."""

    seen: list[tuple[str, str]] = []

    def log_message(self, *args):
        pass

    def _answer(self, body: dict, status: int = 200) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802 -- http.server API
        type(self).seen.append(("GET", self.path))
        path = self.path.split("?", 1)[0]
        if self.headers.get("Authorization") != "Bearer inert-node-token":
            return self._answer({"error": "UNAUTHORIZED"}, 401)
        if path == "/v1/health":
            return self._answer({"status": "ok", "agent_generation": "g1"})
        if path == "/v1/execution-health":
            return self._answer({"execution_ok": True, "agent_process_alive": True})
        if path == "/v1/sessions":
            return self._answer({"sessions": [{"name": "build-m910", "attached": False,
                                               "read_allowed": True, "input_allowed": True}]})
        if path.endswith("/status"):
            return self._answer({"session": "build-m910", "state": "WORKING", "reason": "stub"})
        if path.endswith("/tail"):
            return self._answer({"session": "build-m910", "output": "compiling...\n"})
        if path.endswith("/capture"):
            return self._answer({"session": "build-m910", "output": "compiling...\n"})
        return self._answer({"error": "NOT_FOUND"}, 404)

    def _refuse(self):
        type(self).seen.append((self.command, self.path))
        self._answer({"error": "WRITE_REACHED_NODE"}, 500)

    do_POST = do_PUT = do_DELETE = do_PATCH = _refuse  # noqa: N815


@pytest.fixture
def stub_node():
    handler = type("NodeAgentStub", (_NodeAgentStub,), {"seen": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield handler, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def observer_config() -> AppConfig:
    return AppConfig(PermissionsConfig(True, False), ("test-*",), 50, 20,
                     session_access=SessionAccessConfig(default_read=True, default_input=True))


def _metrics() -> NodeMetrics:
    return NodeMetrics(cpu_percent=5.0, load1=0.1, load5=0.1, load15=0.1, cpu_count=4,
                       ram_total_bytes=8_000_000_000, ram_used_bytes=1_000_000_000, ram_percent=12.5,
                       swap_total_bytes=0, swap_used_bytes=0, swap_percent=0.0,
                       disk_total_bytes=100_000_000_000, disk_used_bytes=1_000_000_000,
                       disk_free_bytes=99_000_000_000, disk_percent=1.0)


@pytest.fixture
def observer_controller(tmp_path, observer_config, stub_node):
    """The observer's controller shape (read-only remote factory) with one
    remote node pointing at the stub. The heartbeat stands in for what the
    full server records from the node's own pushes into the shared registry."""
    _handler, endpoint = stub_node
    terminal = TerminalService(observer_config, registry_node_id="dell-linux")
    controller = ControllerService(NodeRegistry(tmp_path / f"nodes-{uuid.uuid4().hex}.db"),
                                   local_node_id="dell-linux", local_display_name="Dell Linux",
                                   local_client=LocalNodeClient(terminal),
                                   remote_client_factory=read_only_remote_client)
    controller.register_remote_node("m910", display_name="m910 (Linux)", hostname="m910",
                                    endpoint=endpoint, token="inert-node-token", timeout=3.0)
    controller.registry.heartbeat("m910", metrics=_metrics(), tmux_session_count=1, agent_counts={},
                                  agent_types=("shell",), agent_version=None, labels=())
    return controller


def test_observer_controller_holds_only_read_only_remote_clients(observer_controller):
    client = observer_controller.client_for("m910")
    assert isinstance(client, ReadOnlyNodeClient)
    assert not isinstance(client, RemoteNodeClient)


def test_remote_sessions_are_listed_and_readable(observer_controller, stub_node):
    handler, _endpoint = stub_node
    listing = observer_controller.terminal_list_sessions()
    names = {(row.get("node_id"), row.get("name")) for row in listing["sessions"]}
    assert ("m910", "build-m910") in names
    assert not any(row.get("node_id") == "m910" for row in listing.get("unreachable", []))

    assert observer_controller.terminal_status("m910/build-m910").get("state") == "WORKING"
    assert "compiling" in observer_controller.terminal_tail("m910/build-m910", 20).get("output", "")
    assert "compiling" in observer_controller.terminal_capture("m910/build-m910").get("output", "")
    assert {method for method, _path in handler.seen} == {"GET"}


def test_controller_write_paths_never_reach_the_node(observer_controller, stub_node):
    """Even calling the controller's own write methods directly -- which no
    observer tool does -- sends nothing but GET to the node."""
    handler, _endpoint = stub_node
    observer_controller.terminal_list_sessions()   # warm routing
    attempts = (
        lambda: observer_controller.terminal_send_text("m910/build-m910", "rm -rf /", press_enter=True),
        lambda: observer_controller.terminal_send_keys("m910/build-m910", ["C-c"]),
        lambda: observer_controller.terminal_kill_session("m910/build-m910", "build-m910"),
    )
    for attempt in attempts:
        try:
            result = attempt()
        except Exception:  # noqa: BLE001 -- refusing by raising is fine; reaching the node is not
            continue
        assert not (isinstance(result, dict) and result.get("sent"))
    assert [entry for entry in handler.seen if entry[0] != "GET"] == []


# -- the real observer entry point ---------------------------------------------

class _Remote:
    def __init__(self, node_id: str, token_env: str):
        self.node_id = node_id
        self.display_name = node_id
        self.hostname = node_id
        self.endpoint = f"http://{UNASSIGNABLE}:8790"
        self.token_env = token_env
        self.max_sessions = None
        self.timeout_seconds = 3.0
        self.self_heal_enabled = True          # must be inert on the observer
        self.self_heal_action = "graceful_agent_restart"


def test_build_services_registers_config_nodes_read_only(monkeypatch, tmp_path, observer_config):
    import dataclasses

    from terminal_mcp import connection_store, node_credentials

    config = dataclasses.replace(observer_config, nodes=dataclasses.replace(
        observer_config.nodes, remote_nodes=(_Remote("m910", "TERMINAL_MCP_NODE_TOKEN_M910"),
                                             _Remote("macbook", "TERMINAL_MCP_NODE_TOKEN_MACBOOK"))))
    monkeypatch.setenv("TERMINAL_MCP_NODE_TOKEN_M910", "inert-test-token")
    monkeypatch.delenv("TERMINAL_MCP_NODE_TOKEN_MACBOOK", raising=False)
    monkeypatch.setenv("TERMINAL_MCP_LOCAL_NODE_ID", "dell-linux")
    monkeypatch.setattr(observer_app, "load_config", lambda: config)
    monkeypatch.setattr(observer_app, "NodeRegistry",
                        lambda **kwargs: NodeRegistry(tmp_path / "nodes.db", **kwargs))
    # The real ledger lookup, kept off the real ~/.local/state.
    real_connections, real_credentials = connection_store.ConnectionStore, node_credentials.NodeCredentialStore
    monkeypatch.setattr(connection_store, "ConnectionStore",
                        lambda: real_connections(tmp_path / "connections.db"))
    monkeypatch.setattr(node_credentials, "NodeCredentialStore",
                        lambda: real_credentials(tmp_path / "node-credentials.db"))

    _terminal, controller, _repo = observer_app._build_services()

    assert isinstance(controller._clients.get("dell-linux"), LocalNodeClient)
    assert isinstance(controller._clients.get("m910"), ReadOnlyNodeClient)
    # No token given to this process -> not registered, exactly like the full server.
    assert "macbook" not in controller._clients
    assert not any(isinstance(c, RemoteNodeClient) for c in controller._clients.values())


def test_a_broken_ledger_falls_back_to_env_tokens(monkeypatch, tmp_path, observer_config):
    import dataclasses

    from terminal_mcp import node_credentials

    config = dataclasses.replace(observer_config, nodes=dataclasses.replace(
        observer_config.nodes, remote_nodes=(_Remote("m910", "TERMINAL_MCP_NODE_TOKEN_M910"),)))
    monkeypatch.setenv("TERMINAL_MCP_NODE_TOKEN_M910", "inert-test-token")
    monkeypatch.setattr(node_credentials, "NodeCredentialStore",
                        lambda: (_ for _ in ()).throw(OSError("read-only file system")))
    terminal = TerminalService(observer_config, registry_node_id="dell-linux")
    controller = ControllerService(NodeRegistry(tmp_path / "nodes.db"), local_node_id="dell-linux",
                                   local_client=LocalNodeClient(terminal),
                                   remote_client_factory=read_only_remote_client)
    assert observer_app._register_remote_nodes_read_only(controller, config) == ["m910"]
    assert isinstance(controller.client_for("m910"), ReadOnlyNodeClient)


def test_observer_process_still_does_not_load_the_full_server():
    """The process-surface promise in observer_app's docstring: moving the
    remote-node boot code must not have dragged server_http/dashboard in."""
    import subprocess
    import sys
    code = ("import sys, terminal_mcp.observer_app; "
            "bad = [m for m in ('terminal_mcp.server_http', 'terminal_mcp.dashboard', "
            "'terminal_mcp.queue_service', 'terminal_mcp.supervisor', 'terminal_mcp.mcp_app') "
            "if m in sys.modules]; print(','.join(bad))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""
