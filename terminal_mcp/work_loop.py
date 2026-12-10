"""The Work coordinator tick.

WHAT THIS DOES NOT DO

It does not dispatch. `queue_engine.py` already owns that, with the guarded
transactional send, the idempotency key and the reconciliation that stops a
prompt being sent twice. Adding a second dispatcher would reintroduce exactly
the race that machinery exists to prevent.

What this loop owns is the layer above: keeping a work RUN's state honest
against what the queue actually did, opening and clearing the gates, and --
the one thing with teeth -- deciding which lanes are allowed to run
automatically at all.

THE ONE PRIVILEGED ACTION

`auto_dispatch_enabled` defaults to False on every queue lane. That is the
existing safety posture and this loop does not weaken it: it turns
auto-dispatch ON only for a lane that is a `-work` session, belongs to an
active work run, and passes eligibility. It never enables it anywhere else,
and a test asserts that directly, because this is the single place where a
bug would put an autonomous agent in front of a human's terminal.

Turning it OFF is unconditional -- a paused or finished run stops its lane
regardless of anything else, since refusing to stop is a far worse failure
than refusing to start.

PER LANE, NOT PER RUN (Approval Gate Invariant V1.1, F06)

Dispatch is decided once per lane from EVERY active run on it, unbounded by
the tick limit: a run whose gate aggregate is not PASS, or that waits for an
approval, vetoes the whole lane, and a veto, an unknown (evidence, run list,
contract or veto read failing) or an ineligible lane is turned OFF even if it
was already on. A toggle is reported as done only after the queue confirmed
it; a refusal, an error response or a mismatched read-back is a tick error.
This is a tick-level control: it does not fence an individual dispatch.

BOUNDED, LIKE ITS SIBLINGS

Same daemon-thread-with-a-stop-Event shape as MaintenanceLoop, RecoveryLoop
and FleetSyncLoop. Each tick does a fixed amount of work over the active
runs; nothing here is unbounded, retried tightly, or able to starve the
threads the rest of the process shares.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import work_store as ws
from .work_eligibility import evaluate as evaluate_eligibility, is_work_session

_LOGGER = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 20
DEFAULT_MAX_RUNS_PER_TICK = 25


@dataclass
class WorkLoopConfig:
    # OFF by default, unlike the fleet refresh loop. That difference is
    # deliberate: the fleet loop only reads and re-projects local data, while
    # this one can cause an agent to be handed work. A capability that acts
    # on its own starts disabled.
    enabled: bool = False
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    max_runs_per_tick: int = DEFAULT_MAX_RUNS_PER_TICK
    # Auto-enabling a `-work` lane's dispatch is the privileged action; a
    # deployment can keep the coordinator's bookkeeping while leaving the
    # actual enabling to a human.
    auto_enable_dispatch: bool = True


class WorkCoordinatorLoop:
    def __init__(self, *, service: Any, config: WorkLoopConfig,
                 evidence: Callable[[], dict[str, Any]] | None = None) -> None:
        self.service = service
        self._config = config
        # Sessions/nodes/statuses the eligibility gate needs. Injected because
        # the caller has already listed them for its own reasons and a
        # second fan-out per tick would be pure cost.
        self._evidence = evidence or (lambda: {"sessions": [], "nodes": {}, "statuses": {}})
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._ticks = 0
        self._last_tick_at: float | None = None
        self._last_error: str | None = None
        self._last_result: dict[str, Any] = {}

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if not self._config.enabled:
            _LOGGER.info("work coordinator disabled by config")
            return
        self._thread = threading.Thread(target=self._run, name="terminal-mcp-work",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 -- a dead loop is worse than a bad tick
                _LOGGER.exception("work coordinator: tick failed")
            self._stop_event.wait(self._config.interval_seconds)

    # -- one tick -------------------------------------------------------------

    def tick(self) -> dict[str, Any]:
        """One pass over the active runs. Never raises.

        Run bookkeeping (contract, READY->RUNNING, COMPLETE, BLOCKED) is
        bounded by max_runs_per_tick. The dispatch decision is per lane and
        reads every active run, unbounded: a veto a tick limit could hide is
        not a veto."""
        self._ticks += 1
        result: dict[str, Any] = {"tick": self._ticks, "runs": [], "errors": [],
                                  "lanes_enabled": [], "lanes_disabled": []}
        evidence: dict[str, Any] | None
        try:
            evidence = self._evidence()
        except Exception as exc:  # noqa: BLE001
            evidence = None  # unknown: no lane is eligible this tick
            result["errors"].append(f"evidence:{type(exc).__name__}")

        runs_unknown = False
        try:
            runs = self.service.store.list_runs(include_terminal=False,
                                                limit=self._config.max_runs_per_tick)
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"list_runs:{type(exc).__name__}")
            runs = []
            # No run was advanced or contract-checked this tick: every lane is
            # unknown, so none may be enabled (fail closed).
            runs_unknown = True

        reports: dict[str, dict[str, Any]] = {}
        failed_lanes: set[str] = set()
        for run in runs:
            try:
                report = self._advance(run)
                result["runs"].append(report)
                reports[run.work_id] = report
            except Exception as exc:  # noqa: BLE001 -- one bad run never stops the rest
                result["errors"].append(f"{run.work_id}:{type(exc).__name__}")
                _LOGGER.exception("work coordinator: run %s failed", run.work_id)
                if run.lane:
                    failed_lanes.add(run.lane)  # fail closed: its lane is not enabled

        try:
            active: list[ws.WorkRun] | None = self.service.store.active_runs()
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"active_runs:{type(exc).__name__}")
            active = None
        lanes: dict[str, list[str]] = {}
        for run in list(runs) + list(active or []):
            if run.lane and run.work_id not in lanes.setdefault(run.lane, []):
                lanes[run.lane].append(run.work_id)
        for lane, work_ids in lanes.items():
            try:
                self._decide_lane(lane, work_ids, active, evidence,
                                  runs_unknown or lane in failed_lanes, reports, result)
            except Exception as exc:  # noqa: BLE001 -- fail closed
                result["errors"].append(f"lane:{lane}:{type(exc).__name__}")
                _LOGGER.exception("work coordinator: lane %s decision failed", lane)
                if self._set_dispatch(lane, False, work_ids, result):
                    result["lanes_disabled"].append(lane)

        self._last_result = result
        self._last_tick_at = time.time()
        self._last_error = result["errors"][0] if result["errors"] else None
        return result

    def _advance(self, run: ws.WorkRun) -> dict[str, Any]:
        """Reconcile one run's state against what the queue actually did.
        Dispatch is not decided here: see _decide_lane."""
        report: dict[str, Any] = {"work_id": run.work_id, "state": run.state,
                                  "actions": []}
        contract = self.service.evaluate_contract(run.work_id)
        report["progress"] = contract.get("progress")

        # READY -> RUNNING once the queue actually has work moving. The store
        # refuses it while the run's gate aggregate is not PASS.
        if run.state == ws.READY and (contract.get("progress") or {}).get("total_tasks"):
            if self._try_transition(run.work_id, ws.RUNNING, actor="coordinator"):
                report["actions"].append("running")

        # The contract decides completion -- never a worker's own claim.
        if contract.get("satisfied") and run.state in (ws.RUNNING, ws.VERIFYING):
            if self._try_transition(run.work_id, ws.COMPLETE, actor="coordinator"):
                self.service.store.record_event(
                    run.work_id, kind="contract_satisfied",
                    summary="every required task complete, nothing blocked, gates PASS",
                    actor="coordinator")
                report["actions"].append("complete")

        # A blocked task surfaces as a blocked RUN rather than silently
        # stalling: a run that is going nowhere must say so.
        blocked = [u for u in contract.get("unmet", []) if u["reason"] == "TASK_BLOCKED"]
        if blocked and run.state == ws.RUNNING:
            if self._try_transition(run.work_id, ws.BLOCKED, actor="coordinator",
                                    reason=f"{len(blocked)} task(s) blocked"):
                report["actions"].append("blocked")

        report["state"] = (self.service.store.get_run(run.work_id) or run).state
        return report

    def _decide_lane(self, lane: str, work_ids: list[str], active: list[ws.WorkRun] | None,
                     evidence: dict[str, Any] | None, failed: bool,
                     reports: dict[str, dict[str, Any]], result: dict[str, Any]) -> None:
        """Enable a lane only when a run on it should run, nothing vetoes it,
        nothing about it is unknown, and it is eligible. Otherwise OFF."""
        if evidence is None:
            verdict: dict[str, Any] = {"eligible": False, "reason": "EVIDENCE_UNAVAILABLE",
                                       "detail": "eligibility evidence could not be read"}
        else:
            verdict = self._lane_verdict(lane, evidence)
        hold: str | None = None
        want = False
        veto: dict[str, Any] = {"reasons": []}
        if active is None:
            hold = "ACTIVE_RUNS_UNKNOWN"
        else:
            want = any(r.lane == lane and r.state in (ws.READY, ws.RUNNING, ws.VERIFYING)
                       for r in active)
            veto = self.service.store.lane_veto(lane)
            if veto["vetoed"]:
                hold = "LANE_VETOED"
        if hold is None and failed:
            hold = "RUN_EVALUATION_FAILED"
        for work_id in work_ids:
            if work_id in reports:
                reports[work_id]["eligibility"] = verdict
                if hold:
                    reports[work_id]["lane_hold"] = {"code": hold,
                                                     "reasons": veto["reasons"]}

        if want and hold is None and verdict.get("eligible"):
            # The privileged action, and the only one that can hand an agent work.
            if self._config.auto_enable_dispatch and self._set_dispatch(lane, True, work_ids,
                                                                        result):
                result["lanes_enabled"].append(lane)
                self._mark(reports, work_ids, "dispatch_enabled")
            return
        # Nothing wants the lane, a veto, an unknown, or an ineligible lane:
        # OFF, also when it was already on. Refusing to stop is far worse than
        # refusing to start.
        if self._set_dispatch(lane, False, work_ids, result):
            result["lanes_disabled"].append(lane)
            self._mark(reports, work_ids, "dispatch_disabled")

    @staticmethod
    def _mark(reports: dict[str, dict[str, Any]], work_ids: list[str], action: str) -> None:
        for work_id in work_ids:
            if work_id in reports:
                reports[work_id]["actions"].append(action)

    def _lane_verdict(self, lane: str, evidence: dict[str, Any]) -> dict[str, Any]:
        if not lane:
            return {"eligible": False, "reason": "NO_LANE", "detail": "run has no lane"}
        sessions = {s.get("name"): s for s in (evidence.get("sessions") or [])}
        row = sessions.get(lane, {})
        node_id = row.get("node_id")
        return evaluate_eligibility(
            lane,
            status=(evidence.get("statuses") or {}).get(lane, {"exists": True}
                                                        if row else None),
            node=(evidence.get("nodes") or {}).get(node_id) if node_id else None,
            input_allowed=row.get("input_allowed"),
            input_denied_reason=row.get("input_denied_reason")).as_dict()

    def _set_dispatch(self, lane: str, enabled: bool, work_ids: list[str],
                      result: dict[str, Any]) -> bool:
        """Enable/disable automatic dispatch on a lane; True only when the
        queue confirmed the change.

        The `is_work_session` check is repeated here rather than trusted to
        the caller. This is the one function in the whole runtime that can
        cause an autonomous agent to be handed a human's terminal, and a
        second check costs nothing next to that. An unknown current state
        never enables; it still attempts to disable."""
        queue = getattr(self.service, "queue", None)
        if queue is None or not lane:
            if queue is None and lane and not enabled:
                # A required disable that cannot even be attempted is unconfirmed.
                self._toggle_failed(lane, enabled, "NO_QUEUE", work_ids, result)
            return False
        if enabled and not is_work_session(lane):
            _LOGGER.error("work coordinator: refusing to auto-enable dispatch on %r, "
                          "which is not a -work session", lane)
            return False
        setter = getattr(queue, "set_auto_dispatch", None)
        if setter is None:
            if not enabled:
                self._toggle_failed(lane, enabled, "NO_SETTER", work_ids, result)
            return False
        try:
            current = queue.status(lane)
        except Exception as exc:  # noqa: BLE001
            current = {"error": f"STATUS_{type(exc).__name__}"}
        known = current.get("auto_dispatch_enabled") \
            if isinstance(current, dict) and not current.get("error") else None
        if not isinstance(known, bool):
            # Unknown current state (error, or no boolean flag): never enable;
            # a disable is still attempted and must be confirmed by readback.
            if enabled:
                self._toggle_failed(lane, enabled, "STATUS_UNKNOWN", work_ids, result)
                return False
        elif known == enabled:
            return False
        try:
            response = setter(lane, enabled)
        except Exception as exc:  # noqa: BLE001 -- never fatal to a tick, never hidden
            _LOGGER.exception("work coordinator: could not set dispatch on %s", lane)
            self._toggle_failed(lane, enabled, f"SETTER_{type(exc).__name__}", work_ids,
                                result)
            return False
        if isinstance(response, dict) and response.get("error"):
            self._toggle_failed(lane, enabled, f"RESPONSE_{response.get('error')}", work_ids,
                                result)
            return False
        try:
            readback = queue.status(lane)
        except Exception as exc:  # noqa: BLE001
            self._toggle_failed(lane, enabled, f"READBACK_{type(exc).__name__}", work_ids,
                                result)
            return False
        confirmed = readback.get("auto_dispatch_enabled") \
            if isinstance(readback, dict) and not readback.get("error") else None
        if not isinstance(confirmed, bool) or confirmed != enabled:
            self._toggle_failed(lane, enabled, "READBACK_MISMATCH", work_ids, result)
            return False
        for work_id in work_ids:
            self.service.store.record_event(
                work_id, kind="dispatch_toggled",
                summary=f"auto-dispatch {'enabled' if enabled else 'disabled'} on {lane}",
                actor="coordinator")
        return True

    def _toggle_failed(self, lane: str, enabled: bool, reason: str, work_ids: list[str],
                       result: dict[str, Any]) -> None:
        """A toggle that did not happen is reported as a failure, never as
        success, and never silently."""
        verb = "enable" if enabled else "disable"
        result["errors"].append(f"dispatch:{lane}:{verb}:{reason}")
        for work_id in work_ids:
            try:
                self.service.store.record_event(
                    work_id, kind="dispatch_toggle_failed",
                    summary=f"auto-dispatch {verb} on {lane} FAILED: {reason}",
                    actor="coordinator")
            except Exception:  # noqa: BLE001 -- the tick error above already says it
                _LOGGER.exception("work coordinator: could not record toggle failure")

    def _try_transition(self, work_id: str, state: str, *, actor: str,
                        reason: str | None = None) -> bool:
        try:
            self.service.store.transition_run(work_id, state, actor=actor, reason=reason)
            return True
        except ws.WorkError:
            # An invalid edge here means another actor moved the run first.
            # That is normal concurrency, not an error worth logging loudly.
            return False

    # -- introspection ---------------------------------------------------------

    def status(self) -> dict[str, Any]:
        age = (time.time() - self._last_tick_at) if self._last_tick_at else None
        return {"enabled": self._config.enabled, "running": self.is_alive(),
                "interval_seconds": self._config.interval_seconds,
                "auto_enable_dispatch": self._config.auto_enable_dispatch,
                "ticks": self._ticks, "last_tick_at": self._last_tick_at,
                "age_seconds": round(age, 1) if age is not None else None,
                "last_error": self._last_error, "last_result": self._last_result}
