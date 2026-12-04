"""Canary dt_130bfb6885624c56: follower TTL expiry becomes durable evidence.

Default OFF. With the flag off the follower behaves exactly as before (log
only). With it on, a follower that stops at TTL while the task is still
active writes ONE `FOLLOWER_TTL_EXPIRED` queue event and changes nothing
else: no status transition, no dispatch, no other task claimed.

Real `QueueStore` on a disposable tmp database; fake clock, no threads
except where `follow()` itself is the subject.
"""
from __future__ import annotations

import threading

import pytest

from terminal_mcp.config import QueueConfig, _load_queue_config
from terminal_mcp.queue_store import QueueStore
from terminal_mcp.queue_task_follower import (FOLLOWER_TTL_EXPIRED, StartedTaskFollower,
                                              follower_expiry_recorder)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _store(tmp_path) -> QueueStore:
    return QueueStore(tmp_path / "queue.db")


def _task(store: QueueStore, session: str = "lane-a", prompt: str = "work") -> str:
    (task_id,) = store.append_tasks(session, [{"prompt": prompt, "metadata": {"fast_agent_mode": True}}])
    return task_id


def _status(store: QueueStore):
    def read(task_id: str) -> dict:
        task = store.get_task(task_id)
        return {"task": task.to_dict()} if task else {"error": "TASK_NOT_FOUND"}
    return read


def _events(store: QueueStore, session: str, event_type: str) -> list[dict]:
    return [e for e in store.list_events(session, limit=200) if e.get("event_type") == event_type]


def _follower(store, clock, ticks, **kw) -> StartedTaskFollower:
    return StartedTaskFollower(lambda s: ticks.append(s), _status(store), poll_interval_seconds=1.0,
                               ttl_seconds=5.0, monotonic=clock.monotonic, sleep=clock.sleep, **kw)


def test_flag_defaults_off_and_parses_strictly():
    assert QueueConfig().follower_expiry_evidence is False
    assert _load_queue_config({}).follower_expiry_evidence is False
    assert _load_queue_config({"follower_expiry_evidence": True}).follower_expiry_evidence is True
    with pytest.raises(ValueError):
        _load_queue_config({"follower_expiry_evidence": "yes"})


def test_flag_off_keeps_legacy_behaviour_no_event(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store)
    follower = _follower(store, clock, ticks)  # no hook = flag OFF wiring
    follower._body("lane-a", task_id)
    assert _events(store, "lane-a", FOLLOWER_TTL_EXPIRED) == []
    assert follower.active_task_ids() == ()


def test_stale_follow_records_one_durable_event_and_changes_nothing_else(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store)
    before = store.get_task(task_id).to_dict()
    follower = _follower(store, clock, ticks, on_expired=follower_expiry_recorder(store))
    follower._body("lane-a", task_id)
    events = _events(store, "lane-a", FOLLOWER_TTL_EXPIRED)
    assert len(events) == 1
    assert events[0]["task_id"] == task_id
    after = store.get_task(task_id).to_dict()
    assert after["status"] == before["status"]  # evidence only, no transition
    assert after["claimed_by"] == before["claimed_by"]
    assert follower.active_task_ids() == ()  # thread slot released


def test_evidence_survives_restart_and_restore_reattaches(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store)
    claimed = store.claim_next_task("lane-a", claimed_by="canary-test", lease_seconds=60)
    assert claimed is not None and claimed.id == task_id  # now the lane's current task
    _follower(store, clock, ticks, on_expired=follower_expiry_recorder(store))._body("lane-a", task_id)
    # "crash": drop every in-memory object, reopen the same disposable db
    reopened = _store(tmp_path)
    assert len(_events(reopened, "lane-a", FOLLOWER_TTL_EXPIRED)) == 1
    gate = threading.Event()
    follower = StartedTaskFollower(lambda s: gate.wait(0.01), _status(reopened),
                                   poll_interval_seconds=0.01, ttl_seconds=0.2)
    restored = follower.restore_active_tasks(reopened)
    # The queue row is still active and opted in, so restart re-follows it;
    # the evidence row is not consumed or rewritten by doing so.
    assert restored["restored"] == [task_id]
    assert len(_events(reopened, "lane-a", FOLLOWER_TTL_EXPIRED)) == 1


def test_settled_or_blocked_task_never_records_expiry(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store)
    store.transition_task(task_id, "CANCELLED", event_type="TASK_CANCELLED", reason="test")
    _follower(store, clock, ticks, on_expired=follower_expiry_recorder(store))._body("lane-a", task_id)
    assert _events(store, "lane-a", FOLLOWER_TTL_EXPIRED) == []
    assert ticks == []  # a settled task is never ticked


def test_dedup_second_follow_reports_existing_and_records_once(tmp_path):
    store = _store(tmp_path)
    task_id = _task(store)
    release = threading.Event()
    follower = StartedTaskFollower(lambda s: release.wait(0.01), _status(store),
                                   poll_interval_seconds=0.01, ttl_seconds=0.3,
                                   on_expired=follower_expiry_recorder(store))
    first = follower.follow("lane-a", task_id)
    second = follower.follow("lane-a", task_id)
    assert first["reason"] == "FOLLOWING"
    assert second["reason"] == "ALREADY_FOLLOWING"
    for _ in range(200):
        if not follower.active_task_ids():
            break
        release.wait(0.02)
    assert follower.active_task_ids() == ()
    assert len(_events(store, "lane-a", FOLLOWER_TTL_EXPIRED)) == 1


def test_broken_hook_never_breaks_the_follower(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store)

    def boom(*_a):
        raise RuntimeError("disk full")

    follower = _follower(store, clock, ticks, on_expired=boom)
    follower._body("lane-a", task_id)
    assert follower.active_task_ids() == ()
    assert store.get_task(task_id) is not None
