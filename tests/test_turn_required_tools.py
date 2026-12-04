"""terminal_turn exposes `required_tools` end to end (ProjectFlow #97 B06).

Before this change the compact turn engine, the create handler, the controller
and the scheduler already understood required_tools, but the ONE published MCP
tool (terminal_turn) neither declared nor forwarded it, so a connected client
could not express a capability requirement and every create defaulted to "no
requirement". These tests pin the public schema, the forwarding, strict
argument validation, and the existing fail-closed placement semantics (auto
placement only on a verified capable node; an explicit node never silently
ignores a missing tool; unknown/offline/low-disk deny)."""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from terminal_mcp import mcp_app
import terminal_mcp.compact_tools as _ct
from terminal_mcp.compact_tools import CompactTerminalTools

MAX_REQUIRED_TOOLS = getattr(_ct, "MAX_REQUIRED_TOOLS", 16)
from terminal_mcp.run_journal import RunJournalStore
from terminal_mcp.scheduler import choose_node

from tests.test_compact_turn_actions import FakeController, FakeTerminal, Recorder


def _tools(handlers):
    controller = FakeController()
    journal = RunJournalStore(Path(tempfile.mkdtemp()) / "run-journal.db")
    return CompactTerminalTools(FakeTerminal(controller), controller, run_journal=journal, handlers=handlers)


def _structured(value):
    if isinstance(value, tuple):
        for item in value:
            if isinstance(item, dict):
                return item
        value = value[0]
    if isinstance(value, dict):
        return value
    for item in value:
        if hasattr(item, "text"):
            return json.loads(item.text)
    raise AssertionError(repr(value)[:300])


# --- public schema ------------------------------------------------------------------
def test_published_terminal_turn_schema_declares_required_tools_as_string_array():
    tools = {t.name: t for t in asyncio.run(mcp_app.build_mcp().list_tools())}
    prop = tools["terminal_turn"].input_schema["properties"]["required_tools"]
    variants = prop.get("anyOf", [prop])
    arrays = [v for v in variants if v.get("type") == "array"]
    assert arrays and arrays[0]["items"]["type"] == "string"
    assert "create_session" in prop.get("description", "")


def test_sidecar_catalog_carries_required_tools():
    from terminal_mcp.chatgpt_sidecar import build_sidecar
    from tests.test_chatgpt_sidecar import FakeBackend, _list_tools
    upstream = asyncio.run(mcp_app.build_mcp().list_tools())
    served = _list_tools(build_sidecar(FakeBackend(upstream)))
    assert "required_tools" in served[0].input_schema["properties"]


# --- the published tool forwards it -------------------------------------------------
def test_real_server_forwards_required_tools_to_the_turn_engine(monkeypatch):
    calls = []
    monkeypatch.setattr(mcp_app.CompactTerminalTools, "turn", lambda self, **kw: calls.append(kw) or {"status": "OK"})
    asyncio.run(mcp_app.build_mcp().call_tool("terminal_turn", {
        "action": "create_session", "target": "b06-x", "node": "auto", "required_tools": ["docker", "python3"]}))
    assert calls and tuple(calls[0]["required_tools"]) == ("docker", "python3")


def test_real_server_old_callers_send_no_requirement(monkeypatch):
    calls = []
    monkeypatch.setattr(mcp_app.CompactTerminalTools, "turn", lambda self, **kw: calls.append(kw) or {"status": "OK"})
    asyncio.run(mcp_app.build_mcp().call_tool("terminal_turn", {"action": "create_session", "target": "b06-x"}))
    assert tuple(calls[0].get("required_tools") or ()) == ()


# --- compact engine: serialization + strict validation --------------------------------
def test_create_forwards_normalized_required_tools():
    create = Recorder({"session": "b06-x"})
    out = _tools({"create_session": create}).turn(action="create", target="b06-x", node="auto",
                                                   required_tools=["docker", "python3", "docker"])
    assert out["status"] == "OK"
    assert create.calls[0][1]["required_tools"] == ("docker", "python3")


def test_create_without_required_tools_keeps_the_old_call_shape():
    create = Recorder({"session": "b06-x"})
    _tools({"create_session": create}).turn(action="create", target="b06-x")
    assert "required_tools" not in create.calls[0][1]


@pytest.mark.parametrize("bad", [
    "docker",                       # a bare string is not a list
    [""], ["  "], [" docker"], ["Docker"], ["dock er"], ["a/b"], ["tool:docker"], ["x" * 65],
    [1], [None], [True],
    ["t%d" % i for i in range(MAX_REQUIRED_TOOLS + 1)],
])
def test_malformed_required_tools_refused_before_any_handler(bad):
    create = Recorder({"session": "b06-x"})
    out = _tools({"create_session": create}).turn(action="create", target="b06-x", required_tools=bad)
    assert out["status"] == "FAILED" and out["error"] == "INVALID_REQUIRED_TOOLS"
    assert not create.calls


@pytest.mark.parametrize("action,extra", [
    ("send", {"text": "hi"}), ("send_wait", {"text": "hi"}), ("inspect", {}),
    ("supervise", {"text": "hi"}), ("list_nodes", {}),
])
def test_required_tools_on_an_action_that_cannot_honour_it_is_refused(action, extra):
    handler = Recorder({"ok": True})
    out = _tools({"list_nodes": handler}).turn(action=action, target="b06-x", required_tools=["docker"], **extra)
    assert out["status"] == "FAILED" and out["error"] == "REQUIRED_TOOLS_NOT_APPLICABLE"
    assert not handler.calls


def test_headless_start_refuses_required_tools_instead_of_ignoring_it():
    out = _tools({}).turn(action="headless_start", target="b06-x", text="hi", agent_type="codex",
                          required_tools=["docker"])
    assert out["status"] == "FAILED" and out["error"] == "REQUIRED_TOOLS_NOT_APPLICABLE"


def test_compact_list_nodes_exposes_capabilities():
    handler = Recorder([{"id": "dell-linux", "status": "online", "capabilities": ["docker"], "labels": []}])
    out = _tools({"list_nodes": handler}).turn(action="list_nodes")
    assert out["result"][0]["capabilities"] == ["docker"]


# --- placement semantics behind the forwarded value (unchanged, pinned here) ----------
def _node(**o):
    import dataclasses
    from tests.test_capability_routing import _node as base
    node = base(o.pop("id", "n1"), capabilities=o.pop("capabilities", ("docker",)),
                status=o.pop("status", "online"))
    return dataclasses.replace(node, **o)


def test_placement_picks_only_the_verified_capable_node():
    r = choose_node([_node(id="a", capabilities=()), _node(id="b", capabilities=("docker",))],
                    required_capabilities=("docker",))
    assert r.node_id == "b"


@pytest.mark.parametrize("nodes", [
    [_node(capabilities=("python3",))],                                    # no such tool
    [_node(capabilities=("docker",), disk_free_bytes=100 << 20)],          # low disk
    [_node(capabilities=("docker",), disk_free_bytes=None)],               # unknown disk
    [_node(capabilities=("docker",), status="offline")],                   # offline
])
def test_placement_denies_unavailable_capability(nodes):
    assert choose_node(nodes, required_capabilities=("docker",)).node_id is None


def test_placement_denies_an_unknown_capability_name():
    assert choose_node([_node()], required_capabilities=("quantum-annealer",)).node_id is None


# --- controller: refusals happen before any session is created ------------------------
def _ctl(tmp_path):
    from tests.test_controller import _controller, _heartbeat_local
    controller, service = _controller(tmp_path)
    _heartbeat_local(controller)
    created = []
    service.terminal_create_session = lambda *a, **k: created.append(a) or {"session": a[0]}
    return controller, created


def test_explicit_node_lacking_a_required_tool_refuses_not_ignores(tmp_path):
    controller, created = _ctl(tmp_path)
    r = controller.terminal_create_session("b06-explicit", "shell", str(tmp_path), node="local",
                                           required_tools=("quantum-annealer",))
    assert r["error"] == "REQUIRED_TOOL_UNAVAILABLE" and r["missing"] == ["quantum-annealer"]
    assert not created


def test_auto_with_an_unknown_tool_is_no_eligible_node(tmp_path):
    controller, created = _ctl(tmp_path)
    r = controller.terminal_create_session("b06-auto", "shell", str(tmp_path), node="auto",
                                           required_tools=("quantum-annealer",))
    assert r["error"] == "NO_ELIGIBLE_NODE"
    assert not created


def _capable_remote(controller, node_id, capabilities):
    from tests.test_controller import FakeNodeClient
    from terminal_mcp.host_metrics import NodeMetrics
    controller.registry.register(node_id, display_name=node_id, hostname=node_id + "-host", endpoint="http://" + node_id)
    controller._clients[node_id] = FakeNodeClient()
    controller.registry.heartbeat(
        node_id, metrics=NodeMetrics(cpu_percent=5.0, load1=0.1, load5=0.1, load15=0.1, cpu_count=4,
                                     ram_total_bytes=8_000_000_000, ram_used_bytes=1_000_000_000, ram_percent=12.5,
                                     swap_total_bytes=0, swap_used_bytes=0, swap_percent=0.0,
                                     disk_total_bytes=100_000_000_000, disk_used_bytes=1_000_000_000,
                                     disk_free_bytes=99_000_000_000, disk_percent=1.0),
        tmux_session_count=0, agent_counts={}, agent_types=("shell",), agent_version=None, labels=(),
        capabilities=tuple(capabilities))


def test_capable_remote_is_visible_with_its_verified_capabilities(tmp_path):
    controller, _ = _ctl(tmp_path)
    _capable_remote(controller, "capable", ("quantum-annealer",))
    assert "quantum-annealer" in controller.registry.get("capable").capabilities


def test_auto_does_not_pick_an_offline_node_that_has_the_tool(tmp_path):
    from tests.test_controller import _age_last_heartbeat
    controller, created = _ctl(tmp_path)
    _capable_remote(controller, "capable", ("quantum-annealer",))
    _age_last_heartbeat(controller.registry, "capable", 3600)
    r = controller.terminal_create_session("b06-offline", "shell", str(tmp_path), node="auto",
                                           required_tools=("quantum-annealer",))
    assert r["error"] == "NO_ELIGIBLE_NODE"
    assert not created


def test_auto_placement_on_the_live_snapshot_selects_the_online_capable_node(tmp_path):
    controller, _ = _ctl(tmp_path)
    _capable_remote(controller, "capable", ("quantum-annealer",))
    controller.list_nodes()  # first health evaluation, as the controller does before placing
    placement = choose_node(controller.list_nodes(), required_capabilities=("quantum-annealer",))
    assert placement.node_id == "capable"


# --- review FIX_REQUIRED on 19327616: queue actions must refuse, never drop the requirement --
@pytest.mark.parametrize("action,long_task", [
    ("enqueue_task", False), ("enqueue", False), ("ENQUEUE-TASK", False), ("send", True)])
def test_queue_enabled_actions_refuse_required_tools_with_zero_enqueue_calls(monkeypatch, action, long_task):
    monkeypatch.setattr(_ct, "queue_submission_enabled", lambda: True)
    enqueue = Recorder({"status": "QUEUED", "task_id": "q-b06"})
    tools = _tools({"enqueue_task": enqueue})
    monkeypatch.setattr(tools, "_drive_start", lambda *a, **k: (0, "BLOCKED", "b06-fixture"))
    out = tools.turn(action=action, target="existing-session", text="fixture only",
                     long_task=long_task, required_tools=["docker"])
    assert out["status"] == "FAILED" and out["error"] == "REQUIRED_TOOLS_NOT_APPLICABLE"
    assert out["applies_to"] == ["create_session"]
    assert not enqueue.calls


@pytest.mark.parametrize("action,long_task", [("enqueue_task", False), ("send", True)])
def test_queue_enabled_actions_without_required_tools_still_enqueue(monkeypatch, action, long_task):
    monkeypatch.setattr(_ct, "queue_submission_enabled", lambda: True)
    enqueue = Recorder({"status": "QUEUED", "task_id": "q-b06"})
    tools = _tools({"enqueue_task": enqueue})
    tools.turn(action=action, target="existing-session", text="fixture only", long_task=long_task)
    assert len(enqueue.calls) == 1


def test_only_create_session_honours_required_tools():
    assert _ct.REQUIRED_TOOLS_ACTIONS == frozenset({"create_session"})


@pytest.mark.parametrize("alias", ["create", "CREATE", "create-session", " create_session "])
def test_create_aliases_still_forward_required_tools(alias):
    create = Recorder({"session": "b06-x"})
    out = _tools({"create_session": create}).turn(action=alias, target="b06-x", node="auto", required_tools=["docker"])
    assert out["status"] == "OK" and create.calls[0][1]["required_tools"] == ("docker",)
