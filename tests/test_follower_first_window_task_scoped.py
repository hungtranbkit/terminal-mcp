"""The follower's FIRST window is task-scoped too (terminal-mcp#169 residual).

Recorded open at 78bdd20 (checkpoint round 4): re-follow windows already use
`observe_task`, but the first window still called the lane-wide
`QueueEngine.tick`. If the followed task T1 settled between the follower's
status check and that tick, the tick claimed -- and on later ticks
dispatched -- the lane's NEXT task T2, work nobody asked this follower to
start. `QueueEngine.tick_task(session, task_id)` acts only on `task_id`; the
claim guard sits under the store's write lock (and inside the governor's
admission lock, so quota/governor flow is unchanged).

A real `QueueStore` on a disposable database, the real `QueueEngine`, a fake
terminal (FakeOps).
"""
from __future__ import annotations

import inspect
import threading

from terminal_mcp import mcp_app
from terminal_mcp.queue_engine import QueueEngine
from terminal_mcp.queue_store import PRECHECK, QUEUED, RUNNING
from terminal_mcp.queue_task_follower import StartedTaskFollower
from terminal_mcp.request_governor import LLMGovernorConfig, RequestGovernor
from tests.test_follower_observe_only import BUSY, IDLE, LANE, _db, _engine_with_t1_running, _settle
from tests.test_follower_recovery import Clock, _store
from tests.test_queue_engine import FakeOps, _always_ready_gate


def _fresh(tmp_path, *prompts, governor_config=None):
    store, ops = _store(tmp_path), FakeOps()
    governor = RequestGovernor(governor_config, store) if governor_config is not None else None
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate(), governor=governor)
    ids = store.append_tasks(LANE, [{"prompt": p} for p in prompts])
    ops.set_status(LANE, dict(IDLE))
    return store, ops, engine, ids


# -- the engine step -----------------------------------------------------------------------

def test_tick_task_carries_its_own_task_to_running(tmp_path):
    store, ops, engine, (t1,) = _fresh(tmp_path, "please do the only piece of real work carefully")
    actions = []
    for _ in range(12):
        actions.append(engine.tick_task(LANE, t1).action)
        if store.get_task(t1).status == RUNNING:
            break
    assert store.get_task(t1).status == RUNNING and len(ops.sent) == 1
    assert actions[0] == "CLAIMED"


def test_tick_task_never_claims_the_next_task_after_its_own_settled(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    _settle(store, ops, t1)
    for _ in range(5):
        result = engine.tick_task(LANE, t1)
        assert result.action == "NOT_THIS_TASK" and result.task_id == t1, result
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


def test_tick_task_moves_the_lane_while_its_own_task_waits(tmp_path):
    """Codex re-review at 6119512 (P1): a task queued behind another must still
    progress -- the lane-wide tick did that, so the scoped step must too."""
    store, ops, engine, (t0, t1) = _fresh(tmp_path, "please do the earlier piece of work carefully",
                                          "please do the followed piece of work carefully")
    assert engine.tick_task(LANE, t1).action == "CLAIMED"
    assert store.get_task(t0).status == PRECHECK and store.get_task(t1).status == QUEUED
    for _ in range(12):
        engine.tick_task(LANE, t1)
        if store.get_task(t0).status == RUNNING:
            break
    assert store.get_task(t0).status == RUNNING and len(ops.sent) == 1


def test_queued_behind_an_unfollowed_running_task_still_runs(tmp_path):
    """The Codex scenario: T1 runs with no follower, T2 is started behind it."""
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    follower = StartedTaskFollower(engine.tick, lambda tid: {"status": store.get_task(tid).status},
                                   poll_interval_seconds=0, ttl_seconds=5, sleep=lambda _s: None,
                                   observe=engine.observe_task, tick_task=engine.tick_task)
    step = engine.tick_task(LANE, t2)  # steps T1 (its completion check), never claims
    assert step.action != "NOT_THIS_TASK" and step.task_id == t1, step
    assert store.get_task(t2).status == QUEUED
    _settle(store, ops, t1)
    claimed = engine.tick_task(LANE, t2)
    assert (claimed.action, claimed.task_id) == ("CLAIMED", t2), claimed
    assert follower.tick_task is not None


def test_tick_task_never_touches_a_different_current_task(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    _settle(store, ops, t1)
    engine.tick(LANE)  # an ordinary lane tick (not the follower) claims T2
    before = store.get_task(t2).status
    assert before == PRECHECK
    assert engine.tick_task(LANE, t1).action == "NOT_THIS_TASK"
    assert store.get_task(t2).status == before and len(ops.sent) == 1


def test_store_claim_guard_is_decided_under_the_write_lock(tmp_path):
    store, _ops, _engine, (t1, t2) = _fresh(tmp_path, "first piece of work, carefully",
                                            "second piece of work, carefully")
    with _db(store) as db:  # the followed task left QUEUED (settled) before the claim
        db.execute("UPDATE queue_tasks SET status = 'COMPLETED' WHERE id = ?", (t1,))
    assert store.claim_next_task(LANE, claimed_by="x", for_task_id=t1) is None
    assert store.get_task(t2).status == QUEUED
    claimed = store.claim_next_task(LANE, claimed_by="x", for_task_id=t2)
    assert claimed is not None and claimed.id == t2


def test_governor_path_is_scoped_and_keeps_its_quota_flow(tmp_path):
    store, ops, engine, (t0, t1) = _fresh(tmp_path, "please do the earlier piece of work carefully",
                                          "please do the followed piece of work carefully",
                                          governor_config=LLMGovernorConfig())
    assert engine.tick_task(LANE, t1).action == "CLAIMED"  # T0, ahead of the waiting T1
    assert store.get_task(t0).status == PRECHECK and store.get_task(t1).status == QUEUED
    with _db(store) as db:
        db.execute("UPDATE queue_tasks SET status = 'CANCELLED' WHERE id = ?", (t1,))
        db.execute("UPDATE queue_tasks SET status = 'COMPLETED' WHERE id = ?", (t0,))
    store.append_tasks(LANE, [{"prompt": "a later piece of work, carefully"}])
    assert engine.tick_task(LANE, t1).action == "NOT_THIS_TASK", "a settled task claims nothing"
    # quota: with no capacity, the governor's own QUEUED answer is unchanged
    store2, _ops2, engine2, (only,) = _fresh(tmp_path / "q", "the only piece of work, carefully",
                                             governor_config=LLMGovernorConfig(global_max_concurrency=0))
    result = engine2.tick_task(LANE, only)
    assert result.action == "QUEUED" and "global_limit" in result.detail
    assert store2.get_task(only).status == QUEUED


def test_restart_reclaims_only_the_followed_task(tmp_path):
    store, ops, engine, (t1, t2) = _fresh(tmp_path, "first piece of work, carefully",
                                          "second piece of work, carefully")
    assert engine.tick_task(LANE, t1).action == "CLAIMED"
    with _db(store) as db:  # the claiming engine crashed: its lease is long gone
        db.execute("UPDATE queue_tasks SET lease_expires_at = '2000-01-01T00:00:00Z' WHERE id = ?", (t1,))
    restarted = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(12):
        restarted.tick_task(LANE, t1)
        if store.get_task(t1).status == RUNNING:
            break
    assert store.get_task(t1).status == RUNNING
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


# -- the follower's first window ------------------------------------------------------------

def test_first_window_settle_between_check_and_tick_never_starts_t2(tmp_path):
    """Deterministic: T1 settles right after the follower read it as RUNNING."""
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    reads = []

    def status(task_id):
        row = {"status": store.get_task(task_id).status}
        reads.append(row["status"])
        if len(reads) == 1:
            _settle(store, ops, t1)  # settles AFTER the check, BEFORE the step
        return row

    clock = Clock()
    follower = StartedTaskFollower(engine.tick, status, poll_interval_seconds=1.0, ttl_seconds=30,
                                   monotonic=clock.monotonic, sleep=clock.sleep,
                                   observe=engine.observe_task, tick_task=engine.tick_task)
    assert follower.run_until_settled(LANE, t1) == "SETTLED"
    assert reads[0] == RUNNING
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


def test_first_window_concurrent_settle_never_starts_t2(tmp_path):
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    stop = threading.Event()

    def settle_soon():
        stop.wait(0.05)
        _settle(store, ops, t1)

    threading.Thread(target=settle_soon, daemon=True).start()
    follower = StartedTaskFollower(engine.tick, lambda tid: {"status": store.get_task(tid).status},
                                   poll_interval_seconds=0.001, ttl_seconds=5,
                                   observe=engine.observe_task, tick_task=engine.tick_task)
    assert follower.run_until_settled(LANE, t1) == "SETTLED"
    for _ in range(3):
        engine.tick_task(LANE, t1)
    assert store.get_task(t2).status == QUEUED and len(ops.sent) == 1


def test_first_window_still_auto_resumes_only_its_own_task(tmp_path):
    """The first window keeps `tick`'s step semantics for ITS task (incl. the
    completion check); nothing it does names another task."""
    store, ops, engine, t1, t2 = _engine_with_t1_running(tmp_path)
    ops.set_status(LANE, dict(BUSY))
    results = [engine.tick_task(LANE, t1) for _ in range(3)]
    assert all(r.task_id in (t1, None) for r in results)
    assert store.get_task(t2).status == QUEUED


def test_legacy_follower_without_tick_task_keeps_the_lane_tick():
    calls = []
    follower = StartedTaskFollower(lambda session: calls.append(("tick", session)),
                                   lambda tid: {"status": "RUNNING" if not calls else "COMPLETED"},
                                   poll_interval_seconds=0, ttl_seconds=5, sleep=lambda _s: None)
    assert follower.run_until_settled(LANE, "t") == "SETTLED"
    assert calls == [("tick", LANE)]


def test_mcp_app_wires_the_task_scoped_first_window():
    source = inspect.getsource(mcp_app)
    assert "tick_task=lambda session, task_id: queue_engine.tick_task(session, task_id)" in source
