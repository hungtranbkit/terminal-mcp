"""TokenGuard V1 offline A/B/C benchmark on identical snapshots.

Builds a deterministic round plan from a fixture of read-only pane text and
task records -- first, 3 idle, 3 partial (one session prints a line each
round), 3 all-active -- and replays it through terminal_mcp.tokenguard_abc
(A per-item, B batched, C adaptive Code Mode). Prints aggregates only.

Fixture JSON (keep it OUTSIDE the repo when it holds real pane text):
  {"sessions": {"<name>": "<pane text>", ...}, "tasks": {"<task id>": {"state": ..., "target": ...}},
   "blocked": ["<name>", ...]}      # optional: sessions shown as WAITING_INPUT

Usage: python -m scripts.benchmark.tokenguard_abc_bench FIXTURE [--rounds-per-scenario N]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from terminal_mcp.tokenguard_abc import run_rounds


def plan_snapshots(fixture: dict[str, Any], per_scenario: int = 3) -> list[dict[str, Any]]:
    names = list(fixture["sessions"])
    blocked = set(fixture.get("blocked", []))
    plan: list[set[str]] = [set()] + [set()] * per_scenario + [{names[0]}] * per_scenario \
        + [set(names)] * per_scenario
    printed: dict[str, list[str]] = {n: [] for n in names}
    snapshots = []
    for r, active in enumerate(plan):
        for n in active:
            printed[n].append(f"step {r}: build ok")
        snapshots.append({
            "sessions": {n: {"status": {"state": "WAITING_INPUT" if n in blocked else
                                        ("RUNNING" if n in active else "IDLE"),
                                        "input_required": n in blocked, "reason": "", "node_id": "node-a",
                                        "cwd": "/work/" + n,
                                        "resource": {"context": {"used_tokens": 40000 + 1500 * len(printed[n])}}},
                             "tail": "\n".join([fixture["sessions"][n], *printed[n]])} for n in names},
            "tasks": {t: dict(v) for t, v in fixture.get("tasks", {}).items()},
            "session_list": [{"name": n, "attached": False, "windows": 1,
                              "activity": f"2026-12-26T10:{len(printed[n]):02d}:00+00:00"} for n in names],
        })
    return snapshots


def run(fixture: dict[str, Any], per_scenario: int = 3) -> dict[str, Any]:
    names = list(fixture["sessions"])
    return run_rounds(plan_snapshots(fixture, per_scenario), names, list(fixture.get("tasks", {})))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("fixture")
    parser.add_argument("--rounds-per-scenario", type=int, default=3)
    ns = parser.parse_args()
    print(json.dumps(run(json.loads(Path(ns.fixture).read_text()), ns.rounds_per_scenario), indent=2))


if __name__ == "__main__":
    main()
