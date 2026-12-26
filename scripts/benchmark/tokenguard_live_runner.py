"""TokenGuard V1 24h production measurement runner (read-only, low overhead).

Each cycle makes ONE read-only Terminal MCP call -- terminal_turn action=batch
with list_sessions, inspect targets=[...] and task_batch_status -- to the
controller's loopback endpoint, turns the answer into an in-memory snapshot
and replays A (per-item), B (batched) and C (adaptive Code Mode) on that
identical snapshot with terminal_mcp.tokenguard_abc, including the
equivalence and blocker gates. It never sends input, creates or deletes
anything, saves no workflow on the server, and calls no model or paid API.

Overhead: 1 call per cycle (default every 15 min -> 96 calls / 24h) plus one
list_sessions call at start. Persisted: one JSON line of NUMBERS per cycle
(no session names, no pane text, no task text), chmod 600, bounded by
duration/interval; a summary JSON + Markdown at the end.

Usage (on the controller host, with the release on PYTHONPATH):
  python -m scripts.benchmark.tokenguard_live_runner --out DIR [--base-url http://127.0.0.1:8766]
      [--prefix zgh-] [--max-sessions 25] [--interval 900] [--duration 86400] [--tasks-db PATH] [--cycles N]
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import statistics
import time
import urllib.request
from pathlib import Path
from typing import Any

from terminal_mcp.tokenguard_abc import ABC, snapshot_from_batch, summarize

MAX_CYCLES = 2000
MIN_INTERVAL_SECONDS = 60.0


class McpClient:
    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.url = base_url.rstrip("/") + "/mcp"
        self.timeout = timeout
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        _, _, headers = self._post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "tokenguard-runner", "version": "1"}}})
        if headers.get("Mcp-Session-Id"):
            self.headers["Mcp-Session-Id"] = headers["Mcp-Session-Id"]
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _post(self, payload: dict[str, Any]) -> tuple[float, bytes, Any]:
        request = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers=self.headers)
        started = time.perf_counter()
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            body = response.read()
            headers = response.headers
        return (time.perf_counter() - started) * 1000.0, body, headers

    def tool(self, name: str, arguments: dict[str, Any]) -> tuple[float, int, dict[str, Any]]:
        ms, body, _ = self._post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})
        return ms, len(body), _tool_result(body)


def _tool_result(body: bytes) -> dict[str, Any]:
    text = body.decode("utf-8", "replace").strip()
    if not text.startswith("{"):                       # SSE: take the last data: line
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        text = data[-1] if data else "{}"
    message = json.loads(text)
    result = message.get("result") or {}
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured.get("result", structured) if set(structured) == {"result"} else structured
    for item in result.get("content") or []:
        if item.get("type") == "text":
            try:
                return json.loads(item["text"])
            except ValueError:
                break
    return {"status": "FAILED", "error": "UNPARSEABLE_TOOL_RESULT"}


def running_task_ids(tasks_db: Path | None, sessions: list[str]) -> list[str]:
    if tasks_db is None or not tasks_db.exists():
        return []
    with sqlite3.connect(f"file:{tasks_db}?mode=ro", uri=True, timeout=5) as conn:
        rows = conn.execute("SELECT task_id, target FROM direct_tasks WHERE state NOT IN "
                            "('DONE','CANCELLED','FAILED','BLOCKED','COMPLETED')").fetchall()
    wanted = set(sessions)
    return [t for t, target in rows if target in wanted or str(target).split("/")[-1] in wanted][:100]


def _write_private(path: Path, text: str, mode: str = "w") -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "a" else os.O_TRUNC), 0o600)
    with os.fdopen(fd, mode) as handle:
        handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8766")
    parser.add_argument("--prefix", default="zgh-")
    parser.add_argument("--max-sessions", type=int, default=25)
    parser.add_argument("--interval", type=float, default=900.0)
    parser.add_argument("--duration", type=float, default=86400.0)
    parser.add_argument("--cycles", type=int, help="stop after N cycles (default: duration/interval)")
    parser.add_argument("--tasks-db", type=Path)
    ns = parser.parse_args(argv)
    if ns.interval < MIN_INTERVAL_SECONDS:
        parser.error(f"--interval must be >= {MIN_INTERVAL_SECONDS:g} seconds (low overhead)")
    cycles = min(MAX_CYCLES, ns.cycles or max(1, int(ns.duration // ns.interval)))
    ns.out.mkdir(parents=True, exist_ok=True)
    os.chmod(ns.out, 0o700)
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(now=True))

    client = McpClient(ns.base_url)
    _, _, listing = client.tool("terminal_turn", {"action": "list_sessions"})
    rows = ((listing.get("result") or {}).get("sessions") or []) if isinstance(listing, dict) else []
    sessions = [r["name"] for r in rows if isinstance(r, dict) and str(r.get("name", "")).startswith(ns.prefix)]
    sessions = sessions[:max(1, min(25, ns.max_sessions))]
    if not sessions:
        _write_private(ns.out / "summary.json", json.dumps({"status": "NO_SESSIONS", "prefix": ns.prefix}))
        return 2
    task_ids = running_task_ids(ns.tasks_db, sessions)
    ops = [{"id": "sessions", "action": "list_sessions"},
           {"id": "panes", "action": "inspect", "targets": sessions}]
    if task_ids:
        ops.append({"id": "tasks", "action": "task_batch_status", "task_ids": task_ids})
    engine = ABC(sessions, task_ids)
    rounds, live_ms, live_bytes, errors = [], [], [], 0
    try:
        for cycle in range(cycles):
            if stop["now"]:
                break
            started = time.monotonic()
            try:
                ms, size, answer = client.tool("terminal_turn", {"action": "batch", "args": {"ops": ops}})
                if answer.get("status") != "OK":
                    raise RuntimeError(str(answer.get("error")))
                result = engine.round(snapshot_from_batch(answer))     # raises unless complete
                live_ms.append(ms)
                live_bytes.append(size)
                rounds.append(result)
                line = {"cycle": cycle, "ts": int(time.time()), "scenario": result["scenario"],
                        "live_call_ms": round(ms, 1), "live_resp_bytes": size,
                        **{m: {"chars": result[m]["chars"], "calls": result[m]["calls"]}
                           for m in ("A_per_item", "B_batched", "C_code_mode")},
                        "gates": result["gates"]}
                _write_private(ns.out / "cycles.jsonl", json.dumps(line) + "\n", mode="a")
            except Exception as exc:  # noqa: BLE001 -- count and continue; never retry in a loop
                errors += 1
                _write_private(ns.out / "cycles.jsonl",
                               json.dumps({"cycle": cycle, "ts": int(time.time()), "error": type(exc).__name__})
                               + "\n", mode="a")
            if cycle + 1 < cycles:
                remaining = ns.interval - (time.monotonic() - started)
                while remaining > 0 and not stop["now"]:
                    time.sleep(min(remaining, 5.0))
                    remaining = ns.interval - (time.monotonic() - started)
    finally:
        engine.close()
    summary = {"status": "OK" if rounds else "NO_DATA", "sessions": len(sessions), "tasks": len(task_ids),
               "cycles_ok": len(rounds), "cycles_failed": errors,
               "live_calls": 1 + len(rounds) + errors,
               "live_call_ms": {"p50": round(statistics.median(live_ms), 1) if live_ms else None,
                                "max": round(max(live_ms), 1) if live_ms else None},
               "live_resp_bytes_median": int(statistics.median(live_bytes)) if live_bytes else None,
               **(summarize(rounds) if rounds else {})}
    _write_private(ns.out / "summary.json", json.dumps(summary, indent=2))
    _write_private(ns.out / "summary.md", to_markdown(summary))
    return 0 if rounds and summary.get("gates") == "PASS" else 1


def to_markdown(summary: dict[str, Any]) -> str:
    lines = ["# TokenGuard 24h A/B/C measurement", "",
             f"Cycles ok {summary.get('cycles_ok')}, failed {summary.get('cycles_failed')}; "
             f"live read calls {summary.get('live_calls')}; gates {summary.get('gates')}.",
             "Tokens: chars/4 estimate of request+response JSON; actual tokens unavailable on this path.", "",
             "| scenario | rounds | A chars | B chars | C chars | C vs A | C vs B | cheapest |",
             "|---|---|---|---|---|---|---|---|"]
    for name, s in (summary.get("scenarios") or {}).items():
        lines.append(f"| {name} | {s['rounds']} | {s['A_per_item']['chars']} | {s['B_batched']['chars']} | "
                     f"{s['C_code_mode']['chars']} | {s['C_saving_vs_A_pct']}% | {s['C_saving_vs_B_pct']}% | "
                     f"{s['cheapest']} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
