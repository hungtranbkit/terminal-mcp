"""ChatGPT -> Muse bridge queue (docs/MUSE_BRIDGE.md).

Covers the store lifecycle, atomic claim, idempotency, heartbeat expiry,
the CLI Muse polls over SSH, and the one queue-retirement exemption:
terminal_turn enqueue_task target="muse" must reach its handler while
every other target keeps QUEUE_DISABLED_USE_DIRECT_SESSION.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import pytest

from terminal_mcp.muse_queue import (
    HEARTBEAT_TTL_SECONDS, MAX_ATTEMPTS, MuseQueueError, MuseTaskStore,
)
from terminal_mcp.muse_queue_cli import main as cli_main


@pytest.fixture()
def store(tmp_path):
    return MuseTaskStore(tmp_path / "muse_tasks.db")


def test_submit_get_and_count(store):
    assert store.count_queued() == 0
    task = store.submit("review PR 1", title="t", context="repo x",
                        acceptance="verdict", limits="no merge",
                        idempotency_key="k1")
    assert task["id"].startswith("muse_")
    assert task["status"] == "queued"
    assert task["deduplicated"] is False
    assert store.count_queued() == 1
    fetched = store.get(task["id"])
    assert fetched["prompt"] == "review PR 1"
    assert fetched["limits"] == "no merge"
    assert [t["id"] for t in store.list_queued()] == [task["id"]]


def test_idempotent_resubmit_returns_same_task(store):
    first = store.submit("do it", idempotency_key="same")
    second = store.submit("do it", idempotency_key="same")
    assert second["id"] == first["id"]
    assert second["deduplicated"] is True
    assert store.count_queued() == 1
    with pytest.raises(MuseQueueError) as exc:
        store.submit("a different task", idempotency_key="same")
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"


def test_validation_limits(store):
    with pytest.raises(MuseQueueError):
        store.submit("")
    with pytest.raises(MuseQueueError):
        store.submit("x" * 20_001)
    with pytest.raises(MuseQueueError):
        store.submit("ok", title="t" * 301)
    with pytest.raises(MuseQueueError):
        store.submit("ok", idempotency_key="  ")


def test_claim_is_atomic_under_concurrency(store):
    ids = {store.submit(f"task {i}")["id"] for i in range(8)}
    claimed: list[str] = []
    lock = threading.Lock()

    def claimant():
        while True:
            task = MuseTaskStore(store.path).claim_next()
            if task is None:
                return
            with lock:
                claimed.append(task["id"])

    threads = [threading.Thread(target=claimant) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(ids)  # each exactly once
    assert store.count_queued() == 0


def test_lifecycle_and_approval_pause(store):
    task = store.submit("merge it")
    claimed = store.claim_next()
    assert claimed["id"] == task["id"] and claimed["status"] == "claimed"
    assert store.set_status(task["id"], "running")["status"] == "running"
    paused = store.set_status(task["id"], "waiting_approval",
                              approval_note="needs owner go-ahead to merge")
    assert paused["approval_note"].startswith("needs owner")
    assert store.set_status(task["id"], "running")["status"] == "running"
    done = store.set_status(task["id"], "done", result_md="## Done\nverified")
    assert done["result_md"].startswith("## Done")
    with pytest.raises(MuseQueueError):  # terminal is terminal
        store.set_status(task["id"], "running")
    with pytest.raises(MuseQueueError):  # done cannot be cancelled
        store.cancel(task["id"])


def test_illegal_transitions_refused(store):
    task = store.submit("x")
    with pytest.raises(MuseQueueError):
        store.set_status(task["id"], "done")       # queued -> done skips claim
    with pytest.raises(MuseQueueError):
        store.set_status(task["id"], "claimed")    # claim_next owns claiming
    with pytest.raises(MuseQueueError):
        store.set_status("muse_missing", "done")
    assert store.cancel(task["id"])["status"] == "cancelled"


def _age_heartbeat(store, task_id, seconds):
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE muse_tasks SET heartbeat_at = ? WHERE id = ?",
                     (time.time() - seconds, task_id))


def test_stale_heartbeat_requeues_then_fails(store):
    task = store.submit("flaky")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        claimed = store.claim_next()
        assert claimed["id"] == task["id"]
        assert claimed["attempts"] == attempt
        _age_heartbeat(store, task["id"], HEARTBEAT_TTL_SECONDS + 60)
    # Next claim reaps it: attempts exhausted -> failed, nothing to claim.
    assert store.claim_next() is None
    final = store.get(task["id"])
    assert final["status"] == "failed"
    assert "heartbeat expired" in final["error"]


def test_waiting_approval_never_expires(store):
    task = store.submit("needs owner")
    store.claim_next()
    store.set_status(task["id"], "waiting_approval")
    _age_heartbeat(store, task["id"], HEARTBEAT_TTL_SECONDS * 100)
    assert store.claim_next() is None
    assert store.get(task["id"])["status"] == "waiting_approval"


def test_heartbeat_only_for_claimed(store):
    task = store.submit("x")
    with pytest.raises(MuseQueueError):
        store.heartbeat(task["id"])
    store.claim_next()
    assert store.heartbeat(task["id"])["heartbeat_at"] is not None


def test_cli_round_trip(tmp_path, capsys):
    db = str(tmp_path / "cli.db")

    def run(*argv):
        code = cli_main(["--db", db, *argv])
        return code, json.loads(capsys.readouterr().out)

    code, out = run("count-queued")
    assert (code, out) == (0, {"queued": 0})
    code, out = run("claim-next")
    assert (code, out) == (0, {"task": None})
    code, out = run("submit", "--prompt", "check health",
                    "--idempotency-key", "cli-1")
    task_id = out["task"]["id"]
    code, out = run("count-queued")
    assert out == {"queued": 1}
    code, out = run("claim-next")
    assert out["task"]["id"] == task_id
    code, out = run("set-status", task_id, "running")
    assert out["task"]["status"] == "running"
    code, out = run("set-status", task_id, "done", "--result", "all green")
    assert out["task"]["result_md"] == "all green"
    code, out = run("show", task_id)
    assert out["task"]["status"] == "done"
    code, out = run("cancel", task_id)
    assert code == 1 and out["error"] == "INVALID_TRANSITION"


# -- terminal_turn gate ---------------------------------------------------

class _Recorder:
    def __init__(self, result):
        self.calls = []
        self.result = result

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


class _FakeController:
    def terminal_status(self, session):
        return {"session": session, "state": "IDLE"}

    def terminal_tail(self, session, lines):
        return {"session": session, "output": ""}


class _FakeTerminal:
    def terminal_get_binding(self, binding):
        return {"error": "BINDING_NOT_FOUND", "binding": binding}


def _tools(handlers):
    from terminal_mcp.compact_tools import CompactTerminalTools
    from terminal_mcp.run_journal import RunJournalStore
    journal = RunJournalStore(Path(tempfile.mkdtemp()) / "run-journal.db")
    return CompactTerminalTools(_FakeTerminal(), _FakeController(),
                                run_journal=journal, handlers=handlers)


def test_turn_enqueue_muse_bypasses_queue_retirement(monkeypatch):
    monkeypatch.delenv("TERMINAL_MCP_ENABLE_QUEUE", raising=False)
    recorder = _Recorder({"status": "TASK_ACCEPTED", "task_id": "muse_x"})
    tools = _tools({"enqueue_task": recorder})
    result = tools.turn(action="enqueue_task", target="muse",
                        text="review PR 1", title="review",
                        metadata={"limits": "no merge"}, request_key="k9")
    assert result["status"] == "OK"
    assert recorder.calls == [(("muse", "review PR 1"),
                               {"title": "review", "priority": 0,
                                "metadata": {"limits": "no merge"},
                                "request_key": "k9"})]
    # Every other target keeps the retired-queue refusal, handler untouched.
    refused = tools.turn(action="enqueue_task", target="worker", text="x")
    assert refused["error"] == "QUEUE_DISABLED_USE_DIRECT_SESSION"
    assert len(recorder.calls) == 1


@pytest.mark.anyio
async def test_muse_bridge_through_real_mcp_path(tmp_path, monkeypatch):
    """The exact calls ChatGPT makes: terminal_turn enqueue_task
    target=muse, then task_status; plus muse_task on the controller."""
    monkeypatch.delenv("TERMINAL_MCP_ENABLE_QUEUE", raising=False)
    from terminal_mcp.mcp_app import build_mcp

    store = MuseTaskStore(tmp_path / "mcp.db")
    server = build_mcp(muse_queue=store)
    names = {tool.name for tool in await server.list_tools()}
    assert "muse_task" in names and "terminal_turn" in names

    async def call(name, **kwargs):
        result = await server.call_tool(name, kwargs)
        if result.structured_content is not None:
            return result.structured_content
        return json.loads(result.content[0].text)

    accepted = await call("terminal_turn", action="enqueue_task",
                          target="muse", text="check HP health",
                          title="health", request_key="mcp-1",
                          metadata={"limits": "read-only"})
    assert accepted["status"] == "OK"
    task_id = accepted["result"]["task_id"]
    assert task_id.startswith("muse_")

    again = await call("terminal_turn", action="enqueue_task",
                       target="muse", text="check HP health",
                       request_key="mcp-1")
    assert again["result"]["task_id"] == task_id
    assert again["result"]["deduplicated"] is True
    assert store.count_queued() == 1

    status = await call("terminal_turn", action="task_status",
                        task_id=task_id)
    assert status["result"]["status"] == "queued"
    assert status["result"]["task"]["limits"] == "read-only"

    # Muse drains it; ChatGPT then reads result_md via task_status.
    claimed = store.claim_next()
    store.set_status(claimed["id"], "done", result_md="HP healthy")
    status = await call("terminal_turn", action="task_status",
                        task_id=task_id)
    assert status["result"]["status"] == "done"
    assert status["result"]["result_md"] == "HP healthy"

    via_tool = await call("muse_task", action="status", task_id=task_id)
    assert via_tool["status"] == "done"


def test_count_queued_wakes_hook_for_stale_claim(store):
    """P1: poller died mid-task -> heartbeat stale -> count must be >0
    or the hook never wakes and the task is claimed forever."""
    task = store.submit("orphaned")
    store.claim_next()
    assert store.count_queued() == 0
    _age_heartbeat(store, task["id"], HEARTBEAT_TTL_SECONDS + 60)
    assert store.count_queued() == 1
    reclaimed = store.claim_next()
    assert reclaimed["id"] == task["id"] and reclaimed["attempts"] == 2


def test_turn_target_muse_reserved_for_enqueue(monkeypatch):
    monkeypatch.delenv("TERMINAL_MCP_ENABLE_QUEUE", raising=False)
    recorder = _Recorder({"status": "TASK_ACCEPTED", "task_id": "muse_x"})
    tools = _tools({"enqueue_task": recorder})
    for action, kw in [("send", {"text": "x", "long_task": True}),
                       ("start", {"text": "x"}),
                       ("send_wait", {"text": "x"}),
                       ("supervise", {"text": "x"}),
                       ("create_session", {}),
                       ("delete_session", {}),
                       ("inspect", {})]:
        result = tools.turn(action=action, target="muse", **kw)
        assert result["error"] == "USE_ENQUEUE_TASK_TARGET_MUSE", action
    assert recorder.calls == []
    # idempotency_key spelling also works for enqueue (fallback).
    ok = tools.turn(action="enqueue_task", target="muse", text="t",
                    idempotency_key="IK1")
    assert ok["status"] == "OK"
    assert recorder.calls[0][1]["request_key"] == "IK1"
    conflict = tools.turn(action="enqueue_task", target="muse", text="t",
                          request_key="A", idempotency_key="B")
    assert conflict["error"] == "IDEMPOTENCY_CONFLICT"
