"""Typed diagnosis and bounded recovery at follower TTL (follower_recovery.py).

Real `QueueStore` on a disposable database, a fake clock, and fake
status/tail readers. Statuses are set directly on the row to reach the states
under test without a queue engine.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest

from terminal_mcp.config import QueueConfig, _load_queue_config
from terminal_mcp.follower_recovery import classify_expiry, make_diagnose
from terminal_mcp.queue_store import QueueStore
from terminal_mcp.queue_task_follower import (FOLLOWER_TTL_EXPIRED, StartedTaskFollower,
                                              follower_expiry_recorder)

REFOLLOW = "FOLLOWER_RECOVERY_REFOLLOW"
CLAUDE_LOGIN_IDLE = "\n".join([
    "╭──────────────────────────────────────╮",
    "│ ✻ Welcome to Claude Code!            │",
    "╰──────────────────────────────────────╯",
    "  ⎿  API Error: 401 {\"type\":\"error\",\"error\":{\"type\":\"authentication_error\"}}",
    "  Invalid API key · Please run /login",
    "> ",
])


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _store(tmp_path):
    return QueueStore(tmp_path / "queue.db")


def _task(store, status, session="lane-a"):
    (task_id,) = store.append_tasks(session, [{"prompt": "work", "metadata": {"fast_agent_mode": True}}])
    with sqlite3.connect(store.path if hasattr(store, "path") else store.db_path) as db:
        db.execute("UPDATE queue_tasks SET status = ? WHERE id = ?", (status, task_id))
    return task_id


def _status(store):
    def read(task_id):
        task = store.get_task(task_id)
        return {"task": task.to_dict()} if task else {"error": "TASK_NOT_FOUND"}
    return read


def _events(store, event_type, session="lane-a"):
    return [e for e in store.list_events(session, limit=500) if e.get("event_type") == event_type]


def _meta(event):
    raw = event.get("metadata") or event.get("metadata_json") or "{}"
    return raw if isinstance(raw, dict) else json.loads(raw)


def _diag(observed, tail=""):
    return lambda session: (observed, tail)


def _follower(store, clock, ticks, recorder):
    # Re-follow windows step through the task-scoped observation (#169 P1).
    return StartedTaskFollower(lambda s: ticks.append(s), _status(store), poll_interval_seconds=1.0,
                               ttl_seconds=5.0, monotonic=clock.monotonic, sleep=clock.sleep,
                               on_expired=recorder, observe=lambda s, _task_id: ticks.append(s))


# -- classification ----------------------------------------------------------

@pytest.mark.parametrize("status,observed,tail,cause", [
    ("RUNNING", {"error": "STATUS_PROBE_TIMEOUT"}, "", "STATUS_PROBE_TIMEOUT"),
    ("RUNNING", {"error": "NODE_UNREACHABLE"}, "", "CONNECTION_LOST"),
    ("RUNNING", {"error": "TUNNEL_DOWN"}, "", "CONNECTION_LOST"),
    ("RUNNING", {"error": "SESSION_NOT_FOUND"}, "", "SESSION_LOST"),
    ("RUNNING", {"state": "IDLE"}, CLAUDE_LOGIN_IDLE, "AUTH_EXPIRED"),
    ("RUNNING", {"state": "RUNNING"}, "OAuth token has expired. Please obtain a new token", "AUTH_EXPIRED"),
    ("RUNNING", {"state": "IDLE"}, "Your access token could not be refreshed. Please sign in again.", "AUTH_EXPIRED"),
    ("RUNNING", {"state": "RUNNING"}, "editing src/login.py; added a /login route", "STILL_RUNNING"),
    ("RUNNING", {"state": "IDLE"}, "done with step 3\n> ", "IDLE_NO_COMPLETION"),
    ("RUNNING", {"state": "WAITING_INPUT", "input_required": True}, "", "WAITING_INPUT"),
    ("DISPATCH_UNCERTAIN", {"state": "RUNNING"}, "", "DISPATCH_UNCERTAIN"),
    ("DISPATCH_UNCERTAIN", {"error": "STATUS_PROBE_TIMEOUT"}, CLAUDE_LOGIN_IDLE, "DISPATCH_UNCERTAIN"),
    ("RUNNING", None, "", "STATUS_PROBE_TIMEOUT"),
])
def test_classification_is_typed(status, observed, tail, cause):
    assert classify_expiry(status, observed, tail)["cause"] == cause


def test_refollow_only_for_confirmed_dispatch_and_waitable_causes():
    for status in ("QUEUED", "PRECHECK", "READY", "DISPATCHING", "WAITING_SESSION", "DISPATCH_UNCERTAIN"):
        assert classify_expiry(status, {"state": "RUNNING"}, "")["refollow_eligible"] is False
    assert classify_expiry("RUNNING", {"state": "RUNNING"}, "")["refollow_eligible"] is True
    assert classify_expiry("VERIFYING", {"error": "STATUS_PROBE_TIMEOUT"}, "")["refollow_eligible"] is True
    assert classify_expiry("RUNNING", {"state": "IDLE"}, CLAUDE_LOGIN_IDLE)["refollow_eligible"] is False


def test_checkpoint_never_contains_pane_text():
    secret = "sk-ant-api03-SECRET-should-never-be-stored"
    result = classify_expiry("RUNNING", {"state": "IDLE", "node_id": "dell"}, secret + "\nPlease run /login")
    blob = json.dumps(result)
    assert secret not in blob
    assert result["checkpoint"]["auth_pattern"] == "claude_run_login"
    assert len(result["checkpoint"]["tail_sha256"]) == 64


# -- durable, bounded recovery ----------------------------------------------

def test_running_task_is_refollowed_at_most_max_times_then_typed_blocker(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, "RUNNING")
    recorder = follower_expiry_recorder(store, diagnose=_diag({"state": "RUNNING"}), max_refollows=2)
    follower = _follower(store, clock, ticks, recorder)
    follower._body("lane-a", task_id)
    assert len(_events(store, REFOLLOW)) == 2
    (blocker,) = _events(store, FOLLOWER_TTL_EXPIRED)
    meta = _meta(blocker)
    assert meta["blocker"] == "STILL_RUNNING" and meta["refollows_used"] == 2
    assert meta["approval_required"] is True and meta["auto_retry"] is False
    assert store.get_task(task_id).status == "RUNNING"
    # Three follow windows of ~5 ticks each, then it stops.
    assert 12 <= len(ticks) <= 18
    assert follower.active_task_ids() == ()


def test_refollow_budget_survives_restart(tmp_path):
    clock, ticks = Clock(), []
    task_id = _task(_store(tmp_path), "RUNNING")
    for _ in range(4):  # four process lifetimes, each expiring once
        store = _store(tmp_path)
        recorder = follower_expiry_recorder(store, diagnose=_diag({"error": "STATUS_PROBE_TIMEOUT"}),
                                            max_refollows=2)
        StartedTaskFollower(lambda s: ticks.append(s), _status(store), ttl_seconds=5.0,
                            monotonic=clock.monotonic, sleep=clock.sleep,
                            on_expired=recorder)._body("lane-a", task_id)
    store = _store(tmp_path)
    assert len(_events(store, REFOLLOW)) == 2
    blockers = _events(store, FOLLOWER_TTL_EXPIRED)
    assert len(blockers) == 1 and _meta(blockers[0])["blocker"] == "STATUS_PROBE_TIMEOUT"


def test_dispatch_uncertain_is_never_retried_or_refollowed(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, "DISPATCH_UNCERTAIN")
    recorder = follower_expiry_recorder(store, diagnose=_diag({"state": "RUNNING"}), max_refollows=5)
    _follower(store, clock, ticks, recorder)._body("lane-a", task_id)
    assert _events(store, REFOLLOW) == []
    (blocker,) = _events(store, FOLLOWER_TTL_EXPIRED)
    meta = _meta(blocker)
    assert meta["blocker"] == "DISPATCH_UNCERTAIN"
    assert meta["admin_action"] == "CONFIRM_DISPATCH_OUTCOME"
    assert meta["auto_retry"] is False and meta["approval_required"] is True
    assert len(ticks) <= 6  # one TTL window only
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"


def test_claude_idle_asking_for_login_is_auth_expired_not_refollowed(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, "RUNNING")
    recorder = follower_expiry_recorder(store, diagnose=_diag({"state": "IDLE", "node_id": "dell"},
                                                              CLAUDE_LOGIN_IDLE), max_refollows=2)
    _follower(store, clock, ticks, recorder)._body("lane-a", task_id)
    assert _events(store, REFOLLOW) == []
    meta = _meta(_events(store, FOLLOWER_TTL_EXPIRED)[0])
    assert meta["blocker"] == "AUTH_EXPIRED" and meta["admin_action"] == "RELOGIN_PROVIDER"
    assert meta["checkpoint"]["auth_pattern"] in {"claude_run_login", "claude_invalid_api_key",
                                                 "api_401_authentication_error"}
    assert "Invalid API key" not in json.dumps(meta)


@pytest.mark.parametrize("status", ["QUEUED", "READY", "DISPATCHING", "WAITING_SESSION"])
def test_unconfirmed_dispatch_is_never_refollowed(tmp_path, status):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, status)
    recorder = follower_expiry_recorder(store, diagnose=_diag({"state": "RUNNING"}), max_refollows=5)
    _follower(store, clock, ticks, recorder)._body("lane-a", task_id)
    assert _events(store, REFOLLOW) == []
    assert len(_events(store, FOLLOWER_TTL_EXPIRED)) == 1


def test_connection_lost_while_running_is_refollowed_within_budget(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, "VERIFYING")
    recorder = follower_expiry_recorder(store, diagnose=_diag({"error": "NODE_UNREACHABLE"}), max_refollows=1)
    _follower(store, clock, ticks, recorder)._body("lane-a", task_id)
    (event,) = _events(store, REFOLLOW)
    assert _meta(event)["cause"] == "CONNECTION_LOST"
    assert _meta(_events(store, FOLLOWER_TTL_EXPIRED)[0])["blocker"] == "CONNECTION_LOST"


def test_task_settling_during_refollow_stops_without_blocker(tmp_path):
    store, clock = _store(tmp_path), Clock()
    task_id = _task(store, "RUNNING")
    ticks = []

    def tick(session):
        ticks.append(session)
        if len(ticks) == 8:  # inside the first re-follow window
            with sqlite3.connect(store.path if hasattr(store, "path") else store.db_path) as db:
                db.execute("UPDATE queue_tasks SET status = 'COMPLETED' WHERE id = ?", (task_id,))

    recorder = follower_expiry_recorder(store, diagnose=_diag({"state": "RUNNING"}), max_refollows=2)
    StartedTaskFollower(tick, _status(store), ttl_seconds=5.0, monotonic=clock.monotonic,
                        sleep=clock.sleep, on_expired=recorder,
                        observe=lambda s, _task_id: tick(s))._body("lane-a", task_id)
    assert len(_events(store, REFOLLOW)) == 1
    assert _events(store, FOLLOWER_TTL_EXPIRED) == []


def test_hook_error_never_refollows(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, "RUNNING")

    def broken(*_args):
        raise RuntimeError("boom")

    _follower(store, clock, ticks, broken)._body("lane-a", task_id)
    assert len(ticks) <= 6


def test_without_diagnose_the_legacy_evidence_path_is_unchanged(tmp_path):
    store, clock, ticks = _store(tmp_path), Clock(), []
    task_id = _task(store, "RUNNING")
    _follower(store, clock, ticks, follower_expiry_recorder(store))._body("lane-a", task_id)
    assert _events(store, REFOLLOW) == []
    meta = _meta(_events(store, FOLLOWER_TTL_EXPIRED)[0])
    assert "blocker" not in meta


# -- bounded diagnosis -------------------------------------------------------

def test_hanging_status_probe_is_status_probe_timeout_within_bound():
    release = threading.Event()
    diagnose = make_diagnose(lambda s: (release.wait(10), {"state": "RUNNING"})[1],
                             lambda s: {"output": ""}, timeout_seconds=0.3)
    started = time.monotonic()
    observed, tail = diagnose("lane-a")
    release.set()
    assert observed == {"error": "STATUS_PROBE_TIMEOUT"} and tail == ""
    assert time.monotonic() - started < 2


def test_diagnose_reads_tail_only_when_status_is_readable():
    calls = []
    diagnose = make_diagnose(lambda s: {"error": "NODE_UNREACHABLE"},
                             lambda s: calls.append(s) or {"output": "x"}, timeout_seconds=1)
    assert diagnose("lane-a") == ({"error": "NODE_UNREACHABLE"}, "")
    assert calls == []
    diagnose = make_diagnose(lambda s: {"state": "IDLE"}, lambda s: {"lines": ["a", "Please run /login"]},
                             timeout_seconds=1)
    assert diagnose("lane-a")[1].endswith("Please run /login")


def test_raising_status_probe_is_typed_not_crash():
    diagnose = make_diagnose(lambda s: 1 / 0, None, timeout_seconds=1)
    observed, _ = diagnose("lane-a")
    assert observed == {"error": "ZeroDivisionError"}
    assert classify_expiry("RUNNING", observed, "")["cause"] == "UNKNOWN"


# -- config ------------------------------------------------------------------

def test_max_refollows_config_is_strict():
    assert QueueConfig().follower_max_refollows == 2
    assert _load_queue_config({}).follower_max_refollows == 2
    assert _load_queue_config({"follower_max_refollows": 0}).follower_max_refollows == 0
    for bad in (True, -1, 6, "2", 1.5):
        with pytest.raises(ValueError):
            _load_queue_config({"follower_max_refollows": bad})
