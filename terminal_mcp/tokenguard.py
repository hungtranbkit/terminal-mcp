"""TokenGuard V1 report: what MCP tool payloads cost a client model, per day/week/month.

Reads the existing tool-call telemetry (tool_metrics.py, opened read-only) and
prints aggregates only -- no session names, no payload text. Token figures are
ESTIMATES (chars / 4) and labelled as such: the MCP server never sees the
client model's tokenizer or bill, so `actual_tokens` stays null with the
reason, unless a provider ever reports usage on this path.

Usage:
  python -m terminal_mcp.tokenguard report [--period day|week|month] [--buckets N] [--db PATH] [--markdown]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .tool_metrics import default_path

CHARS_PER_TOKEN = 4
TOKEN_ESTIMATE_LABEL = "estimated: chars/4 (not provider-measured)"
ACTUAL_TOKENS_SOURCE = "unavailable: no provider token telemetry on the MCP tool path"
CODE_MODE_ACTIONS = ("batch", "workflow_run")
_PERIOD_DAYS = {"day": 1, "week": 7, "month": 30}


def _bucket(ts: datetime, period: str) -> str:
    if period == "day":
        return ts.strftime("%Y-%m-%d")
    if period == "week":
        year, week, _ = ts.isocalendar()
        return f"{year}-W{week:02d}"
    return ts.strftime("%Y-%m")


def _window_start(now: datetime, period: str, buckets: int) -> datetime:
    """Start of the oldest of `buckets` whole calendar buckets (UTC)."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return day - timedelta(days=buckets - 1)
    if period == "week":
        return day - timedelta(days=day.weekday()) - timedelta(weeks=buckets - 1)
    month_index = day.year * 12 + (day.month - 1) - (buckets - 1)
    return day.replace(year=month_index // 12, month=month_index % 12 + 1, day=1)


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.5))], 1)


def _est(chars: int) -> int:
    return chars // CHARS_PER_TOKEN


def report(*, db: Path | None = None, period: str = "day", buckets: int = 7,
           now: datetime | None = None) -> dict[str, Any]:
    if period not in _PERIOD_DAYS:
        raise ValueError("period must be day, week or month")
    path = Path(db) if db else default_path()
    now = now or datetime.now(timezone.utc)
    start = _window_start(now, period, max(1, buckets))
    current = _bucket(now, period)
    if not path.exists():
        return {"status": "NO_DATA", "db_exists": False}
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_calls)")}
        sized = "resp_chars" in cols
        rows = conn.execute(
            "SELECT timestamp, tool, COALESCE(action, ''), ok, latency_ms"
            + (", req_chars, resp_chars, resp_bytes" if sized else ", NULL, NULL, NULL")
            + " FROM tool_calls WHERE timestamp >= ?", (start.isoformat(),)).fetchall()
    agg: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "calls": 0, "errors": 0, "latency": [], "measured_calls": 0, "req_chars": 0, "resp_chars": 0,
        "resp_bytes": 0, "by_kind": defaultdict(lambda: {"calls": 0, "chars": 0, "measured": 0})})
    for ts, tool, action, ok, latency, req, resp, resp_b in rows:
        try:
            when = datetime.fromisoformat(ts)
        except ValueError:
            continue
        b = agg[_bucket(when, period)]
        b["calls"] += 1
        b["errors"] += 0 if ok else 1
        if latency is not None:
            b["latency"].append(float(latency))
        kind = f"{tool}:{action}" if action else tool
        b["by_kind"][kind]["calls"] += 1
        if resp is not None:
            b["measured_calls"] += 1
            b["req_chars"] += int(req or 0)
            b["resp_chars"] += int(resp)
            b["resp_bytes"] += int(resp_b or 0)
            b["by_kind"][kind]["chars"] += int(req or 0) + int(resp)
            b["by_kind"][kind]["measured"] += 1
    out = []
    for key in sorted(agg):
        b = agg[key]
        chars = b["req_chars"] + b["resp_chars"]
        top = sorted(b["by_kind"].items(), key=lambda kv: (-kv[1]["chars"], -kv[1]["calls"]))[:8]
        code = sum(v["calls"] for k, v in b["by_kind"].items()
                   if k.split(":", 1)[-1] in CODE_MODE_ACTIONS)
        out.append({
            "bucket": key, "partial": key == current, "calls": b["calls"], "errors": b["errors"],
            "latency_ms": {"p50": _pct(b["latency"], 0.5), "p95": _pct(b["latency"], 0.95),
                           "mean": round(statistics.fmean(b["latency"]), 1) if b["latency"] else None},
            "measured_calls": b["measured_calls"],
            "payload": {"req_chars": b["req_chars"], "resp_chars": b["resp_chars"],
                        "resp_bytes": b["resp_bytes"]},
            "est_tokens": _est(chars),
            "est_tokens_per_measured_call": _est(chars // b["measured_calls"]) if b["measured_calls"] else None,
            "code_mode_calls": code,
            "top_by_est_tokens": [{"kind": k, "calls": v["calls"], "est_tokens": _est(v["chars"]),
                                   "est_tokens_per_call": _est(v["chars"] // v["measured"]) if v["measured"]
                                   else None} for k, v in top],
        })
    return {"status": "OK", "period": period, "from": start.isoformat(), "to": now.isoformat(),
            "token_estimate": TOKEN_ESTIMATE_LABEL, "actual_tokens": None,
            "actual_tokens_source": ACTUAL_TOKENS_SOURCE,
            "context_growth": "est_tokens_per_measured_call = what one call adds to the client's "
                              "context; per-conversation totals are not observable server-side",
            "note": "all terminal_turn traffic, including any measurement runner's own reads "
                    "(2-7 calls per 15-minute cycle while it runs)",
            "buckets": out}


def to_markdown(rep: dict[str, Any]) -> str:
    if rep.get("status") != "OK":
        return f"TokenGuard report: {rep.get('status')}\n"
    lines = [f"# TokenGuard report ({rep['period']})", "",
             f"Tokens: {rep['token_estimate']}. Actual tokens: {rep['actual_tokens_source']}.", "",
             "| bucket | calls | errors | p50 ms | p95 ms | measured | est tokens | est tok/call | code mode |",
             "|---|---|---|---|---|---|---|---|---|"]
    for b in rep["buckets"]:
        lines.append(f"| {b['bucket']}{' (partial)' if b['partial'] else ''} | {b['calls']} | {b['errors']} | {b['latency_ms']['p50']} | "
                     f"{b['latency_ms']['p95']} | {b['measured_calls']} | {b['est_tokens']} | "
                     f"{b['est_tokens_per_measured_call']} | {b['code_mode_calls']} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m terminal_mcp.tokenguard")
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report")
    r.add_argument("--period", choices=sorted(_PERIOD_DAYS), default="day")
    r.add_argument("--buckets", type=int, default=7)
    r.add_argument("--db", type=Path)
    r.add_argument("--markdown", action="store_true")
    ns = parser.parse_args(argv)
    rep = report(db=ns.db, period=ns.period, buckets=ns.buckets)
    sys.stdout.write(to_markdown(rep) if ns.markdown else json.dumps(rep, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
