"""delete_session: scoped, expiring, single-use owner confirmation.

dt_ac359a071f6e4b99 (2026-12-03). `confirm=true` was a bare boolean, not bound
to what the caller had looked at. Now the owning node issues a one-time
`confirm_token` on the request step -- only after every lifecycle check
passes -- bound to node, session, tmux instance (session_id@created_epoch)
and actor, valid 300s, and re-checks everything beside the kill when it is
redeemed.

Real tmux on the per-run isolated socket (see conftest); every session is a
disposable `lifecycle-*` fixture this test created.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from terminal_mcp import delete_confirmation as dc
from terminal_mcp.core import TerminalService
from terminal_mcp.mcp_app import build_mcp
from terminal_mcp.session_registry import STATUS_KILLED, SessionRegistryStore, instance_identity

from tests.test_session_lifecycle import _lifecycle_config


def _service(tmp_path, **kw) -> TerminalService:
    return TerminalService(_lifecycle_config(tmp_path, **kw),
                           session_registry=SessionRegistryStore(tmp_path / "registry.db"))


def _quiet(service, name, timeout=10.0):
    """A freshly started bash runs .bashrc helpers for a moment; the check
    rightly refuses then. Wait until the pane really is idle."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        panes = service.tmux.list_pane_processes(name)
        if panes and not any(dc.active_child_processes(pid, cmd) for pid, cmd in panes):
            return name
        time.sleep(0.1)
    raise AssertionError("pane never went quiet")


def _session(service, factory, label):
    return _quiet(service, factory(label))


def _request(service, name, actor="owner@test"):
    result = service.terminal_delete_session(name, requested_by=actor)
    assert result["error"] == "CONFIRMATION_REQUIRED" and result["deleted"] is False, result
    return result


def _wait_for_child(service, name, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        panes = service.tmux.list_pane_processes(name)
        if any(dc.active_child_processes(pid, cmd) for pid, cmd in panes):
            return
        time.sleep(0.1)
    raise AssertionError("child process never appeared")


def _audit(service, name):
    return service.audit.list(limit=20, session=name)


# -- request step ----------------------------------------------------------------

def test_omitted_confirmation_refuses_and_issues_a_scoped_token(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-request")
    info = service.tmux.get_session(name)
    result = _request(service, name)
    challenge = result["confirmation"]
    assert challenge["confirm_token"].startswith("dcf_")
    assert challenge["node_id"] == service.REGISTRY_LOCAL_NODE_ID and challenge["session"] == name
    assert challenge["identity"] == f"{instance_identity(info.session_id, info.created_epoch)}#pid{info.pane_pid}"
    assert challenge["ttl_seconds"] == 300 and challenge["single_use"] is True
    assert result["receipt"]["tmux_kill"] == "not_attempted"
    assert challenge["confirm_token"] in result["next_action"]
    assert service.tmux.get_session(name) is not None
    event = _audit(service, name)[0]
    assert (event["result"], event["reason"]) == ("BLOCKED", "CONFIRMATION_REQUIRED")
    assert event["correlation_id"] == challenge["fingerprint"]
    # The secret itself never reaches the audit log.
    assert challenge["confirm_token"] not in json.dumps(_audit(service, name))


# -- confirm step ----------------------------------------------------------------

def test_explicit_scoped_confirmation_deletes_with_tombstone_and_receipt(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-ok")
    challenge = _request(service, name)["confirmation"]
    result = service.terminal_delete_session(name, confirm=True, requested_by="owner@test",
                                             confirm_token=challenge["confirm_token"])
    assert result["deleted"] is True, result
    receipt = result["receipt"]
    assert receipt["tmux_kill"] == "killed" and receipt["tmux_absent_verified"] is True
    assert challenge["identity"].startswith(receipt["instance"] + "#pid")
    assert receipt["registry_tombstone"]["status"] == STATUS_KILLED
    assert receipt["registry_tombstone"]["tombstone_identity"] == receipt["instance"]
    assert receipt["confirmation"]["scoped"] is True
    assert receipt["confirmation"]["fingerprint"] == challenge["fingerprint"]
    assert receipt["confirmation"]["identity"] == challenge["identity"]
    assert receipt["checks"]["active_children"] == []
    assert service.tmux.get_session(name) is None
    event = _audit(service, name)[0]
    assert (event["result"], event["correlation_id"]) == ("DELETED", challenge["fingerprint"])


def test_token_is_single_use(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-once")
    token = _request(service, name)["confirmation"]["confirm_token"]
    assert service.terminal_delete_session(name, confirm=True, requested_by="owner@test",
                                           confirm_token=token)["deleted"] is True
    again = service.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert again["error"] == "CONFIRMATION_INVALID" and again["deleted"] is False


def test_expired_token_refuses(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    now = [1000.0]
    service._delete_confirmation_store = dc.DeleteConfirmationStore(clock=lambda: now[0])
    name = _session(service, tmux_session_factory, "lifecycle-dc-expired")
    token = _request(service, name)["confirmation"]["confirm_token"]
    now[0] += dc.TTL_SECONDS + 1
    result = service.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "CONFIRMATION_EXPIRED" and result["deleted"] is False
    assert service.tmux.get_session(name) is not None


def test_stale_generation_refuses(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-regen")
    token = _request(service, name)["confirmation"]["confirm_token"]
    service.tmux.kill_session(name)
    service.tmux.new_session(name, str(tmp_path))  # same name, new tmux instance
    _quiet(service, name)
    result = service.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "SESSION_GENERATION_CHANGED" and result["deleted"] is False
    assert service.tmux.get_session(name) is not None


def test_token_requested_while_absent_cannot_delete_a_later_session(tmp_path, tmux_session_factory):
    """Codex R4 of #167: a request step for a name with no session must not
    yield a token that deletes a session created under that name later."""
    service = _service(tmp_path)
    name = "lifecycle-dc-absent"
    assert service.tmux.get_session(name) is None
    first = service.terminal_delete_session(name, requested_by="owner@test")
    token = (first.get("confirmation") or {}).get("confirm_token")
    assert token is not None and first["confirmation"]["identity"] is None and first["deleted"] is False
    _session(service, tmux_session_factory, name)  # created AFTER the request step
    result = service.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "SESSION_GENERATION_CHANGED" and result["deleted"] is False, result
    assert service.tmux.get_session(name) is not None


def test_token_from_another_node_is_unknown_here(tmp_path, tmux_session_factory):
    node_a, node_b = _service(tmp_path / "a"), _service(tmp_path / "b")
    name = _session(node_a, tmux_session_factory, "lifecycle-dc-crossnode")
    token = _request(node_a, name)["confirmation"]["confirm_token"]
    result = node_b.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "CONFIRMATION_INVALID" and result["deleted"] is False
    assert node_b.tmux.get_session(name) is not None


def test_store_binds_node_session_and_actor():
    store = dc.DeleteConfirmationStore()
    def issue():
        return store.issue(node_id="hp", session="s", identity="$1@1", actor="mcp")["confirm_token"]
    assert store.redeem(issue(), node_id="m910", session="s", actor="mcp")[0] == "CONFIRMATION_NODE_MISMATCH"
    assert store.redeem(issue(), node_id="hp", session="t", actor="mcp")[0] == "CONFIRMATION_SESSION_MISMATCH"
    assert store.redeem(issue(), node_id="hp", session="s", actor="x")[0] == "CONFIRMATION_ACTOR_MISMATCH"
    assert store.redeem("not-a-token", node_id="hp", session="s", actor="mcp")[0] == "CONFIRMATION_INVALID"
    first = issue()
    second = issue()  # a newer request for the same scope replaces the older token
    assert store.redeem(first, node_id="hp", session="s", actor="mcp")[0] == "CONFIRMATION_INVALID"
    assert store.redeem(second, node_id="hp", session="s", actor="mcp")[0] is None


def test_other_session_cannot_use_the_token(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    a = _session(service, tmux_session_factory, "lifecycle-dc-a")
    b = _session(service, tmux_session_factory, "lifecycle-dc-b")
    token = _request(service, a)["confirmation"]["confirm_token"]
    result = service.terminal_delete_session(b, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "CONFIRMATION_SESSION_MISMATCH"
    assert service.tmux.get_session(a) is not None and service.tmux.get_session(b) is not None


# -- lifecycle blockers on both steps ----------------------------------------------

@pytest.mark.parametrize("command", ["sleep 300", "sleep 301 &"])
def test_active_child_refuses_request_step(tmp_path, tmux_session_factory, command):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-child")
    service.tmux.send_text(name, command, True)
    _wait_for_child(service, name)
    result = service.terminal_delete_session(name, requested_by="owner@test")
    assert result["error"] == "SESSION_HAS_ACTIVE_CHILD" and "confirmation" not in result
    assert any(row["command"] == "sleep" for row in result["checks"]["active_children"])
    assert service.tmux.get_session(name) is not None


def test_child_started_after_request_refuses_confirm_step(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-late-child")
    token = _request(service, name)["confirmation"]["confirm_token"]
    service.tmux.send_text(name, "sleep 300", True)
    _wait_for_child(service, name)
    result = service.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "SESSION_HAS_ACTIVE_CHILD" and result["deleted"] is False
    assert service.tmux.get_session(name) is not None


def test_queued_task_refuses_both_steps(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-queued")
    token = _request(service, name)["confirmation"]["confirm_token"]
    service.durable_deletion_guard = lambda session: {"error": "SESSION_HAS_ACTIVE_TASK", "session": session}
    assert service.terminal_delete_session(name, requested_by="owner@test")["error"] == "SESSION_HAS_ACTIVE_TASK"
    result = service.terminal_delete_session(name, confirm=True, requested_by="owner@test", confirm_token=token)
    assert result["error"] == "SESSION_HAS_ACTIVE_TASK" and result["deleted"] is False
    assert service.tmux.get_session(name) is not None


def test_protected_session_never_gets_a_token(tmp_path, tmux_session_factory):
    name = tmux_session_factory("lifecycle-dc-protected")
    service = _service(tmp_path, protected=("terminal-mcp", name))
    result = service.terminal_delete_session(name, requested_by="owner@test")
    assert result["error"] == "SESSION_PROTECTED" and "confirmation" not in result
    assert service.tmux.get_session(name) is not None


def test_unreadable_process_table_refuses(tmp_path, tmux_session_factory, monkeypatch):
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-nops")
    monkeypatch.setattr(dc, "_process_table", lambda: None)
    assert service.terminal_delete_session(name, requested_by="owner@test")["error"] == "PROCESS_TABLE_UNAVAILABLE"


# -- what counts as an active child ------------------------------------------------

def test_agent_helpers_are_not_active_children_but_tool_shells_are():
    codex_idle = [(10, 1, "Ssl", "codex"), (11, 10, "S", "python3"), (12, 10, "Sl", "codex-code-mode-host")]
    assert dc.active_child_processes(10, "codex", table=codex_idle) == []
    tool = codex_idle + [(13, 10, "S", "bash"), (14, 13, "R", "pytest")]
    assert {row["command"] for row in dc.active_child_processes(10, "codex", table=tool)} == {"bash", "pytest"}
    # tmux reports the FOREGROUND command; the pane's own process decides.
    busy_shell = [(30, 1, "Ss", "bash"), (31, 30, "S+", "sleep")]
    assert dc.active_child_processes(30, "sleep", table=busy_shell) == [{"pid": 31, "command": "sleep"}]
    zombie_only = [(20, 1, "S", "bash"), (21, 20, "Z", "sleep")]
    assert dc.active_child_processes(20, "bash", table=zombie_only) == []
    assert dc.active_child_processes(20, "-bash", table=zombie_only + [(22, 20, "S", "vim")]) == [
        {"pid": 22, "command": "vim"}]


# -- published MCP surface ---------------------------------------------------------

async def _call(server, **kwargs):
    result = await server.call_tool("terminal_turn", kwargs)
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def test_mcp_two_step_flow_and_bare_confirm_is_not_enough(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    server = build_mcp(service)
    name = _session(service, tmux_session_factory, "lifecycle-dc-mcp")

    bare = asyncio.run(_call(server, action="delete_session", target=name, confirm=True))
    refused = bare["result"]
    assert refused["error"] == "CONFIRMATION_REQUIRED" and refused["deleted"] is False
    assert "confirm_token" in refused["detail"]
    assert service.tmux.get_session(name) is not None
    token = refused["confirmation"]["confirm_token"]
    assert f"target='{service.REGISTRY_LOCAL_NODE_ID}/{name}'" in refused["next_action"]

    token_without_confirm = asyncio.run(_call(server, action="delete_session", target=name, confirm_token=token))
    assert token_without_confirm["result"]["error"] == "CONFIRMATION_REQUIRED"
    assert service.tmux.get_session(name) is not None

    done = asyncio.run(_call(server, action="delete_session", target=name, confirm=True, confirm_token=token))
    assert done["status"] == "OK" and done["result"]["deleted"] is True, done
    assert done["result"]["receipt"]["confirmation"]["scoped"] is True
    assert service.tmux.get_session(name) is None


def test_mcp_args_spelling_works_too(tmp_path, tmux_session_factory):
    service = _service(tmp_path)
    server = build_mcp(service)
    name = _session(service, tmux_session_factory, "lifecycle-dc-mcp-args")
    token = asyncio.run(_call(server, action="delete", target=name))["result"]["confirmation"]["confirm_token"]
    done = asyncio.run(_call(server, action="delete", target=name,
                             args={"confirm": True, "confirm_token": token}))
    assert done["result"]["deleted"] is True, done
    bad = asyncio.run(_call(server, action="delete", target=name, confirm_token="dcf_x",
                            args={"confirm": True, "confirm_token": "dcf_y"}))
    assert bad["error"] == "INVALID_ARGUMENT"


@pytest.mark.anyio
async def test_published_schema_exposes_the_confirmation_contract():
    """Schema discovery regression: a client that renders only top-level
    fields must still see how to confirm a delete."""
    server = build_mcp()
    tools = {tool.name: tool for tool in await server.list_tools()}
    props = tools["terminal_turn"].input_schema["properties"]
    assert "confirm_token" in props and "confirm" in props and "args" in props
    assert "delete_session" in props["confirm"]["description"]
    assert "delete_session" in props["confirm_token"]["description"]
    assert "confirm_token" in tools["terminal_turn"].description
    legacy = tools["terminal_delete_session"].input_schema["properties"]
    assert {"name", "confirm", "confirm_token"} <= set(legacy)


def test_chatgpt_sidecar_translation_carries_the_token():
    from terminal_mcp.chatgpt_sidecar import translate_legacy_call
    call = translate_legacy_call("terminal_delete_session",
                                 {"name": "s", "confirm": True, "confirm_token": "dcf_t"})
    assert call["action"] == "delete_session" and call["target"] == "s"
    assert call["args"] == {"confirm": True, "confirm_token": "dcf_t"}


# -- remote node agents ------------------------------------------------------------

def test_node_agent_http_two_step(tmp_path, tmux_session_factory):
    from starlette.testclient import TestClient
    from terminal_mcp.node_agent import build_node_agent
    service = _service(tmp_path)
    name = _session(service, tmux_session_factory, "lifecycle-dc-agent")
    client = TestClient(build_node_agent(node_id="n1", terminal=service, token="tok",
                                         workspace_root=str(tmp_path)))
    auth = {"Authorization": "Bearer tok"}
    first = client.request("DELETE", f"/v1/sessions/{name}", headers=auth,
                           json={"confirm": True, "requested_by": "controller"}).json()
    # A bare confirm from the controller is the LEGACY path (dashboard); the
    # scoped path below is what MCP uses.
    assert first["deleted"] is True, first
    name2 = _session(service, tmux_session_factory, "lifecycle-dc-agent2")
    ask = client.request("DELETE", f"/v1/sessions/{name2}", headers=auth,
                         json={"confirm": False, "requested_by": "mcp"}).json()
    token = ask["confirmation"]["confirm_token"]
    done = client.request("DELETE", f"/v1/sessions/{name2}", headers=auth,
                          json={"confirm": False, "confirm_token": token, "requested_by": "mcp"}).json()
    assert done["deleted"] is True and done["receipt"]["confirmation"]["scoped"] is True, done


def test_remote_client_sends_token_with_confirm_false_so_old_agents_refuse():
    from terminal_mcp.node_client import RemoteNodeClient
    client = object.__new__(RemoteNodeClient)
    sent = []
    client._request = lambda method, path, body=None, **kw: sent.append(body) or {}
    client.delete_session("s", confirm=True, requested_by="mcp", confirm_token="dcf_t")
    client.delete_session("s", confirm=True, requested_by="dash")
    assert sent[0] == {"confirm": False, "confirm_token": "dcf_t", "requested_by": "mcp"}
    assert sent[1] == {"confirm": True, "requested_by": "dash"}
