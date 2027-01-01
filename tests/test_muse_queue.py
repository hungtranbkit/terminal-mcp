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


# -- progress milestones -------------------------------------------------

def test_progress_milestones_lifecycle(store):
    task = store.submit("review PR 9")
    assert [e["note"] for e in task["progress"]] == [
        "queued: task received, waiting for Muse"]
    assert task["progress_latest"]["note"].startswith("queued:")
    claimed = store.claim_next()
    assert claimed["progress_latest"]["note"].startswith("claimed:")
    store.set_status(task["id"], "running")
    store.add_progress(task["id"], "da doc xong diff, dang chay test")
    updated = store.add_progress(task["id"], "test xanh, dang viet ket luan")
    notes = [e["note"] for e in updated["progress"]]
    assert notes[-3:] == ["running: Muse is working on it",
                          "da doc xong diff, dang chay test",
                          "test xanh, dang viet ket luan"]
    assert all(e["ts"] for e in updated["progress"])
    done = store.set_status(task["id"], "done", result_md="ok")
    assert done["progress_latest"]["note"] == "done: result recorded"
    fetched = store.get(task["id"])
    assert fetched["progress"] == done["progress"]
    assert "progress_json" not in fetched


def test_progress_refused_when_not_in_flight(store):
    task = store.submit("x")
    with pytest.raises(MuseQueueError) as exc:      # still queued
        store.add_progress(task["id"], "too soon")
    assert exc.value.code == "INVALID_TRANSITION"
    store.claim_next()
    store.set_status(task["id"], "done", result_md="ok")
    with pytest.raises(MuseQueueError) as exc:      # terminal: log closed
        store.add_progress(task["id"], "too late")
    assert exc.value.code == "INVALID_TRANSITION"
    with pytest.raises(MuseQueueError) as exc:
        store.add_progress("muse_missing", "hi")
    assert exc.value.code == "TASK_NOT_FOUND"


def test_progress_limits_and_dedupe(store):
    task = store.submit("x")
    store.claim_next()
    with pytest.raises(MuseQueueError):
        store.add_progress(task["id"], "n" * 501)
    with pytest.raises(MuseQueueError):
        store.add_progress(task["id"], "   ")
    store.add_progress(task["id"], "same note")
    again = store.add_progress(task["id"], "same note")
    assert [e["note"] for e in again["progress"]].count("same note") == 1
    for i in range(60):
        store.add_progress(task["id"], f"step {i}")
    capped = store.get(task["id"])
    assert len(capped["progress"]) == 50
    assert capped["progress_latest"]["note"] == "step 59"


def test_progress_migrates_pre_progress_db(tmp_path):
    """A DB created by the PR #204 schema (no progress_json) opens in
    place: tasks survive, progress starts empty, and an old-release
    writer updating named columns still works on the migrated DB."""
    db = tmp_path / "muse_tasks.db"
    conn = sqlite3.connect(db)
    conn.execute("""
        CREATE TABLE muse_tasks (
            id TEXT PRIMARY KEY, created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'chatgpt', title TEXT,
            prompt TEXT NOT NULL, context TEXT, acceptance TEXT,
            limits TEXT, status TEXT NOT NULL DEFAULT 'queued',
            claimed_at REAL, heartbeat_at REAL,
            attempts INTEGER NOT NULL DEFAULT 0, result_md TEXT,
            error TEXT, approval_note TEXT, idempotency_key TEXT)""")
    conn.execute(
        "INSERT INTO muse_tasks (id, created_at, updated_at, prompt, status)"
        " VALUES ('muse_old1', 1, 1, 'old task', 'running')")
    conn.commit(); conn.close()

    store = MuseTaskStore(db)
    task = store.get("muse_old1")
    assert task["status"] == "running" and task["progress"] == []
    assert task["progress_latest"] is None
    store.add_progress("muse_old1", "worker ghi moc tren DB cu")
    # Old-release CLI shape: UPDATE of named columns only.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE muse_tasks SET status='done', result_md='x'"
                 " WHERE id='muse_old1'")
    conn.commit(); conn.close()
    final = store.get("muse_old1")
    assert final["status"] == "done" and final["result_md"] == "x"
    assert final["progress_latest"]["note"] == "worker ghi moc tren DB cu"


def test_cli_progress_and_show(store, capsys):
    task = store.submit("x")
    store.claim_next()
    assert cli_main(["--db", str(store.path), "progress", task["id"],
                     "--note", "dang doc diff"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task"]["progress_latest"]["note"] == "dang doc diff"
    assert cli_main(["--db", str(store.path), "show", task["id"]]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task"]["progress"][-1]["note"] == "dang doc diff"
    # Refusals stay JSON, never a traceback.
    assert cli_main(["--db", str(store.path), "progress", task["id"]]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "INVALID_ARGUMENT"


def test_progress_concurrent_first_open_migrates_once(tmp_path):
    """P1 regression: controller + hook poller + worker CLI constructing
    the store at once on a pre-progress DB must not race the ALTER."""
    db = tmp_path / "muse_tasks.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE muse_tasks (
            id TEXT PRIMARY KEY, created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'chatgpt', title TEXT,
            prompt TEXT NOT NULL, context TEXT, acceptance TEXT,
            limits TEXT, status TEXT NOT NULL DEFAULT 'queued',
            claimed_at REAL, heartbeat_at REAL,
            attempts INTEGER NOT NULL DEFAULT 0, result_md TEXT,
            error TEXT, approval_note TEXT, idempotency_key TEXT)""")
    conn.execute(
        "INSERT INTO muse_tasks (id, created_at, updated_at, prompt, status)"
        " VALUES ('muse_race1', 1, 1, 'x', 'running')")
    conn.commit(); conn.close()

    errors: list[BaseException] = []
    def opener():
        try:
            MuseTaskStore(db).get("muse_race1")
        except BaseException as exc:  # noqa: BLE001 - collected, asserted
            errors.append(exc)
    threads = [threading.Thread(target=opener) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert MuseTaskStore(db).get("muse_race1")["status"] == "running"


def test_progress_corrupt_json_is_tolerated(store):
    task = store.submit("x")
    store.claim_next()
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE muse_tasks SET progress_json=? WHERE id=?",
                 ('[{"note": "ok", "extra": 1}, 42, {"note": 7}]'
                  .replace("ok", "y" * 900), task["id"]))
    conn.commit(); conn.close()
    fetched = store.get(task["id"])
    assert len(fetched["progress"]) == 1
    assert len(fetched["progress"][0]["note"]) == 500
    assert set(fetched["progress"][0]) == {"ts", "note"}
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE muse_tasks SET progress_json='not json'"
                 " WHERE id=?", (task["id"],))
    conn.commit(); conn.close()
    assert store.get(task["id"])["progress"] == []
    healed = store.add_progress(task["id"], "ghi lai sau khi hong")
    assert healed["progress_latest"]["note"] == "ghi lai sau khi hong"


def test_progress_heartbeat_and_waiting_approval(store):
    task = store.submit("x")
    store.claim_next()
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE muse_tasks SET heartbeat_at=1 WHERE id=?",
                 (task["id"],))
    conn.commit(); conn.close()
    store.set_status(task["id"], "waiting_approval",
                     approval_note="can chot merge")
    updated = store.add_progress(task["id"], "dang cho chu chot")
    assert updated["heartbeat_at"] > "1970"
    notes = [e["note"] for e in updated["progress"]]
    assert any(n.startswith("waiting_approval:") for n in notes)
    assert notes[-1] == "dang cho chu chot"


def test_progress_terminal_and_requeue_milestones(store):
    a = store.submit("a")
    store.cancel(a["id"])
    assert store.get(a["id"])["progress_latest"]["note"] == "cancelled"
    b = store.submit("b")
    store.claim_next()
    store.set_status(b["id"], "failed", error="boom")
    assert store.get(b["id"])["progress_latest"]["note"] == \
        "failed: see error"
    c = store.submit("c")
    store.claim_next()
    _age_heartbeat(store, c["id"], HEARTBEAT_TTL_SECONDS + 60)
    store.claim_next()  # reaps + reclaims
    notes = [e["note"] for e in store.get(c["id"])["progress"]]
    assert any(n.startswith("requeued:") for n in notes)


def test_cli_progress_stdin_and_flag_conflict(store, capsys, monkeypatch):
    import io
    task = store.submit("x")
    store.claim_next()
    monkeypatch.setattr("sys.stdin", io.StringIO("moc tu stdin\n"))
    assert cli_main(["--db", str(store.path), "progress", task["id"],
                     "--note-stdin"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task"]["progress_latest"]["note"] == "moc tu stdin"
    assert cli_main(["--db", str(store.path), "progress", task["id"],
                     "--note", "a", "--note-stdin"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "INVALID_ARGUMENT"


# -- lane chat_id ("↗ Mở chat Muse") -----------------------------------------

LANE_UUID = "3f2a9c1e-5b7d-4e8f-9a01-23456789abcd"


def test_lane_chat_id_migrates_old_lanes_table(tmp_path):
    """A production DB whose muse_lanes predates chat_id opens in place:
    the old row survives with chat_id NULL, and a chat_id upsert works.
    Re-opening is idempotent."""
    db = tmp_path / "muse_tasks.db"
    MuseTaskStore(db)  # full current schema for the other tables
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE muse_lanes")
    conn.execute("""
        CREATE TABLE muse_lanes (
            id TEXT PRIMARY KEY, title TEXT, chat TEXT, stage TEXT,
            status TEXT NOT NULL, blocker TEXT, next_step TEXT, detail TEXT,
            heartbeat_at REAL NOT NULL, created_at REAL NOT NULL,
            updated_at REAL NOT NULL)""")
    conn.execute(
        "INSERT INTO muse_lanes (id, title, chat, stage, status, blocker,"
        " next_step, detail, heartbeat_at, created_at, updated_at)"
        " VALUES ('old-lane', 'Old', 'c0', 'review', 'running', 'b', 'n',"
        " 'd', 5, 5, 5)")
    conn.commit(); conn.close()

    store = MuseTaskStore(db)
    MuseTaskStore(db)  # second open: migration must be a no-op
    conn = sqlite3.connect(db)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(muse_lanes)")]
    conn.close()
    assert cols.count("chat_id") == 1
    new = store.upsert_lane("new-lane", title="New", chat_id=LANE_UUID)
    assert new["chat_id"] == LANE_UUID
    old = next(l for l in store.list_lanes() if l["id"] == "old-lane")
    assert (old["title"], old["chat"], old["stage"], old["status"],
            old["blocker"], old["next_step"], old["detail"]) == (
        "Old", "c0", "review", "running", "b", "n", "d")
    assert old["created_at"] == "1970-01-01T00:00:05Z"
    assert old["chat_id"] is None


def test_lane_chat_id_keep_clear_and_canonical(store):
    lane = store.upsert_lane("l1", chat_id=LANE_UUID.upper())
    assert lane["chat_id"] == LANE_UUID                 # canonical lowercase
    lane = store.upsert_lane("l1", stage="deploy")       # None keeps
    assert lane["chat_id"] == LANE_UUID
    lane = store.upsert_lane("l1", chat_id="main")
    assert lane["chat_id"] == "main"
    lane = store.upsert_lane("l1", chat_id="")           # "" clears
    assert lane["chat_id"] is None
    assert store.upsert_lane("l2", chat_id="")["chat_id"] is None
    assert [l["chat_id"] for l in store.list_lanes()] == [None, None]


def test_lane_chat_id_rejects_urls_and_junk(store):
    store.upsert_lane("l1", title="keep", chat_id=LANE_UUID)
    for bad in ("https://evil.example/x", "hatch://thread/" + LANE_UUID,
                "javascript:alert(1)", "not-a-uuid", "MAIN", "main chat",
                LANE_UUID + "x", 123):
        with pytest.raises(MuseQueueError) as exc:
            store.upsert_lane("l1", title="changed", chat_id=bad)
        assert exc.value.code == "INVALID_ARGUMENT"
        with pytest.raises(MuseQueueError):
            store.upsert_lane("fresh", chat_id=bad)
    lanes = store.list_lanes()
    assert [(l["id"], l["title"], l["chat_id"]) for l in lanes] == [
        ("l1", "keep", LANE_UUID)]                       # nothing written


def test_cli_lane_upsert_chat_id(store, capsys):
    assert cli_main(["--db", str(store.path), "lane-upsert", "--id", "l1",
                     "--chat-id", LANE_UUID.upper()]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["lane"]["chat_id"] == LANE_UUID
    assert cli_main(["--db", str(store.path), "lane-upsert", "--id", "l1",
                     "--chat-id", "https://x"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "INVALID_ARGUMENT"
    assert cli_main(["--db", str(store.path), "lane-list"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["lanes"][0]["chat_id"] == LANE_UUID
