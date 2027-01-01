"""TokenGuard V1 A/B/C engine: the same read-only check, three ways, on identical snapshots.

A  per-item : list_sessions, one inspect per session, one task_status per task
B  batched  : list_sessions, ONE inspect targets=[...], ONE task_batch_status
C  code mode: ONE workflow_run call (same three reads, saved once -- the
              save is charged to the first round) with the previous answer's
              etag -- adaptive routing (unchanged / changed rows / full)

Every mode runs through the real ``CompactTerminalTools.turn`` against an
in-memory harness that serves one snapshot per round, so all three see the
same data. Per round it measures request+response chars (compact JSON), tool
calls and in-process latency, and checks gates:

* equivalence : A's per-session rows == B's rows; C, reconstructed by carrying
                unchanged ops/rows forward, == B (all under the delta digest)
* blockers    : every session/task B shows as a blocker is present in full in C

Nothing here sends input or touches tmux. Snapshots live in memory only.
"""
from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from .code_mode import WorkflowStore, digest
from .compact_tools import CompactTerminalTools
from .tool_metrics import client_text

CHARS_PER_TOKEN = 4
MODES = ("A_per_item", "B_batched", "C_code_mode")


def _size(value: Any) -> int:
    """Compact JSON chars: the size of request arguments a client sends."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))


def _response_size(value: Any) -> int:
    """Chars of the text the client model receives (the SDK's serializer)."""
    return len(client_text(value))


class _Harness:
    """Fake controller/terminal/task store serving the current snapshot."""

    def __init__(self) -> None:
        self.snapshot: dict[str, Any] = {"sessions": {}, "tasks": {}, "session_list": []}

    # controller
    def terminal_status(self, session: str) -> dict[str, Any]:
        item = self.snapshot["sessions"].get(session)
        if item is None:
            return {"error": "SESSION_NOT_FOUND", "session": session}
        return {"session": session, "exists": True, **item["status"]}

    def terminal_status_bounded(self, session: str, timeout_seconds: float) -> dict[str, Any]:
        return self.terminal_status(session)

    def terminal_tail(self, session: str, lines: int) -> dict[str, Any]:
        item = self.snapshot["sessions"].get(session)
        if item is None:
            return {"error": "SESSION_NOT_FOUND", "session": session}
        if item.get("tail_error"):
            return {"error": item["tail_error"], "session": session}
        text = "\n".join(str(item.get("tail") or "").splitlines()[-lines:])
        return {"session": session, "output": text, "lines_requested": lines,
                "truncated": bool(item.get("tail_truncated"))}

    # terminal
    def terminal_get_binding(self, binding: str) -> dict[str, Any]:
        return {"error": "BINDING_NOT_FOUND", "binding": binding}

    # direct task store
    def get(self, task_id: str, refresh: bool = False) -> dict[str, Any]:
        """Same shape as DirectTaskSupervisor.get."""
        task = self.snapshot["tasks"].get(task_id)
        if task is None:
            return {"status": "FAILED", "error": "UNKNOWN_TASK_ID"}
        return {"status": "OK", "task": dict(task)}

    def annotation(self, target: str) -> dict[str, Any] | None:
        item = self.snapshot["sessions"].get(target) or {}
        return item.get("supervised_task")

    def lifecycle(self, target: str) -> Any:
        item = self.snapshot["sessions"].get(target) or {}
        return item.get("lifecycle")


class ABC:
    def __init__(self, sessions: list[str], task_ids: list[str]) -> None:
        self.sessions = list(sessions)
        self.task_ids = list(task_ids)
        self.h = _Harness()
        self._tmp = tempfile.TemporaryDirectory()
        h = self.h
        self.tools = CompactTerminalTools(h, h, run_journal=None, handlers={
            # Production shapes: the listing keeps unreachable_nodes etc.; an
            # unknown task is answered with its error.
            "list_sessions": lambda **_: {**(h.snapshot.get("listing_extra") or {}),
                                          "sessions": list(h.snapshot["session_list"])},
            "task_batch_status": lambda ids: {"tasks": [
                _projection(t, h.snapshot["tasks"][t]) if t in h.snapshot["tasks"]
                else {"task_id": t, "status": "FAILED", "error": "UNKNOWN_TASK_ID"} for t in ids]},
        })
        self.tools.direct_tasks = h
        self.tools.lifecycle_lookup = h.lifecycle
        self.ops = [{"id": "sessions", "action": "list_sessions"},
                    {"id": "panes", "action": "inspect", "targets": self.sessions}]
        if self.task_ids:
            self.ops.append({"id": "tasks", "action": "task_batch_status", "task_ids": self.task_ids})
        self.tools.workflows = WorkflowStore(Path(self._tmp.name) / "wf.db")
        # Simulated clock for C: each replayed op advances it by that read's
        # live latency, so Code Mode's real batch budget skips what production would.
        self._clock, self._latency = 0.0, {}
        plain_turn = self.tools.turn

        def timed_turn(**kwargs: Any) -> dict[str, Any]:
            answer = plain_turn(**kwargs)
            self._clock += self._latency.get(kwargs.get("action"), 0.0)
            return answer
        self.tools.turn = timed_turn
        self.etag: str | None = None
        self.setup_chars: int | None = None
        self.view: dict[str, Any] = {}       # C's reconstructed op results
        self.previous: dict[str, Any] | None = None

    def close(self) -> None:
        self._tmp.cleanup()

    def _call(self, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        answer = self.tools.turn(**kwargs)
        return _size(kwargs) + _response_size(answer), answer

    def round(self, snapshot: dict[str, Any], latency: dict[str, float] | None = None) -> dict[str, Any]:
        """latency: live seconds per action (list_sessions, inspect,
        task_batch_status) -- replays Code Mode's batch budget; None = instant."""
        self.h.snapshot = snapshot
        out: dict[str, Any] = {"scenario": self._scenario(snapshot)}
        # A
        t0 = time.perf_counter()
        chars, calls, a_rows = 0, 0, {}
        c, _ = self._call(action="list_sessions"); chars += c; calls += 1
        for name in self.sessions:
            c, ans = self._call(action="inspect", target=name); chars += c; calls += 1
            a_rows[name] = (ans.get("result") or {}).get("targets", [None])[0]
        a_tasks = {}
        for task_id in self.task_ids:
            c, ans = self._call(action="task_status", task_id=task_id); chars += c; calls += 1
            a_tasks[task_id] = ((ans.get("result") or {}).get("task") if isinstance(ans, dict) else None)
        out["A_per_item"] = {"chars": chars, "calls": calls, "ms": (time.perf_counter() - t0) * 1000}
        # B
        t0 = time.perf_counter()
        chars, calls = 0, 0
        c, b_sessions = self._call(action="list_sessions"); chars += c; calls += 1
        c, b_inspect = self._call(action="inspect", targets=self.sessions); chars += c; calls += 1
        b_tasks = None
        if self.task_ids:
            c, b_tasks = self._call(action="task_batch_status", task_ids=self.task_ids); chars += c; calls += 1
        out["B_batched"] = {"chars": chars, "calls": calls, "ms": (time.perf_counter() - t0) * 1000}
        # C
        t0 = time.perf_counter()
        calls = 1
        if self.setup_chars is None:
            self.setup_chars, saved = self._call(action="workflow_save", args={"name": "check", "ops": self.ops})
            c = self.setup_chars
            calls += 1
        else:
            c = 0
        real_clock, self.tools.monotonic = self.tools.monotonic, (lambda: self._clock)
        self._latency = dict(latency or {})
        try:
            cc, answer = self._call(action="workflow_run", args={"name": "check", "since_etag": self.etag})
        finally:
            self.tools.monotonic, self._latency = real_clock, {}
        c += cc
        self.etag = answer.get("etag")
        self._carry(answer)
        # An op the budget skipped costs the client a follow-up plain read.
        spec = {op["id"]: op for op in self.ops}
        cut = [op for op in answer.get("ops", []) if op.get("error") == "BATCH_BUDGET_EXCEEDED"]
        for op in cut:
            op_id = op["id"]
            cf, follow = self._call(**{k: v for k, v in spec[op_id].items() if k != "id"})
            c += cf
            calls += 1
            self.view[op_id] = follow
            # what the client now holds for this op: the follow-up's full answer
            op.clear()
            op.update(id=op_id, action=spec[op_id]["action"],
                      status="FAILED" if follow.get("status") == "FAILED" else "OK", result=follow)
        out["C_code_mode"] = {"chars": c, "calls": calls, "ms": (time.perf_counter() - t0) * 1000,
                              "routes": answer.get("routes"), "budget_cut": len(cut)}
        if cut and all(op.get("status") == "OK" for op in answer.get("ops", [])):
            answer = {**answer, "status": "OK"}          # complete after the follow-up reads
        self.last_b = {"sessions": b_sessions, "panes": b_inspect}
        out["gates"] = self._gates(a_rows, a_tasks, {"sessions": b_sessions, "panes": b_inspect, "tasks": b_tasks}, answer)
        self.previous = snapshot
        return out

    def _carry(self, answer: dict[str, Any]) -> None:
        for op in answer.get("ops", []):
            if op.get("unchanged"):
                continue
            result = op.get("result")
            if result is None:
                self.view.pop(op["id"], None)
                continue
            if op.get("route") == "rows":
                key = "targets" if op["action"] == "inspect" else "tasks"
                old = ((self.view.get(op["id"]) or {}).get("result") or {}).get(key) or []
                rows = result["result"][key]
                merged = [old[i] if r.get("unchanged") and i < len(old) else r for i, r in enumerate(rows)]
                result = {**result, "result": {**result["result"], key: merged}}
            self.view[op["id"]] = result

    def _gates(self, a_rows: dict[str, Any], a_tasks: dict[str, Any], b: dict[str, Any],
               c_answer: dict[str, Any]) -> dict[str, bool]:
        b_rows = {r.get("target"): r for r in (b["panes"].get("result") or {}).get("targets", [])}
        equivalent_ab = all(digest(a_rows.get(n)) == digest(b_rows.get(n)) for n in self.sessions)
        # A's full task records, projected to B/C's 5 fields, must agree with B
        # (B and C return that projection: the A-vs-C figure includes it).
        b_tasks = {r.get("task_id"): r for r in ((b.get("tasks") or {}).get("result") or {}).get("tasks", [])}
        equivalent_ab = equivalent_ab and all(
            a_tasks.get(t) is None or digest(_projection(t, a_tasks[t])) == digest(b_tasks.get(t))
            for t in self.task_ids)
        equivalent_bc = all(digest(self.view.get(op_id)) == digest(b[op_id])
                            for op_id in ("sessions", "panes", "tasks") if b.get(op_id) is not None)
        delivered = {op["id"]: op for op in c_answer.get("ops", [])}
        blockers_visible = True
        for op_id, key in (("sessions", None), ("panes", "targets"), ("tasks", "tasks")):
            full = b.get(op_id)
            if full is None:
                continue
            op = delivered.get(op_id) or {}
            if op.get("unchanged") and looks_blocked(full):
                blockers_visible = False
            rows = ((full.get("result") or {}).get(key) or []) if key else []
            sent = ((op.get("result") or {}).get("result") or {}).get(key) or [] if key else []
            for i, row in enumerate(rows):
                if looks_blocked(row) and (op.get("unchanged") or i >= len(sent)
                                           or (isinstance(sent[i], dict) and sent[i].get("unchanged"))):
                    blockers_visible = False
        expected = {op["id"] for op in self.ops}
        complete = (c_answer.get("status") == "OK" and set(delivered) == expected
                    and all(op.get("status") == "OK" and not op.get("result_omitted") for op in delivered.values()))
        return {"equivalent_A_B": equivalent_ab, "equivalent_B_C": equivalent_bc,
                "blockers_visible_C": blockers_visible, "C_complete": complete}

    def _scenario(self, snapshot: dict[str, Any]) -> str:
        """idle: nothing the check reads changed; all_active: every pane
        changed; partial: anything in between (a pane, a task or the session
        list -- digests ignore clock-only fields)."""
        if self.previous is None:
            return "first"
        changed = sum(digest(snapshot["sessions"].get(n)) != digest(self.previous["sessions"].get(n))
                      for n in self.sessions)
        if changed == len(self.sessions):
            return "all_active"
        other = (digest(snapshot.get("tasks")) != digest(self.previous.get("tasks"))
                 or digest(snapshot.get("session_list")) != digest(self.previous.get("session_list"))
                 or digest(snapshot.get("listing_extra")) != digest(self.previous.get("listing_extra")))
        return "partial" if changed or other else "idle"


_GATE_TEXT_KEYS = frozenset({"tail", "output", "last_output", "reason", "next_action", "detail"})
_GATE_PATTERNS = re.compile(
    r'"(waiting_input|waiting_approval|blocked|stuck_composer|dispatch_uncertain|failed|error|'
    r'needs_[a-z_]+|recovery_required|offline|unreachable|paused|waiting_session|delivery_unknown|degraded|post_completion_advisory)"'
    r'|"(input_required|requires_user_action)": true|"(error|tail_error|last_error)": "[^"]|"dispatch_blocker": \{'
    r'|"attention_state": "(?!none")[^"]|"health_state": "(?!execution_ok")[^"]', re.IGNORECASE)


def _without_text(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_text(v) for k, v in value.items() if k not in _GATE_TEXT_KEYS}
    if isinstance(value, list):
        return [_without_text(v) for v in value]
    return value


def looks_blocked(value: Any) -> bool:
    """The GATE's own blocker check -- deliberately independent of
    code_mode.is_blocker (a text scan of the full answer, pane text removed),
    so a state the router misses still fails the gate."""
    return bool(_GATE_PATTERNS.search(json.dumps(_without_text(value), default=str)))


def _projection(task_id: str, task: dict[str, Any] | None) -> dict[str, Any]:
    """The production terminal_task_batch_status 5-field projection."""
    task = task or {}
    state = task.get("state", task.get("status"))
    return {"task_id": task_id, "state": state, "status": state,
            "session": task.get("target", task.get("session")), "queue_position": None}


def summarize(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per scenario; the first round (no history) is its own scenario."""
    by: dict[str, dict[str, Any]] = {}
    for r in rounds:
        s = by.setdefault(r["scenario"], {"rounds": 0, **{m: {"chars": 0, "calls": 0, "ms": 0.0} for m in MODES},
                                          "gate_failures": 0})
        s["rounds"] += 1
        for m in MODES:
            for k in ("chars", "calls", "ms"):
                s[m][k] += r[m][k]
        s["gate_failures"] += sum(1 for ok in r["gates"].values() if not ok)
    for s in by.values():
        for m in MODES:
            s[m]["est_tokens"] = s[m]["chars"] // CHARS_PER_TOKEN
            s[m]["ms"] = round(s[m]["ms"], 2)
        a, b, c = (s[m]["chars"] for m in MODES)
        s["C_saving_vs_A_pct"] = round(100 * (1 - c / a), 1) if a else None
        s["C_saving_vs_B_pct"] = round(100 * (1 - c / b), 1) if b else None
        s["cheapest"] = min(MODES, key=lambda m: s[m]["chars"])
    total_failures = sum(s["gate_failures"] for s in by.values())
    return {"token_estimate": "chars/4 of request args (compact JSON) + the response text the client "
                              "receives (SDK serializer); estimate, not provider-measured",
            "content_note": "A reads full task records (task_status); B and C read the production "
                            "5-field task projection (task_batch_status). Pane rows are identical.",
            "actual_tokens": None, "scenarios": by, "gate_failures": total_failures,
            "gates": "PASS" if total_failures == 0 else "FAIL"}


class IncompleteSnapshot(ValueError):
    """A live read did not answer OK and in full; the cycle must not count."""


#: Inspect-row fields that are not part of the session status payload.
_ROW_ONLY = frozenset({"target", "tail", "tail_truncated", "tail_error", "node", "branch", "dirty",
                       "supervised_task", "lifecycle", "target_type", "session", "error"})


_GONE = frozenset({"UNKNOWN_TASK_ID", "TASK_NOT_FOUND"})


def _unproject(row: Any) -> Any:
    if isinstance(row, dict) and "lifecycle_state" in row and "lifecycle" not in row:
        state = row["lifecycle_state"]
        row = {k: v for k, v in row.items() if k != "lifecycle_state"}
        row["lifecycle"] = {"state": state}
    return row


def replay_mismatches(engine: "ABC", listing: dict[str, Any], inspect: dict[str, Any]) -> int:
    """Fidelity check for the live runner: how many of the replayed B reads
    (list_sessions, inspect) differ from the live answers (clock fields ignored)."""
    replayed = getattr(engine, "last_b", None) or {}
    return sum(digest((replayed.get(key) or {}).get("result")) != digest(live.get("result"))
               for key, live in (("sessions", listing), ("panes", inspect)))


def _errors_of(answer: Any) -> set[str]:
    found: set[str] = set()
    while isinstance(answer, dict):
        if isinstance(answer.get("error"), str):
            found.add(answer["error"])
        answer = answer.get("result")
    return found


def snapshot_from_reads(listing: dict[str, Any], inspect: dict[str, Any],
                        task_answers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Build a harness snapshot from plain live reads: terminal_turn
    list_sessions, ONE inspect targets=[...], and task_status per task id.
    Raises IncompleteSnapshot unless every read answered OK and in full."""
    for name, answer in (("sessions", listing), ("panes", inspect)):
        if not isinstance(answer, dict) or answer.get("status") != "OK" or not isinstance(answer.get("result"), dict):
            raise IncompleteSnapshot(name)
    sessions: dict[str, Any] = {}
    for row in inspect["result"].get("targets") or []:
        if not isinstance(row, dict) or "target" not in row:
            continue
        if "error" in row:
            sessions[row["target"]] = {"status": {"error": row["error"]}, "tail": ""}
            continue
        status = {k: v for k, v in row.items() if k not in _ROW_ONLY}
        if row.get("node") is not None:
            status["node_id"] = row["node"]
        if "branch" in row or "dirty" in row:
            resource = dict(status.get("resource") or {})
            resource.setdefault("git", {"branch": row.get("branch"), "dirty": row.get("dirty")})
            status["resource"] = resource
        sessions[row["target"]] = {"status": status, "tail": row.get("tail") or "",
                                   "tail_error": row.get("tail_error"),
                                   "tail_truncated": row.get("tail_truncated"),
                                   "supervised_task": row.get("supervised_task"),
                                   "lifecycle": row.get("lifecycle")}
    tasks: dict[str, Any] = {}
    unreadable = 0
    for task_id, answer in task_answers.items():
        task = ((answer or {}).get("result") or {}).get("task") if isinstance(answer, dict) else None
        if isinstance(task, dict):
            tasks[task_id] = task
        elif _GONE.intersection(_errors_of(answer)):
            # Purged/unknown: the replay serves the same UNKNOWN_TASK_ID to
            # A, B and C, so the round stays comparable.
            unreadable += 1
        else:
            raise IncompleteSnapshot("tasks")       # transient: the cycle must not count
    return {"sessions": sessions, "tasks": tasks, "tasks_unreadable": unreadable,
            # The listing is already projected; replaying it projects again,
            # so put lifecycle_state back where the projection reads it.
            "session_list": [_unproject(r) for r in listing["result"].get("sessions") or []],
            "listing_extra": {k: v for k, v in listing["result"].items() if k != "sessions"}}


def run_rounds(snapshots: list[dict[str, Any]], sessions: list[str], task_ids: list[str]) -> dict[str, Any]:
    engine = ABC(sessions, task_ids)
    try:
        rounds = [engine.round(s) for s in snapshots]
    finally:
        engine.close()
    return {"rounds": len(rounds), **summarize(rounds)}


__all__ = ["ABC", "IncompleteSnapshot", "run_rounds", "snapshot_from_reads", "summarize", "Path"]
