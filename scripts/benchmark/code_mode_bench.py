"""Code Mode token/latency benchmark: a repeated read-only check, two ways.

Replays the same "check the agents" workload in-process through the real
``CompactTerminalTools.turn`` (fake panes, no tmux, no network, no writes
outside a temp dir):

* classic -- one MCP call per item every round: list_sessions, inspect per
  session, task_status per task (how clients check today);
* code    -- one ``workflow_run`` per round of a saved workflow holding the
  same operations (round 1 is a full answer; later rounds return only the
  operations whose result changed).

Response size is measured as compact JSON characters; tokens are estimated as
chars / 4 (no tokenizer dependency; the ratio between the two modes is what
matters). Latency is in-process only -- the real saving is mostly the MCP
round trips avoided, reported as `calls`.

Fixture (JSON, kept OUTSIDE the repo when it holds real pane text):
  {"sessions": {"<name>": "<pane text>", ...},
   "tasks": {"<dt_id>": {<task record>}, ...},
   "active": ["<name>", ...]}      # sessions that print one new line per round

Usage: python -m scripts.benchmark.code_mode_bench FIXTURE [--rounds N] [--filter-term T ...]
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
    def __init__(self, panes: dict[str, str]) -> None:
        self.panes = panes

    def terminal_status(self, session: str) -> dict[str, Any]:
        if session not in self.panes:
            return {"error": "SESSION_NOT_FOUND", "session": session}
        return {"session": session, "state": "IDLE", "reason": "", "exists": True, "node_id": "node-a",
                "cwd": "/work/" + session, "last_activity_s": time.time() % 1000}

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


def run(fixture: dict[str, Any], rounds: int = 10, filter_terms: list[str] | None = None) -> dict[str, Any]:
    panes = dict(fixture["sessions"])
    tasks = fixture.get("tasks", {})
    active = list(fixture.get("active", []))
    controller = _Controller(panes)

    def list_sessions(**_: Any) -> dict[str, Any]:
        return {"sessions": [{"name": n, "allowed": True, "attached": False, "windows": 1,
                              "read_allowed": True, "effective_read": True, "node_id": "node-a"}
                             for n in panes]}

    with tempfile.TemporaryDirectory() as tmp:
        tools = CompactTerminalTools(_Terminal(controller), controller, run_journal=None,
                                     handlers={"list_sessions": list_sessions})
        tools.direct_tasks = _Tasks(tasks)
        tools.workflows = WorkflowStore(Path(tmp) / "wf.db")
        ops: list[dict[str, Any]] = [{"id": "sessions", "action": "list_sessions"}]
        ops += [{"id": f"pane{i}", "action": "inspect", "target": n,
                 **({"exclude": filter_terms} if filter_terms else {})} for i, n in enumerate(panes)]
        ops += [{"id": f"task{i}", "action": "task_status", "task_id": t} for i, t in enumerate(tasks)]
        tools.turn(action="workflow_save", args={"name": "check", "ops": ops})
        classic = {"chars": [], "calls": 0, "ms": []}
        code = {"chars": [], "calls": 0, "ms": []}
        for r in range(rounds):
            for name in active:
                panes[name] += f"\nstep {r}: build ok"
            started, total = time.perf_counter(), 0
            total += _size(tools.turn(action="list_sessions"))
            for name in panes:
                total += _size(tools.turn(action="inspect", target=name))
            for task_id in tasks:
                total += _size(tools.turn(action="task_status", task_id=task_id))
            classic["ms"].append((time.perf_counter() - started) * 1000)
            classic["chars"].append(total)
            classic["calls"] += 1 + len(panes) + len(tasks)
            started = time.perf_counter()
            answer = tools.turn(action="workflow_run", args={"name": "check"})
            code["ms"].append((time.perf_counter() - started) * 1000)
            code["chars"].append(_size(answer))
            code["calls"] += 1
    result: dict[str, Any] = {"rounds": rounds, "sessions": len(panes), "tasks": len(tasks),
                              "active_sessions": len(active), "token_estimate": "chars/4"}
    for label, data in (("classic", classic), ("code_mode", code)):
        result[label] = {"calls": data["calls"], "chars": sum(data["chars"]),
                         "tokens_est": sum(data["chars"]) // 4,
                         "first_round_chars": data["chars"][0],
                         "later_round_chars_median": statistics.median(data["chars"][1:] or data["chars"]),
                         "in_process_ms_median": round(statistics.median(data["ms"]), 3)}
    saved = 1 - result["code_mode"]["chars"] / max(1, result["classic"]["chars"])
    result["token_saving_pct"] = round(100 * saved, 1)
    result["calls_saving_pct"] = round(100 * (1 - code["calls"] / max(1, classic["calls"])), 1)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("fixture")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--filter-term", action="append", default=None)
    ns = parser.parse_args()
    print(json.dumps(run(json.loads(Path(ns.fixture).read_text()), ns.rounds, ns.filter_term), indent=2))


if __name__ == "__main__":
    main()
