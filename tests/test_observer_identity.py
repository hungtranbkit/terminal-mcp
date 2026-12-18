"""The read-only observer must resolve this host's node identity exactly the
way the full server does.

Found live on dell (2026-12-16): the full server ran as `dell-linux`
(TERMINAL_MCP_LOCAL_NODE_ID), the observer built its ControllerService
without any identity and registered as the placeholder `local`. Both share
one persistent NodeRegistry, so the server retired the `local` row as a
legacy ghost and the observer was left with a client for `local` and none
for `dell-linux`: terminal_list_sessions answered `sessions: []` with
`dell-linux` reported `no_client`, while `tmux ls` showed 18 sessions.
"""
from __future__ import annotations

import logging
import uuid

import pytest

from terminal_mcp import observer_app
from terminal_mcp.config import AppConfig, PermissionsConfig, SessionAccessConfig
from terminal_mcp.controller import ControllerService
from terminal_mcp.core import TerminalService
from terminal_mcp.node_client import LocalNodeClient
from terminal_mcp.node_registry import NodeRegistry


@pytest.fixture
def observer_config() -> AppConfig:
    return AppConfig(PermissionsConfig(True, False), ("test-*",), 50, 20,
                     session_access=SessionAccessConfig(default_read=True, default_input=True))


@pytest.fixture
def shared_registry_path(tmp_path):
    return tmp_path / "nodes.db"


@pytest.fixture
def build_observer(monkeypatch, observer_config, shared_registry_path):
    """The REAL observer_app._build_services, with only its two outside
    inputs redirected: the config file and the registry's default path."""
    monkeypatch.setattr(observer_app, "load_config", lambda: observer_config)
    monkeypatch.setattr(observer_app, "NodeRegistry",
                        lambda **kwargs: NodeRegistry(shared_registry_path, **kwargs))
    return observer_app._build_services


def _full_server_controller(config: AppConfig, registry_path, node_id: str) -> ControllerService:
    """What server_http.main builds on the same host, against the same
    registry file."""
    terminal = TerminalService(config, registry_node_id=node_id)
    return ControllerService(NodeRegistry(registry_path), local_node_id=node_id,
                             local_display_name="Dell Linux", local_client=LocalNodeClient(terminal))


def test_observer_uses_the_named_local_identity(monkeypatch, build_observer):
    monkeypatch.setenv("TERMINAL_MCP_LOCAL_NODE_ID", "dell-linux")
    monkeypatch.setenv("TERMINAL_MCP_LOCAL_NODE_NAME", "Dell Linux")

    terminal, controller, _repo = build_observer()

    assert controller.local_node_id == "dell-linux"
    assert terminal.REGISTRY_LOCAL_NODE_ID == "dell-linux"
    assert isinstance(controller._clients.get("dell-linux"), LocalNodeClient)
    assert "local" not in controller._clients
    node = controller.registry.get("dell-linux")
    assert node is not None and node.display_name == "Dell Linux"


def test_observer_keeps_local_when_unnamed(monkeypatch, build_observer):
    monkeypatch.delenv("TERMINAL_MCP_LOCAL_NODE_ID", raising=False)
    monkeypatch.delenv("TERMINAL_MCP_LOCAL_NODE_NAME", raising=False)

    terminal, controller, _repo = build_observer()

    assert controller.local_node_id == "local"
    assert terminal.REGISTRY_LOCAL_NODE_ID == "local"
    assert isinstance(controller._clients.get("local"), LocalNodeClient)


@pytest.mark.parametrize("server_first", [True, False])
def test_observer_lists_sessions_beside_a_named_full_server(
        monkeypatch, build_observer, observer_config, shared_registry_path,
        tmux_session_factory, server_first):
    """The live failure, end to end, in either start order: the full server
    (named) and the observer share one registry, and the observer must
    still have a client for every local node it lists and see real tmux."""
    monkeypatch.setenv("TERMINAL_MCP_LOCAL_NODE_ID", "dell-linux")
    name = tmux_session_factory(f"test-observer-identity-{uuid.uuid4().hex[:8]}")

    if server_first:
        _full_server_controller(observer_config, shared_registry_path, "dell-linux")
        _terminal, controller, _repo = build_observer()
    else:
        _terminal, controller, _repo = build_observer()
        # A full-server restart after the observer is up is what retired the
        # observer's `local` row on the Dell.
        _full_server_controller(observer_config, shared_registry_path, "dell-linux")

    controller.refresh_local_heartbeat(tmux_session_count=1, agent_counts={},
                                       agent_types=(), agent_version=None)
    listing = controller.terminal_list_sessions()

    assert not [entry for entry in listing["unreachable_nodes"] if entry.get("status") == "no_client"]
    listed = {row.get("name") for row in listing["sessions"] if row.get("node_id") == "dell-linux"}
    assert name in listed


def test_observer_warns_when_unnamed_beside_a_named_server(
        monkeypatch, build_observer, observer_config, shared_registry_path, caplog):
    """The code fix needs the observer's own service to carry the same
    environment variable. When it does not, say so at startup."""
    monkeypatch.delenv("TERMINAL_MCP_LOCAL_NODE_ID", raising=False)
    _full_server_controller(observer_config, shared_registry_path, "dell-linux")

    with caplog.at_level(logging.WARNING, logger=observer_app.__name__):
        build_observer()

    assert any("dell-linux" in record.getMessage() and "TERMINAL_MCP_LOCAL_NODE_ID" in record.getMessage()
               for record in caplog.records)
