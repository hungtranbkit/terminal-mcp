"""Re-follow windows are task-scoped and observation-only; changed diagnoses are not deduplicated.

Codex review of #169 at 461847d (terminal-mcp#169 issuecomment-7432932653):

- P1 (queue_task_follower.py:191). A re-follow window ticked the WHOLE lane.
  If the followed task settled between the follower's status check and that
  tick, the real `QueueEngine.tick` claimed the lane's next task. A window
  documented as observation-only could therefore start unrelated work.
- P2 (queue_store.py:4328). A second expiry was deduplicated whenever the
  newest event was already `FOLLOWER_TTL_EXPIRED`, even when the cause had
  changed. A stale STATUS_PROBE_TIMEOUT blocker stayed as the latest evidence
  after the session was found to need a login.

A real `QueueStore` on a disposable database, the real `QueueEngine`, a fake
terminal and a fake clock.
"""
from __future__ import annotations

import sqlite3
import threading

from terminal_mcp.queue_engine import QueueEngine
from terminal_mcp.queue_store import COMPLETED, QUEUED, RUNNING
from terminal_mcp.queue_task_follower import FOLLOW_STOP_STATUSES, FOLLOWER_TTL_EXPIRED, StartedTaskFollower, \
    follower_expiry_recorder
from tests.test_follower_recovery import CLAUDE_LOGIN_IDLE, REFOLLOW, Clock, _diag, _events, _meta, _status, \
    _store, _task
from tests.test_queue_engine import FakeOps, _always_ready_gate

LANE = "lane-a"
IDLE = {"state": "IDLE", "node_id": "local", "cwd": "/repo/a", "current_command": "claude"}
BUSY = {"state": "RUNNING", "node_id": "local", "cwd": "/repo/a", "current_command": "claude"}


def _db(store):
    return sqlite3.connect(store.path if hasattr(store, "path") else store.db_path)


def _engine_with_t1_running(tmp_path):
    """The real engine claims, reviews and dispatches T1; T2 waits behind it."""
    store, ops = _store(tmp_path), FakeOps()
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    t1, t2 = store.append_tasks(LANE, [{"prompt": "please do the first piece of real work carefully"},
                                      {"prompt": "please do the second piece of real work carefully"}])
    ops.set_status(LANE, dict(IDLE))
    for _ in range(12):
        engine.tick(LANE)
        if store.get_task(t1).status == RUNNING:
            break
    assert store.get_task(t1).status == RUNNING and len(ops.sent) == 1
    ops.set_status(LANE, dict(BUSY))
    return store, ops, engine, t1, t2


def _settle(store, ops, task_id):
    with _db(store) as db:
        db.execute("UPDATE queue_tasks SET status = 'COMPLETED' WHERE id = ?", (task_id,))
    ops.set_status(LANE, dict(IDLE))


# -- P1: the engine's task-scoped observation step ---------------------------

def test_observe_task_never_claims_when_the_followed_task_is_no_longer_current(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    _settle(store, ops, t1)
    result = engine.observe_task(LANE, t1)
    assert result.action == "NOT_OBSERVABLE", result
    assert store.get_task(t2).status == QUEUED
    assert len(ops.sent) == 1


def test_observe_task_never_touches_a_different_current_task(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    _settle(store, ops, t1)
    engine.tick(LANE)  # an ordinary tick (not the follower) claims T2
    t2_before = store.get_task(t2).status
    assert t2_before != QUEUED
    result = engine.observe_task(LANE, t1)
    assert result.action == "NOT_OBSERVABLE" and result.task_id == t1
    assert store.get_task(t2).status == t2_before


def test_observe_task_observes_and_completes_only_its_own_running_task(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    assert engine.observe_task(LANE, t1).action == "RUNNING"
    ops.set_status(LANE, dict(IDLE))
    assert engine.observe_task(LANE, t1).action in {"VERIFYING", "VERIFY_REQUESTED"}
    assert store.get_task(t2).status == QUEUED
    assert len(ops.sent) == 1


def test_observe_task_withholds_the_long_task_auto_resume_send(tmp_path):
    store, ops, engine, t1, _t2 = _engine_with_t1_running(tmp_path)
    original = store.long_task_watch
    store.long_task_watch = lambda task_id: ({"state": "WATCHING", "first_checkpoint_at": None,
                                              "resume_count": 0, "request_key": "rk"}
                                             if task_id == t1 else original(task_id))
    store.update_long_task_watch = lambda *a, **k: None
    ops.set_status(LANE, dict(IDLE))
    result = engine.observe_task(LANE, t1)
    assert result.action != "LONG_TASK_RESUMED"
    assert len(ops.sent) == 1, "an observation must never send"


# -- P1: the follower drives re-follow windows through the observation step --

def _follower(engine, store, clock, *, tick, observe, max_refollows=1, diagnose=None):
    recorder = follower_expiry_recorder(store, diagnose=diagnose or _diag(dict(BUSY)), max_refollows=max_refollows)
    return StartedTaskFollower(tick, _status(store), poll_interval_seconds=1.0, ttl_seconds=5.0,
                               monotonic=clock.monotonic, sleep=clock.sleep, on_expired=recorder,
                               observe=observe)


def test_task_settling_between_check_and_refollow_step_never_claims_or_dispatches_the_next(tmp_path):
    """The exact Codex P1 race, made deterministic: T1 settles after the
    follower's status check and before its re-follow step."""
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    clock, raced = Clock(), []

    def observe(session, task_id):
        if not raced:
            raced.append(True)
            _settle(store, ops, t1)
        return engine.observe_task(session, task_id)

    _follower(engine, store, clock, tick=engine.tick, observe=observe)._body(LANE, t1)
    assert raced, "the re-follow window ran"
    assert len(_events(store, REFOLLOW, LANE)) == 1
    assert store.get_task(t1).status == COMPLETED
    assert store.get_task(t2).status == QUEUED, "the lane's next task must not be claimed"
    assert len(ops.sent) == 1, "nothing may be sent from a re-follow window"
    assert _events(store, FOLLOWER_TTL_EXPIRED, LANE) == []


def test_refollow_windows_never_call_the_lane_wide_tick(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    clock, lane_ticks, observed = Clock(), [], []

    def tick(session):
        lane_ticks.append(clock.now)
        engine.tick(session)

    def observe(session, task_id):
        observed.append(task_id)
        return engine.observe_task(session, task_id)

    _follower(engine, store, clock, tick=tick, observe=observe, max_refollows=2)._body(LANE, t1)
    assert len(_events(store, REFOLLOW, LANE)) == 2
    first_window_end = 5.0
    assert lane_ticks and all(t < first_window_end for t in lane_ticks), lane_ticks
    assert observed and set(observed) == {t1}
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


def test_without_an_observation_step_refollow_windows_only_wait(tmp_path):
    """Fail closed: a follower wired without `observe` never ticks the lane
    in a re-follow window; it only polls the task row."""
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    clock, lane_ticks = Clock(), []

    def tick(session):
        lane_ticks.append(clock.now)
        engine.tick(session)

    _follower(engine, store, clock, tick=tick, observe=None, max_refollows=2)._body(LANE, t1)
    assert len(_events(store, REFOLLOW, LANE)) == 2
    assert all(t < 5.0 for t in lane_ticks), lane_ticks
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


def test_restart_and_two_followers_racing_through_refollow_never_claim_the_next(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    barrier, errors = threading.Barrier(2), []
    settled = threading.Event()

    def process(n):
        try:
            # A restart: a new store handle and a new engine over the same database.
            store_n = _store(tmp_path)
            engine_n = QueueEngine(store_n, ops, coordinator=_always_ready_gate())
            clock = Clock()

            def observe(session, task_id):
                if n == 0 and not settled.is_set():
                    settled.set()
                    _settle(store_n, ops, t1)
                return engine_n.observe_task(session, task_id)

            follower = _follower(engine_n, store_n, clock, tick=engine_n.tick, observe=observe, max_refollows=2)
            barrier.wait()
            follower._body(LANE, t1)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=process, args=(n,)) for n in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(30)
    assert not errors, errors
    assert store.get_task(t2).status == QUEUED
    assert len(ops.sent) == 1
    assert len(_events(store, REFOLLOW, LANE)) <= 2


# -- P2: deduplicate only equivalent diagnoses --------------------------------

def _expire(store, task_id, observed, tail=""):
    recorder = follower_expiry_recorder(store, diagnose=_diag(observed, tail), max_refollows=0)
    return recorder(LANE, task_id, "RUNNING", 5.0)


def test_changed_diagnosis_records_a_new_typed_blocker(tmp_path):
    store = _store(tmp_path)
    task_id = _task(store, "RUNNING")
    first = _expire(store, task_id, {"error": "STATUS_PROBE_TIMEOUT"})
    assert first["recorded"] is True and first["blocker"] == "STATUS_PROBE_TIMEOUT"
    # After a restart the session is found asking for /login: a different cause.
    second = _expire(_store(tmp_path), task_id, {"state": "IDLE", "node_id": "dell"}, CLAUDE_LOGIN_IDLE)
    assert second["recorded"] is True, second
    assert second["blocker"] == "AUTH_EXPIRED" and second["admin_action"] == "RELOGIN_PROVIDER"
    assert second["changed_from"] == "STATUS_PROBE_TIMEOUT"
    events = _events(store, FOLLOWER_TTL_EXPIRED, LANE)
    assert len(events) == 2
    newest = max(events, key=lambda e: e["id"])
    meta = _meta(newest)
    assert meta["blocker"] == "AUTH_EXPIRED" and meta["blocker_changed_from"] == "STATUS_PROBE_TIMEOUT"
    assert "Invalid API key" not in str(meta)


def test_equivalent_diagnosis_is_still_deduplicated(tmp_path):
    store = _store(tmp_path)
    task_id = _task(store, "RUNNING")
    _expire(store, task_id, {"state": "IDLE", "node_id": "dell"}, CLAUDE_LOGIN_IDLE)
    # Same cause, node and pattern; only the scrollback (and so its hash) moved.
    again = _expire(store, task_id, {"state": "IDLE", "node_id": "dell"}, CLAUDE_LOGIN_IDLE + "\n> ")
    assert again == {"recorded": False, "reason": "DUPLICATE", "status": "RUNNING"}
    assert len(_events(store, FOLLOWER_TTL_EXPIRED, LANE)) == 1


def test_changed_node_or_error_code_is_not_equivalent(tmp_path):
    store = _store(tmp_path)
    task_id = _task(store, "RUNNING")
    _expire(store, task_id, {"error": "NODE_UNREACHABLE"})
    moved = _expire(store, task_id, {"error": "TUNNEL_DOWN"})
    assert moved["recorded"] is True and moved["blocker"] == "CONNECTION_LOST"
    assert moved["changed_from"] == "CONNECTION_LOST"
    assert len(_events(store, FOLLOWER_TTL_EXPIRED, LANE)) == 2


def test_legacy_undiagnosed_event_followed_by_a_diagnosis_is_recorded(tmp_path):
    store = _store(tmp_path)
    task_id = _task(store, "RUNNING")
    store.record_follower_expiry(task_id, session=LANE, ttl_seconds=5.0, settled_statuses=FOLLOW_STOP_STATUSES)
    typed = _expire(store, task_id, {"error": "STATUS_PROBE_TIMEOUT"})
    assert typed["recorded"] is True and typed["blocker"] == "STATUS_PROBE_TIMEOUT"
    assert typed["changed_from"] is None


# -- Codex re-review at a40a1ed: an observation never decides failure ---------

def test_observe_task_keeps_a_running_task_on_an_unclassified_status_error(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    ops.set_status(LANE, {"error": "STATUS_UNREADABLE"})
    result = engine.observe_task(LANE, t1)
    assert result.action == "OBSERVATION_UNAVAILABLE", result
    assert store.get_task(t1).status == RUNNING
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


def test_refollow_window_with_failing_probe_leaves_the_task_running_and_typed(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    clock = Clock()

    def observe(session, task_id):
        ops.set_status(LANE, {"error": "BACKEND_TIMEOUT"})  # transient, outside SESSION_UNREACHABLE_ERRORS
        return engine.observe_task(session, task_id)

    _follower(engine, store, clock, tick=lambda s: None, observe=observe, max_refollows=1)._body(LANE, t1)
    assert store.get_task(t1).status == RUNNING, "a re-follow must not fail a dispatched task"
    assert len(_events(store, REFOLLOW, LANE)) == 1
    assert len(_events(store, FOLLOWER_TTL_EXPIRED, LANE)) == 1
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1
