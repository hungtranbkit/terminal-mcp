"""TokenGuard V1: payload telemetry, bounded retention, aggregate report,
A/B/C engine gates and the live runner (against a local fake endpoint)."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from terminal_mcp import code_mode as cm
from terminal_mcp import tokenguard, tool_metrics
from terminal_mcp.tokenguard_abc import ABC, run_rounds


# --- telemetry ------------------------------------------------------------------

class _Server:
    def __init__(self):
        self.tool = lambda *a, **k: (lambda fn: fn)


def test_every_tool_call_records_payload_sizes_but_never_the_payload(tmp_path):
    store = tool_metrics.ToolMetricsStore(tmp_path / "m.db")
    server = _Server()
    tool_metrics.instrument(server, store)

    @server.tool()
    def terminal_turn(action, target=None):
        return {"status": "OK", "tail": "Authorization: Bearer [REDACTED] ünïcode"}
    terminal_turn(action="inspect", target="zgh-a")
    with sqlite3.connect(tmp_path / "m.db") as conn:
        row = conn.execute("SELECT tool, action, req_chars, resp_chars, resp_bytes FROM tool_calls").fetchone()
        dump = "\n".join(str(r) for r in conn.iterdump())
    expected = json.dumps({"status": "OK", "tail": "Authorization: Bearer [REDACTED] ünïcode"},
                          ensure_ascii=False, separators=(",", ":"))
    assert row == ("terminal_turn", "inspect", len('{"action":"inspect","target":"zgh-a"}'),
                   len(expected), len(expected.encode()))
    assert "Bearer" not in dump and "ünïcode" not in dump


def test_failed_calls_record_no_response_size_and_still_raise(tmp_path):
    store = tool_metrics.ToolMetricsStore(tmp_path / "m.db")
    server = _Server()
    tool_metrics.instrument(server, store)

    @server.tool()
    def boom():
        raise ValueError("x")
    with pytest.raises(ValueError):
        boom()
    with sqlite3.connect(tmp_path / "m.db") as conn:
        assert conn.execute("SELECT ok, resp_chars FROM tool_calls").fetchone() == (0, None)


def test_existing_db_is_migrated_in_place(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,"
                     " tool TEXT NOT NULL, session TEXT, ok INTEGER NOT NULL, latency_ms REAL)")
        conn.execute("INSERT INTO tool_calls (timestamp, tool, ok) VALUES ('2026-12-01T00:00:00+00:00','t',1)")
    tool_metrics.ToolMetricsStore(path)
    with sqlite3.connect(path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_calls)")}
        assert {"action", "req_chars", "resp_chars", "resp_bytes"} <= cols
        assert conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 1


def test_retention_is_bounded_and_runs_at_most_hourly(tmp_path, monkeypatch):
    store = tool_metrics.ToolMetricsStore(tmp_path / "m.db")
    old = (datetime.now(timezone.utc) - timedelta(days=500)).isoformat()
    with sqlite3.connect(tmp_path / "m.db") as conn:
        conn.execute("INSERT INTO tool_calls (timestamp, tool, ok) VALUES (?, 'old', 1)", (old,))
    store.record("new", None, True, 1.0)
    with sqlite3.connect(tmp_path / "m.db") as conn:
        assert [r[0] for r in conn.execute("SELECT tool FROM tool_calls")] == ["new"]
    with sqlite3.connect(tmp_path / "m.db") as conn:
        conn.execute("INSERT INTO tool_calls (timestamp, tool, ok) VALUES (?, 'old2', 1)", (old,))
    store.record("new2", None, True, 1.0)                    # within the hour: no second prune
    with sqlite3.connect(tmp_path / "m.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM tool_calls WHERE tool='old2'").fetchone()[0] == 1
    monkeypatch.setenv("TERMINAL_MCP_TOOL_METRICS_RETENTION_DAYS", "0")
    assert tool_metrics.retention_days() == 1.0                # clamped, never "delete everything"
    monkeypatch.setenv("TERMINAL_MCP_TOOL_METRICS_RETENTION_DAYS", "bogus")
    assert tool_metrics.retention_days() == tool_metrics.DEFAULT_RETENTION_DAYS


# --- report ---------------------------------------------------------------------

def _seed(path, now):
    store = tool_metrics.ToolMetricsStore(path)
    with sqlite3.connect(path) as conn:
        for day, action, req, resp, ms, ok in ((0, "inspect", 40, 4000, 300, 1), (0, "batch", 200, 800, 900, 1),
                                               (1, "inspect", 40, 4000, 200, 0), (9, "inspect", 40, None, 100, 1)):
            ts = (now - timedelta(days=day, hours=1)).isoformat()
            conn.execute("INSERT INTO tool_calls (timestamp, tool, session, ok, latency_ms, action, req_chars,"
                         " resp_chars, resp_bytes) VALUES (?, 'terminal_turn', 'zgh-secret-name', ?, ?, ?, ?, ?, ?)",
                         (ts, ok, ms, action, req, resp, resp))
    return store


def test_report_aggregates_by_day_week_month_and_labels_estimates(tmp_path):
    now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
    _seed(tmp_path / "m.db", now)
    day = tokenguard.report(db=tmp_path / "m.db", period="day", buckets=7, now=now)
    assert day["actual_tokens"] is None and "estimated" in day["token_estimate"]
    today = [b for b in day["buckets"] if b["bucket"] == "2026-12-26"][0]
    assert today["calls"] == 2 and today["code_mode_calls"] == 1
    assert today["est_tokens"] == (40 + 4000 + 200 + 800) // 4
    assert [b["bucket"] for b in day["buckets"]] == ["2026-12-25", "2026-12-26"]   # day 9 outside 7 buckets
    assert sum(b["errors"] for b in day["buckets"]) == 1
    month = tokenguard.report(db=tmp_path / "m.db", period="month", buckets=1, now=now)
    assert month["buckets"][0]["calls"] == 4 and month["buckets"][0]["measured_calls"] == 3
    week = tokenguard.report(db=tmp_path / "m.db", period="week", buckets=2, now=now)
    assert all(b["bucket"].startswith("2026-W") for b in week["buckets"])
    text = json.dumps([day, week, month]) + tokenguard.to_markdown(day)
    assert "zgh-secret-name" not in text


def test_report_on_a_missing_db_and_bad_period(tmp_path):
    assert tokenguard.report(db=tmp_path / "none.db")["status"] == "NO_DATA"
    with pytest.raises(ValueError):
        tokenguard.report(db=tmp_path / "none.db", period="year")


def test_report_opens_the_db_read_only(tmp_path):
    now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
    _seed(tmp_path / "m.db", now)
    (tmp_path / "m.db").chmod(0o400)
    try:
        assert tokenguard.report(db=tmp_path / "m.db", now=now)["status"] == "OK"
    finally:
        (tmp_path / "m.db").chmod(0o600)


# --- A/B/C engine ---------------------------------------------------------------

NAMES = ["s0", "s1", "s2"]


def _snap(step, blocked=()):
    return {"sessions": {n: {"status": {"state": "WAITING_INPUT" if n in blocked else "IDLE",
                                        "input_required": n in blocked, "reason": ""},
                             "tail": "base\n" + "\n".join(f"step {k}" for k in range(step) if n == "s0")}
                         for n in NAMES},
            "tasks": {"dt_a": {"state": "RUNNING", "target": "s0"}},
            "session_list": [{"name": n} for n in NAMES]}


def test_abc_engine_classifies_scenarios_and_passes_gates():
    out = run_rounds([_snap(0), _snap(0), _snap(1)], NAMES, ["dt_a"])
    assert out["gates"] == "PASS" and set(out["scenarios"]) == {"first", "idle", "partial"}
    idle = out["scenarios"]["idle"]
    assert idle["A_per_item"]["calls"] == 1 + 3 + 1 and idle["B_batched"]["calls"] == 3
    assert idle["C_code_mode"]["calls"] == 1 and idle["C_code_mode"]["chars"] < idle["B_batched"]["chars"]
    assert out["actual_tokens"] is None


def test_blocker_gate_catches_a_router_that_hides_blockers(monkeypatch):
    monkeypatch.setattr(cm, "is_blocker", lambda value: False)      # break the router only
    out = run_rounds([_snap(0, blocked=("s1",)), _snap(0, blocked=("s1",))], NAMES, ["dt_a"])
    assert out["gates"] == "FAIL" and out["gate_failures"] >= 1


def test_equivalence_gate_catches_a_wrong_reconstruction(monkeypatch):
    engine = ABC(NAMES, ["dt_a"])
    try:
        engine.round(_snap(0))
        monkeypatch.setattr(engine, "_carry", lambda answer: None)   # client "forgets" the update
        result = engine.round(_snap(2))
    finally:
        engine.close()
    assert result["gates"]["equivalent_B_C"] is False


# --- live runner against a local fake endpoint ---------------------------------

@pytest.fixture
def fake_mcp():
    engine = ABC(NAMES, [])
    engine.h.snapshot = _snap(0)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(message.get("method"))
            if message.get("method") == "tools/call":
                args = message["params"]["arguments"]
                calls.append(args.get("action"))
                payload = engine.tools.turn(**args)
                body = {"jsonrpc": "2.0", "id": message["id"], "result": {"structuredContent": payload}}
                data = ("event: message\ndata: " + json.dumps(body) + "\n\n").encode()
                ctype = "text/event-stream"
            else:
                data, ctype = json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "result": {}}).encode(), \
                    "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Mcp-Session-Id", "s-1")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", calls, engine
    server.shutdown()
    engine.close()


def test_live_runner_makes_one_read_call_per_cycle_and_persists_numbers_only(fake_mcp, tmp_path, monkeypatch):
    from scripts.benchmark import tokenguard_live_runner as runner
    url, calls, _ = fake_mcp
    monkeypatch.setattr(runner, "MIN_INTERVAL_SECONDS", 0.0)
    code = runner.main(["--out", str(tmp_path / "out"), "--base-url", url, "--prefix", "s",
                        "--interval", "0", "--cycles", "3"])
    assert code == 0
    tool_actions = [c for c in calls if c not in ("initialize", "notifications/initialized", "tools/call")]
    assert tool_actions == ["list_sessions", "batch", "batch", "batch"]
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert summary["cycles_ok"] == 3 and summary["gates"] == "PASS" and summary["live_calls"] == 4
    persisted = (tmp_path / "out" / "cycles.jsonl").read_text() + (tmp_path / "out" / "summary.md").read_text()
    assert "s0" not in persisted.replace('"cycle"', "") and "base" not in persisted
    assert ((tmp_path / "out" / "cycles.jsonl").stat().st_mode & 0o777) == 0o600


def test_live_runner_refuses_a_high_frequency_interval(tmp_path):
    from scripts.benchmark import tokenguard_live_runner as runner
    with pytest.raises(SystemExit):
        runner.main(["--out", str(tmp_path), "--interval", "5"])


# --- review round 1 -------------------------------------------------------------

def test_an_incomplete_live_batch_is_never_a_valid_snapshot():
    from terminal_mcp.tokenguard_abc import IncompleteSnapshot, snapshot_from_batch
    ok = {"status": "OK", "result": {"targets": []}}
    for ops in ([],
                [{"id": "panes", "status": "OK", "result_omitted": True, "error": "BATCH_RESPONSE_CAP"}],
                [{"id": "panes", "status": "SKIPPED", "error": "BATCH_BUDGET_EXCEEDED"}],
                [{"id": "panes", "status": "FAILED", "result": {"status": "FAILED", "error": "X"}}],
                [{"id": "panes", "status": "OK", "unchanged": True}],
                [{"id": "sessions", "status": "OK", "result": ok}, {"id": "panes", "status": "OK"}]):
        with pytest.raises(IncompleteSnapshot):
            snapshot_from_batch({"status": "OK", "ops": ops})
    assert snapshot_from_batch({"status": "OK", "ops": [{"id": "panes", "status": "OK", "result": ok}]}
                               )["sessions"] == {}


def test_a_task_only_change_is_partial_not_idle():
    first = _snap(0)
    task_moved = _snap(0)
    task_moved["tasks"] = {"dt_a": {"state": "WAITING_INPUT", "target": "s0"}}
    out = run_rounds([first, task_moved], NAMES, ["dt_a"])
    assert set(out["scenarios"]) == {"first", "partial"} and out["gates"] == "PASS"


def test_concurrent_migration_tolerates_a_column_added_by_the_other_server(tmp_path):
    path = tmp_path / "race.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,"
                     " tool TEXT NOT NULL, session TEXT, ok INTEGER NOT NULL, latency_ms REAL)")
    store = tool_metrics.ToolMetricsStore.__new__(tool_metrics.ToolMetricsStore)
    store.path = path
    with sqlite3.connect(path) as conn:
        stale = {r[1] for r in conn.execute("PRAGMA table_info(tool_calls)")}
        conn.execute("ALTER TABLE tool_calls ADD COLUMN req_chars INTEGER")      # the other server won
        real_execute = conn.execute

        class Conn:
            def execute(self, sql, *a):
                if sql.startswith("PRAGMA table_info"):
                    return [(0, c) for c in stale]
                return real_execute(sql, *a)
        store._migrate(Conn())
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_calls)")}
    assert {"action", "req_chars", "resp_chars", "resp_bytes"} <= cols
