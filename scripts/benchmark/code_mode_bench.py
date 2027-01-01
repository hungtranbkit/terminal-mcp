"""Code Mode token/latency benchmark: a repeated read-only check, two ways.

Replays the same "check the agents" workload in-process through the real
``CompactTerminalTools.turn`` (fake panes, no tmux, no network, no writes
outside a temp dir):

* classic -- one MCP call per item every round: list_sessions, inspect per
  session, task_status per task (what the production call mix shows clients
  mostly do);
* batched -- the best existing calls: list_sessions, ONE inspect with
  targets=[...], ONE task_batch_status (3 calls a round, full answers);
* code    -- one ``workflow_run`` per round of a saved workflow holding the
  same operations, passing the previous answer's digests as ``since`` like a
  client would (round 1 is a full answer; later rounds carry only the
  operations whose result changed).

Every call is measured as compact JSON characters of the request arguments
(including Code Mode's ``since`` map, which the model must send back) plus the
response; tokens are estimated as chars / 4 (no tokenizer dependency; the ratio between the two modes is what
matters). Latency is in-process only -- the real saving is mostly the MCP
round trips avoided, reported as `calls`.

Fixture (JSON, kept OUTSIDE the repo when it holds real pane text):
  {"sessions": {"<name>": "<pane text>", ...},
   "tasks": {"<dt_id>": {<task record>}, ...},
   "active": ["<name>", ...]}      # sessions that print one new line per round

Usage: python -m scripts.benchmark.code_mode_bench FIXTURE [--rounds N]
"""
from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from terminal_mcp.code_mode import WorkflowStore
from terminal_mcp.compact_tools import CompactTerminalTools


class _Controller:
    """Active sessions look like production while working: RUNNING, a context
    `resource` block that grows, and a moving list_sessions `activity`."""

    def __init__(self, panes: dict[str, str], active: list[str]) -> None:
        self.panes = panes
        self.active = set(active)
        self.tick = 0

    def terminal_status(self, session: str) -> dict[str, Any]:
        if session not in self.panes:
            return {"error": "SESSION_NOT_FOUND", "session": session}
        busy = session in self.active
        used = 40000 + (1500 * self.tick if busy else 0)
        return {"session": session, "state": "RUNNING" if busy else "IDLE", "reason": "", "exists": True,
                "node_id": "node-a", "cwd": "/work/" + session, "last_activity_s": time.time() % 1000,
                "resource": {"context": {"used_tokens": used, "max_tokens": 200000,
                                         "used_pct": round(100 * used / 200000, 1), "level": "ok"},
                             "git": {"branch": "agent/" + session[:20], "dirty": busy}}}

    def terminal_status_bounded(self, session: str, timeout_seconds: float) -> dict[str, Any]:
        return self.terminal_status(session)

    def terminal_tail(self, session: str, lines: int) -> dict[str, Any]:
        text = "\n".join(self.panes[session].splitlines()[-lines:])
        return {"session": session, "output": text, "lines_requested": lines, "truncated": False}


class _Terminal:
    def __init__(self, controller: _Controller) -> None:
        self.controller = controller

    def terminal_get_binding(self, binding: str) -> dict[str, Any]:
        return {"error": "BINDING_NOT_FOUND", "binding": binding}


class _Tasks:
    def __init__(self, tasks: dict[str, dict[str, Any]]) -> None:
        self.tasks = tasks

    def get(self, task_id: str, refresh: bool = False) -> dict[str, Any]:
        return dict(self.tasks.get(task_id) or {"status": "FAILED", "error": "TASK_NOT_FOUND"})


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))


def run(fixture: dict[str, Any], rounds: int = 10) -> dict[str, Any]:
    panes = dict(fixture["sessions"])
    tasks = fixture.get("tasks", {})
    active = list(fixture.get("active", []))
    controller = _Controller(panes, active)

    def list_sessions(**_: Any) -> dict[str, Any]:
        return {"sessions": [{"name": n, "allowed": True, "attached": False, "windows": 1,
                              "activity": f"2026-12-25T10:{controller.tick if n in active else 0:02d}:00+00:00",
                              "read_allowed": True, "effective_read": True, "node_id": "node-a"}
                             for n in panes]}

    def _batch_status(ids: list[str]) -> dict[str, Any]:
        # The production terminal_task_batch_status 5-field projection.
        return {"tasks": [{"task_id": t, "state": (tasks.get(t) or {}).get("state"),
                           "status": (tasks.get(t) or {}).get("state"),
                           "session": (tasks.get(t) or {}).get("target"), "queue_position": None}
                          for t in ids]}

    def call(**kwargs: Any) -> tuple[int, dict[str, Any]]:
        answer = tools.turn(**kwargs)
        return _size(kwargs) + _size(answer), answer

    with tempfile.TemporaryDirectory() as tmp:
        tools = CompactTerminalTools(_Terminal(controller), controller, run_journal=None,
                                     handlers={"list_sessions": list_sessions,
                                               "task_batch_status": _batch_status})
        tools.direct_tasks = _Tasks(tasks)
        tools.workflows = WorkflowStore(Path(tmp) / "wf.db")
        ops: list[dict[str, Any]] = [{"id": "sessions", "action": "list_sessions"}]
        ops += [{"id": f"pane{i}", "action": "inspect", "target": n} for i, n in enumerate(panes)]
        ops += [{"id": f"task{i}", "action": "task_status", "task_id": t} for i, t in enumerate(tasks)]
        setup_chars = call(action="workflow_save", args={"name": "check", "ops": ops})[0]
        classic = {"chars": [], "calls": 0, "ms": []}
        batched = {"chars": [], "calls": 0, "ms": []}
        code = {"chars": [], "calls": 0, "ms": []}
        since: dict[str, str] = {}
        for r in range(rounds):
            controller.tick = r
            for name in active:
                panes[name] += f"\nstep {r}: build ok"
            started, total = time.perf_counter(), 0
            total += call(action="list_sessions")[0]
            for name in panes:
                total += call(action="inspect", target=name)[0]
            for task_id in tasks:
                total += call(action="task_status", task_id=task_id)[0]
            classic["ms"].append((time.perf_counter() - started) * 1000)
            classic["chars"].append(total)
            classic["calls"] += 1 + len(panes) + len(tasks)
            started = time.perf_counter()
            total = call(action="list_sessions")[0]
            total += call(action="inspect", targets=list(panes))[0]
            total += call(action="task_batch_status", task_ids=list(tasks))[0] if tasks else 0
            batched["ms"].append((time.perf_counter() - started) * 1000)
            batched["chars"].append(total)
            batched["calls"] += 2 + (1 if tasks else 0)
            started = time.perf_counter()
            total, answer = call(action="workflow_run", args={"name": "check", "since": since})
            since = answer.get("digests", {})
            code["ms"].append((time.perf_counter() - started) * 1000)
            code["chars"].append(total + (setup_chars if r == 0 else 0))   # one-time save
            code["calls"] += 2 if r == 0 else 1
    result: dict[str, Any] = {"rounds": rounds, "sessions": len(panes), "tasks": len(tasks),
                              "active_sessions": len(active), "token_estimate": "chars/4"}
    for label, data in (("classic", classic), ("batched", batched), ("code_mode", code)):
        result[label] = {"calls": data["calls"], "chars": sum(data["chars"]),
                         "tokens_est": sum(data["chars"]) // 4,
                         "first_round_chars": data["chars"][0],
                         "later_round_chars_median": statistics.median(data["chars"][1:] or data["chars"]),
                         "in_process_ms_median": round(statistics.median(data["ms"]), 3)}
    for base, data in (("classic", classic), ("batched", batched)):
        saved = 1 - result["code_mode"]["chars"] / max(1, result[base]["chars"])
        result[f"token_saving_vs_{base}_pct"] = round(100 * saved, 1)
        result[f"calls_saving_vs_{base}_pct"] = round(100 * (1 - code["calls"] / max(1, data["calls"])), 1)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("fixture")
    parser.add_argument("--rounds", type=int, default=10)
    ns = parser.parse_args()
    print(json.dumps(run(json.loads(Path(ns.fixture).read_text()), ns.rounds), indent=2))


if __name__ == "__main__":
    main()
