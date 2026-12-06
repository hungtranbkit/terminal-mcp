"""Server-side follow-through for ONE task a client explicitly started
(task: TMCP-CALLED-TOOL-SPAM-002 -- "normal ChatGPT orchestration must
need one terminal_turn call per user request").

WHY THIS EXISTS. `QueueEngine.tick()` deliberately makes at most one
state transition per call, so starting a task and then carrying it to
completion takes several ticks (claim -> coordinator gate -> dispatch ->
running -> verifying -> completed). Before this module the only things
that ever called tick() were (a) the operator/ChatGPT, one explicit MCP
call per transition, or (b) `QueueLoop`, which is correct but sits behind
two deliberately OFF-by-default gates (`config.queue.enabled` globally
and `queue_lanes.auto_dispatch_enabled` per lane -- see queue_loop.py).
With those off, the only way a task moved was the client calling again
and again, which is exactly the "Called tool" wall this task is about.

WHAT IT IS NOT. This is not a second auto-dispatcher and it does not
weaken either of QueueLoop's gates. It follows exactly the ONE task it
was handed, and it stops the moment that task leaves the active set --
so it never claims the next QUEUED task off a lane, which is precisely
the autonomous behaviour those gates exist to withhold. A lane that has
not opted into QueueLoop still will not have its backlog dispatched; it
will only carry the single task whose start a caller explicitly asked
for, in the same call that persisted it.

BOUNDED. Every follower has a deadline (`ttl_seconds`) and a poll
interval, one daemon thread per started task, and a hard cap on how many
may run at once (`max_concurrent`). Over the cap, `follow()` refuses and
says so rather than growing threads without limit -- the caller's task is
already durably persisted either way, so a refusal costs progress speed,
never the task itself.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

_LOGGER = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_TTL_SECONDS = 900.0
DEFAULT_MAX_CONCURRENT = 8

#: A task in one of these is finished as far as this follower is concerned:
#: either genuinely done, or stopped on something only a human can move.
#: Kept as a literal tuple rather than imported from queue_store so this
#: module stays usable against any store exposing the same vocabulary (the
#: tests drive it with a fake).
FOLLOW_STOP_STATUSES = (
    "COMPLETED", "SKIPPED", "CANCELLED", "FAILED", "BLOCKED", "NEEDS_HUMAN",
    # PAUSED belongs here for the same reason: the coordinator gate parks a
    # task on a paused lane (observed live on hp-linux -- "session X is
    # already actively working in the same repo/worktree"), and tick() answers
    # PAUSED to every call after that. Following it would burn a thread for
    # the full TTL to learn nothing a human has not already been asked for.
    "PAUSED",
)


class StartedTaskFollower:
    """Carries explicitly-started tasks forward, one thread per task."""

    def __init__(self, tick: Callable[[str], Any], task_status: Callable[[str], dict[str, Any]], *,
                 poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 max_concurrent: int = DEFAULT_MAX_CONCURRENT,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 on_expired: Callable[[str, str, str | None, float], None] | None = None,
                 observe: Callable[[str, str], Any] | None = None,
                 tick_task: Callable[[str, str], Any] | None = None) -> None:
        self.tick = tick
        # The first window's step (terminal-mcp#169 residual): task-scoped,
        # e.g. `QueueEngine.tick_task`, so a settle between the status check
        # and the step can never claim/dispatch the lane's next task. The
        # lane-wide `tick` is used only when none is wired (legacy callers).
        self.tick_task = tick_task
        # The re-follow step (terminal-mcp#169, Codex P1): task-scoped and
        # observation-only, e.g. `QueueEngine.observe_task`. A re-follow window
        # NEVER calls the lane-wide `tick`, which could claim the lane's next
        # task once the followed one settles. Without it, a re-follow window
        # only polls the task row (fail closed).
        self.observe = observe
        self.task_status = task_status
        self.poll_interval_seconds = poll_interval_seconds
        self.ttl_seconds = ttl_seconds
        self.max_concurrent = max_concurrent
        self.monotonic = monotonic
        self.sleep = sleep
        # Optional, OFF unless wired (config queue.follower_expiry_evidence):
        # called once as (session, task_id, last_status, ttl_seconds) when the
        # follower stops at TTL_EXPIRED with the task still active.
        self.on_expired = on_expired
        self._lock = threading.Lock()
        self._active: dict[str, threading.Thread] = {}

    # -- state ---------------------------------------------------------

    def active_task_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._active)

    def _release(self, task_id: str) -> None:
        with self._lock:
            self._active.pop(task_id, None)

    # -- the follow loop ------------------------------------------------

    def status_of(self, task_id: str) -> str | None:
        """This task's durable status, or None when it cannot be read.

        Never raises: a follower that cannot read the store must stop
        quietly, not take the thread (or the server) down with it."""
        try:
            result = self.task_status(task_id)
        except Exception:  # noqa: BLE001 -- best effort; the record is durable regardless
            _LOGGER.warning("follower could not read task %s", task_id, exc_info=True)
            return None
        if not isinstance(result, dict):
            return None
        task = result.get("task")
        if isinstance(task, dict):
            return task.get("status")
        return result.get("status")

    def run_until_settled(self, session: str, task_id: str, *, observe_only: bool = False) -> str:
        """Tick `session` until `task_id` settles, the TTL expires, or the
        task becomes unreadable. Returns the reason it stopped -- used
        directly by the tests, and by the thread body below.

        With `observe_only` (every re-follow window) the step is
        `observe(session, task_id)` instead of the lane-wide tick, or nothing
        at all when no observation step is wired."""
        deadline = self.monotonic() + self.ttl_seconds
        while True:
            status = self.status_of(task_id)
            if status is None:
                return "UNREADABLE"
            if status in FOLLOW_STOP_STATUSES:
                return "SETTLED"
            if self.monotonic() >= deadline:
                return "TTL_EXPIRED"
            try:
                if not observe_only:
                    if self.tick_task is not None:
                        self.tick_task(session, task_id)
                    else:
                        self.tick(session)
                elif self.observe is not None:
                    self.observe(session, task_id)
            except Exception:  # noqa: BLE001 -- one bad tick must not end the follow
                _LOGGER.warning("follower tick failed for session %s", session, exc_info=True)
            self.sleep(self.poll_interval_seconds)

    def follow(self, session: str, task_id: str) -> dict[str, Any]:
        """Start following `task_id`. Idempotent per task id: a second
        call while one is already in flight reports the existing follower
        rather than starting a second thread against the same lane."""
        if not session or not task_id:
            return {"following": False, "reason": "TASK_REQUIRED"}
        with self._lock:
            if task_id in self._active:
                return {"following": True, "reason": "ALREADY_FOLLOWING", "task_id": task_id}
            if len(self._active) >= self.max_concurrent:
                return {"following": False, "reason": "FOLLOWER_CAPACITY",
                        "task_id": task_id, "max_concurrent": self.max_concurrent}
            thread = threading.Thread(target=self._body, args=(session, task_id),
                                      name=f"task-follower-{task_id[:8]}", daemon=True)
            self._active[task_id] = thread
        thread.start()
        return {"following": True, "reason": "FOLLOWING", "task_id": task_id,
                "ttl_seconds": self.ttl_seconds}

    def restore_active_tasks(self, store: Any) -> dict[str, Any]:
        """Reattach the bounded follower to opted-in durable tasks after restart.

        Only tasks explicitly created through Fast Agent Mode (or long_task)
        are resumed here; this does not turn ordinary queue rows into new
        autonomous dispatches or claim another task from their lane.
        """
        restored: list[str] = []
        for lane in store.list_all_lanes():
            task = lane.get("current_task") if isinstance(lane, dict) else None
            if not isinstance(task, dict):
                continue
            metadata = task.get("metadata") or {}
            if not (metadata.get("fast_agent_mode") or metadata.get("long_task")):
                continue
            if task.get("status") not in {
                    "QUEUED", "PRECHECK", "READY", "DISPATCHING", "DISPATCH_UNCERTAIN",
                    "RUNNING", "VERIFYING", "WAITING_SESSION"}:
                continue
            result = self.follow(str(lane.get("session") or task.get("session") or ""),
                                 str(task.get("id") or ""))
            if result.get("following"):
                restored.append(str(task["id"]))
        return {"restored": restored, "count": len(restored)}

    #: Local backstop on top of the store's durable count (follower_recovery).
    MAX_LOCAL_REFOLLOWS = 5

    def _body(self, session: str, task_id: str) -> None:
        try:
            reason = self.run_until_settled(session, task_id)
            refollows = 0
            while reason == "TTL_EXPIRED":
                decision = self._report_expired(session, task_id)
                if not (isinstance(decision, dict) and decision.get("refollow") is True
                        and refollows < self.MAX_LOCAL_REFOLLOWS):
                    break
                refollows += 1
                _LOGGER.warning("follower re-following task %s on %s (%s/%s, cause %s)", task_id, session,
                                decision.get("attempt"), self.MAX_LOCAL_REFOLLOWS, decision.get("cause"))
                reason = self.run_until_settled(session, task_id, observe_only=True)
        finally:
            self._release(task_id)

    def _report_expired(self, session: str, task_id: str) -> Any:
        """The follower stopped but the task did not settle. Without a hook
        this is only a log line (legacy behaviour); with one it becomes
        durable evidence. Never raises -- the task row stays authoritative."""
        _LOGGER.warning("follower TTL expired for task %s on %s (task still active)", task_id, session)
        if self.on_expired is None:
            return None
        try:
            return self.on_expired(session, task_id, self.status_of(task_id), self.ttl_seconds)
        except Exception:  # noqa: BLE001 -- evidence is best effort; never re-follow on error
            _LOGGER.warning("follower expiry hook failed for task %s", task_id, exc_info=True)
            return None


#: Event type written by `follower_expiry_recorder`. Not a status: the task
#: keeps whatever status the queue gave it.
FOLLOWER_TTL_EXPIRED = "FOLLOWER_TTL_EXPIRED"


def follower_expiry_recorder(store: Any, *, diagnose: Callable[[str], tuple[dict[str, Any], str]] | None = None,
                             max_refollows: int = 0) -> Callable[[str, str, str | None, float], Any]:
    """Build the `on_expired` hook that records one durable queue event.

    The status the follower last polled is NOT trusted: the task may have
    settled since. The decision is delegated to the store's
    `record_follower_expiry`, which re-reads the row and inserts inside one
    write transaction. A store without that method records nothing (fail
    closed) -- this hook never falls back to an unguarded insert."""
    guarded = getattr(store, "record_follower_expiry", None)

    def record(session: str, task_id: str, polled_status: str | None, ttl_seconds: float) -> Any:
        if not callable(guarded):
            _LOGGER.warning("follower expiry not recorded for %s: store has no atomic guard", task_id)
            return None
        if diagnose is None:
            return guarded(task_id, session=session, ttl_seconds=ttl_seconds,
                           settled_statuses=FOLLOW_STOP_STATUSES)
        from .follower_recovery import classify_expiry
        try:
            observed, tail_text = diagnose(session)
        except Exception:  # noqa: BLE001 -- an unreadable session is a typed cause, not a crash
            observed, tail_text = {"error": "STATUS_PROBE_TIMEOUT"}, ""
        diagnosis = classify_expiry(polled_status, observed, tail_text)
        return guarded(task_id, session=session, ttl_seconds=ttl_seconds,
                       settled_statuses=FOLLOW_STOP_STATUSES, diagnosis=diagnosis,
                       max_refollows=max_refollows)
    return record
