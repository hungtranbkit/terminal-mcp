"""Independent regression tests for receiver instance fencing (#154).

Written by a reviewer who did not author #154. Every test runs against a
real tmux server on the suite's private socket (tests/conftest.py), never
against the host's own tmux server.

Covered here and not by the PR's own tests:
- the tmux SERVER restarts and recreates the same session name;
- an instance token from session A is presented on session B's route;
- two concurrent requests with the same idempotency key: one fenced write;
- a lost ACK followed by a supervisor restart never resends;
- malformed bodies on the pinned route type nothing.
"""
from __future__ import annotations

import subprocess
import threading
import time

from starlette.testclient import TestClient

from terminal_mcp.core import TerminalService
from terminal_mcp.direct_task import DirectTaskStore, DirectTaskSupervisor
from terminal_mcp.grants import SessionGrantStore
from terminal_mcp.node_agent import build_node_agent
from tests.conftest import tmux_cmd
from tests.test_node_agent import TOKEN, _auth, _config

import pytest


@pytest.fixture
def agent(tmp_path):
    terminal = TerminalService(_config(tmp_path), grants=SessionGrantStore(tmp_path / "grants.db"))
    app = build_node_agent(node_id="test-node", terminal=terminal, token=TOKEN, workspace_root=str(tmp_path))
    client = TestClient(app)
    client.terminal = terminal
    client.created = []
    yield client
    for name in client.created:
        subprocess.run([*tmux_cmd(), "kill-session", "-t", name], check=False, capture_output=True)


def _create(client, name):
    reply = client.post("/v1/sessions", headers=_auth(), json={"name": name, "agent_type": "shell"})
    assert reply.status_code == 200, reply.text
    client.created.append(name)
    return client.get(f"/v1/sessions/{name}/status", headers=_auth()).json()


def _screen(client, name):
    return "\n".join(client.terminal.tmux.capture_lines(name, 40))


def test_status_instance_is_a_64_hex_token_bound_to_the_server_process(agent):
    status = _create(agent, "agent-ind-token")
    token = status["session_instance"]
    assert len(token) == 64 and all(c in "0123456789abcdef" for c in token)
    info = agent.terminal.tmux.get_session("agent-ind-token")
    assert info.tmux_server_pid > 0 and info.tmux_server_start > 0


def test_tmux_server_restart_with_same_session_name_is_fenced(agent):
    name = "agent-ind-server-restart"
    old = _create(agent, name)
    tmux = agent.terminal.tmux
    before = tmux.get_session(name)
    # Restart the whole (private-socket) tmux server, then recreate the name.
    subprocess.run([*tmux_cmd(), "kill-server"], check=False, capture_output=True)
    time.sleep(0.2)
    new = _create(agent, name)
    after = tmux.get_session(name)
    assert after.tmux_server_pid != before.tmux_server_pid
    assert new["session_instance"] != old["session_instance"]
    reply = agent.post(f"/v1/sessions/{name}/send-pinned", headers=_auth(), json={
        "expected_instance": old["session_instance"], "text": "printf SERVER_RESTART_VIOLATION",
        "press_enter": True, "idempotency_key": "ind-server-restart"}).json()
    assert reply["error"] == "SESSION_INSTANCE_CHANGED"
    assert reply.get("sent") is False and reply.get("enter_sent") is False
    assert "SERVER_RESTART_VIOLATION" not in _screen(agent, name)


def test_instance_of_one_session_cannot_drive_another_session(agent):
    a = _create(agent, "agent-ind-a")
    _create(agent, "agent-ind-b")
    reply = agent.post("/v1/sessions/agent-ind-b/send-pinned", headers=_auth(), json={
        "expected_instance": a["session_instance"], "text": "printf CROSS_SESSION_VIOLATION",
        "press_enter": True}).json()
    assert reply["error"] == "SESSION_INSTANCE_CHANGED"
    assert "CROSS_SESSION_VIOLATION" not in _screen(agent, "agent-ind-a")
    assert "CROSS_SESSION_VIOLATION" not in _screen(agent, "agent-ind-b")


def test_concurrent_same_key_requests_make_exactly_one_fenced_write(agent, monkeypatch):
    name = "agent-ind-concurrent"
    status = _create(agent, name)
    tmux = agent.terminal.tmux
    run = tmux._run
    writes = []
    gate = threading.Event()

    def slow_run(args, **kwargs):
        if args and args[0] == "if-shell":
            writes.append(args[-2])
            gate.wait(2)
        return run(args, **kwargs)

    monkeypatch.setattr(tmux, "_run", slow_run)
    payload = {"expected_instance": status["session_instance"], "text": "echo ONE_WRITE",
               "press_enter": False, "idempotency_key": "ind-concurrent-key"}
    replies = []

    def post():
        replies.append(agent.post(f"/v1/sessions/{name}/send-pinned", headers=_auth(), json=payload).json())

    threads = [threading.Thread(target=post) for _ in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.5)
    gate.set()
    for thread in threads:
        thread.join(15)
    paste_writes = [w for w in writes if w.startswith("paste-buffer")]
    assert len(paste_writes) == 1, writes
    assert len(replies) == 4
    assert _screen(agent, name).count("ONE_WRITE") == 1


@pytest.mark.parametrize("body", [
    {"expected_instance": "A" * 64, "text": "x"},
    {"expected_instance": "a" * 63, "text": "x"},
    {"expected_instance": None, "text": "x"},
    {"text": "x"},
    [],
    "not-an-object",
])
def test_malformed_pinned_bodies_are_refused_before_input(agent, body):
    name = "agent-ind-malformed"
    _create(agent, name)
    reply = agent.post(f"/v1/sessions/{name}/send-pinned", headers=_auth(), json=body)
    assert reply.status_code == 400
    assert reply.json()["error"] == "INVALID_SESSION_INSTANCE"


def test_pinned_route_rejects_wrong_and_missing_tokens(agent):
    status = _create(agent, "agent-ind-auth")
    body = {"expected_instance": status["session_instance"], "text": "printf AUTH_VIOLATION",
            "press_enter": True}
    assert agent.post("/v1/sessions/agent-ind-auth/send-pinned", json=body).status_code == 401
    assert agent.post("/v1/sessions/agent-ind-auth/send-pinned", headers=_auth("wrong"),
                      json=body).status_code in (401, 403)
    assert "AUTH_VIOLATION" not in _screen(agent, "agent-ind-auth")


class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def test_lost_ack_then_supervisor_restart_never_resends(tmp_path):
    instance = "c" * 64
    sends = []

    def pinned_send(target, text, key, expected):
        sends.append((target, text, key, expected))
        # The receiver performed the write but its reply was lost.
        return {"status": "FAILED", "reason": "PINNED_INPUT_OUTCOME_UNKNOWN",
                "evidence": {"delivery_state": "DELIVERY_UNKNOWN"}}

    def status(target):
        return {"exists": True, "state": "IDLE", "session_instance": instance,
                "target_type": "session", "node_id": "n1", "session": "agent-x"}

    def make(clock):
        return DirectTaskSupervisor(
            DirectTaskStore(tmp_path / "direct.db"),
            send=lambda *a: pytest.fail("unpinned send must never be used"),
            pinned_send=pinned_send, require_instance=True,
            status=status, tail=lambda target, lines: {"output": ""}, clock=clock)

    clock = _Clock()
    first = make(clock)
    started = first.start("session:n1/agent-x", text="do the thing", mode="shell",
                          idempotency_key="pf:t1:w1:1")
    assert len(sends) == 1
    task_id = started["task"]["task_id"]
    assert first.store.get(task_id)["receipt"] != "NOT_SENT"
    # Same key from a retrying client: deduplicated, nothing sent.
    again = first.start("session:n1/agent-x", text="do the thing", mode="shell",
                        idempotency_key="pf:t1:w1:1")
    assert again.get("deduplicated") is True
    # Process restart: a new supervisor over the same DB keeps ticking.
    second = make(clock)
    for _ in range(6):
        clock.now += 120
        second.tick()
        second.get(task_id)
    assert len(sends) == 1, sends
    assert sends[0][3] == instance
    assert second.store.get(task_id)["receipt"] == "DISPATCH_UNCERTAIN"
