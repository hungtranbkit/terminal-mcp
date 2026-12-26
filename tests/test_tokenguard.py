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
    import pydantic_core
    # the response is sized as the text the client receives: the SDK's serializer
    expected = pydantic_core.to_json({"status": "OK", "tail": "Authorization: Bearer [REDACTED] ünïcode"},
                                     fallback=str, indent=2).decode()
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
    assert tool_actions == ["list_sessions"] + ["list_sessions", "inspect"] * 3
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert summary["cycles_ok"] == 3 and summary["gates"] == "PASS" and summary["live_calls_per_cycle"] == 2
    persisted = (tmp_path / "out" / "cycles.jsonl").read_text() + (tmp_path / "out" / "summary.md").read_text()
    assert "s0" not in persisted.replace('"cycle"', "") and "base" not in persisted
    assert ((tmp_path / "out" / "cycles.jsonl").stat().st_mode & 0o777) == 0o600


def test_live_runner_refuses_a_high_frequency_interval(tmp_path):
    from scripts.benchmark import tokenguard_live_runner as runner
    with pytest.raises(SystemExit):
        runner.main(["--out", str(tmp_path), "--interval", "5"])


# --- review round 1 -------------------------------------------------------------

def test_incomplete_live_reads_are_never_a_valid_snapshot():
    from terminal_mcp.tokenguard_abc import IncompleteSnapshot, snapshot_from_reads
    ok_list = {"status": "OK", "result": {"sessions": []}}
    ok_inspect = {"status": "OK", "result": {"targets": []}}
    for listing, inspect, tasks in ((ok_list, {"status": "FAILED", "error": "X"}, {}),
                                    ({"status": "FAILED"}, ok_inspect, {}),
                                    (ok_list, {"status": "OK"}, {})):
        with pytest.raises(IncompleteSnapshot):
            snapshot_from_reads(listing, inspect, tasks)


def test_live_rows_keep_node_git_and_supervised_notes_in_the_replay():
    from terminal_mcp.tokenguard_abc import snapshot_from_reads
    row = {"target": "s0", "state": "IDLE", "tail": "t", "node": "node-b", "branch": "main", "dirty": True,
           "supervised_task": {"task_id": "dt_a", "task_state": "WAITING_INPUT"}, "lifecycle": {"state": "x"}}
    snap = snapshot_from_reads({"status": "OK", "result": {"sessions": []}},
                               {"status": "OK", "result": {"targets": [row]}},
                               {"dt_a": {"status": "OK", "result": {"status": "OK", "task": {"state": "RUNNING"}}}})
    item = snap["sessions"]["s0"]
    assert item["status"]["node_id"] == "node-b" and item["status"]["resource"]["git"] == {"branch": "main",
                                                                                            "dirty": True}
    assert item["supervised_task"]["task_state"] == "WAITING_INPUT" and snap["tasks"]["dt_a"]["state"] == "RUNNING"
    engine = ABC(["s0"], ["dt_a"])
    try:
        out = engine.round(snap)
        again = engine.round(snap)
    finally:
        engine.close()
    assert all(out["gates"].values()) and all(again["gates"].values())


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


# --- review round 2 -------------------------------------------------------------

def test_a_blocker_inside_a_supervised_task_note_is_never_hidden():
    row = {"target": "s0", "state": "IDLE", "supervised_task": {"task_id": "dt_a", "task_state": "STUCK_COMPOSER"}}
    assert cm.is_blocker(row)
    assert cm.is_blocker({"status": "OK", "result": {"targets": [{"state": "IDLE"}, row]}})
    assert not cm.is_blocker({"target": "s0", "state": "IDLE",
                              "supervised_task": {"task_id": "dt_a", "task_state": "RUNNING"}})


def test_completeness_gate_fails_when_code_mode_fails(monkeypatch):
    engine = ABC(NAMES, ["dt_a"])
    try:
        engine.round(_snap(0))
        real = engine.tools.turn

        def failing(**kw):
            return {"status": "FAILED", "error": "X"} if kw.get("action") == "workflow_run" else real(**kw)
        monkeypatch.setattr(engine.tools, "turn", failing)
        result = engine.round(_snap(0))
    finally:
        engine.close()
    assert result["gates"]["C_complete"] is False


def test_report_buckets_are_whole_calendar_buckets_with_the_current_one_marked_partial(tmp_path):
    now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
    _seed(tmp_path / "m.db", now)
    one = tokenguard.report(db=tmp_path / "m.db", period="day", buckets=1, now=now)
    assert [(b["bucket"], b["partial"]) for b in one["buckets"]] == [("2026-12-26", True)]
    month = tokenguard.report(db=tmp_path / "m.db", period="month", buckets=1, now=now)
    assert month["from"].startswith("2026-12-01T00:00:00")
    week = tokenguard.report(db=tmp_path / "m.db", period="week", buckets=1, now=now)
    assert week["from"].startswith("2026-12-21T00:00:00")                    # Monday
    assert tokenguard._window_start(datetime(2026, 1, 15, tzinfo=timezone.utc), "month", 3).isoformat(
        ).startswith("2025-11-01")


def test_runner_reinitializes_once_after_a_controller_restart(fake_mcp, tmp_path, monkeypatch):
    import urllib.error
    from scripts.benchmark import tokenguard_live_runner as runner
    url, calls, _ = fake_mcp
    client = runner.McpClient(url)
    real_post = client._post
    state = {"failed": False}

    def post(payload):
        if payload.get("method") == "tools/call" and not state["failed"]:
            state["failed"] = True
            raise urllib.error.HTTPError(url, 404, "Session not found", {}, None)
        return real_post(payload)
    monkeypatch.setattr(client, "_post", post)
    _, _, answer = client.tool("terminal_turn", {"action": "list_sessions"})
    assert answer["status"] == "OK" and calls.count("initialize") == 2


# --- review round 3 -------------------------------------------------------------

@pytest.mark.parametrize("state", ["WAITING_INPUT", "BLOCKED", "FAILED", "STUCK_COMPOSER", "DISPATCH_UNCERTAIN"])
def test_a_blocked_task_status_op_is_never_unchanged(state, tmp_path):
    from tests.test_compact_tools import service
    compact, _, _ = service(tmp_path / "j.db")

    class Tasks:
        def get(self, task_id, refresh=True):
            return {"status": "OK", "task": {"task_id": task_id, "state": state}}
    compact.direct_tasks = Tasks()
    ops = [{"id": "t", "action": "task_status", "task_id": "dt_1"}]
    first = compact.turn(action="batch", args={"ops": ops, "since_etag": None})
    again = compact.turn(action="batch", args={"ops": ops, "since_etag": first["etag"]})
    assert "unchanged" not in again["ops"][0] and state in json.dumps(again["ops"][0]["result"])


def test_request_size_counts_only_arguments_the_client_sent(tmp_path):
    store = tool_metrics.ToolMetricsStore(tmp_path / "m.db")
    server = _Server()
    tool_metrics.instrument(server, store)

    @server.tool()
    def terminal_turn(action, target=None, tail_lines=20, compact=True, args=None):
        return {"status": "OK"}
    # the SDK fills every parameter in
    terminal_turn(action="inspect", target="s", tail_lines=20, compact=True, args=None)
    with sqlite3.connect(tmp_path / "m.db") as conn:
        req = conn.execute("SELECT req_chars FROM tool_calls").fetchone()[0]
    assert req == len('{"action":"inspect","target":"s"}')


def test_the_gate_is_independent_of_the_router_classifier(monkeypatch):
    """Review round 4: a blocker state the router does not know still fails the gate."""
    monkeypatch.setattr(cm, "BLOCKER_STATES", frozenset({"WAITING_INPUT"}))
    snap = _snap(0)
    snap["tasks"] = {"dt_a": {"state": "STUCK_COMPOSER", "target": "s0"}}
    out = run_rounds([snap, snap], NAMES, ["dt_a"])
    assert out["gates"] == "FAIL"


# --- review round 5 -------------------------------------------------------------

@pytest.mark.parametrize("state", ["PAUSED", "WAITING_SESSION", "DELIVERY_UNKNOWN"])
def test_queue_attention_states_are_blockers_for_router_and_gate(state):
    from terminal_mcp.tokenguard_abc import looks_blocked
    answer = {"status": "OK", "result": {"task": {"status": state}}}
    assert cm.is_blocker(answer) and looks_blocked(answer)
    flagged = {"status": "OK", "result": {"task": {"status": "QUEUED", "requires_user_action": True}}}
    assert cm.is_blocker(flagged) and looks_blocked(flagged)


def test_a_task_that_disappears_mid_run_does_not_void_the_cycle():
    from terminal_mcp.tokenguard_abc import snapshot_from_reads
    snap = snapshot_from_reads({"status": "OK", "result": {"sessions": []}},
                               {"status": "OK", "result": {"targets": []}},
                               {"dt_gone": {"status": "FAILED", "error": "UNKNOWN_TASK_ID"}})
    assert snap["tasks"] == {} and snap["tasks_unreadable"] == 1
    out = run_rounds([_snap(0), {**_snap(0), "tasks": {}}], NAMES, ["dt_a"])
    assert out["gates"] == "PASS"                                  # the vanished task is shown in full


# --- review round 6 -------------------------------------------------------------

@pytest.mark.parametrize("answer", [
    {"status": "OK", "result": {"task": {"state": "DONE", "attention_state": "POST_COMPLETION_ADVISORY"}}},
    {"status": "OK", "result": [{"node_id": "n", "status": "degraded"}]},
    {"status": "OK", "result": [{"node_id": "n", "status": "online", "health_state": "AUTH_EXPIRED"}]},
])
def test_attention_and_health_signals_are_blockers_for_router_and_gate(answer):
    from terminal_mcp.tokenguard_abc import looks_blocked
    assert cm.is_blocker(answer) and looks_blocked(answer)


@pytest.mark.parametrize("answer", [
    {"status": "OK", "result": {"task": {"state": "DONE", "attention_state": "NONE"}}},
    {"status": "OK", "result": [{"node_id": "n", "status": "online", "health_state": "EXECUTION_OK"}]},
])
def test_healthy_attention_and_health_are_not_blockers(answer):
    from terminal_mcp.tokenguard_abc import looks_blocked
    assert not cm.is_blocker(answer) and not looks_blocked(answer)


def test_a_transient_task_read_error_voids_the_cycle():
    from terminal_mcp.tokenguard_abc import IncompleteSnapshot, snapshot_from_reads
    ok = ({"status": "OK", "result": {"sessions": []}}, {"status": "OK", "result": {"targets": []}})
    with pytest.raises(IncompleteSnapshot):
        snapshot_from_reads(*ok, {"dt_a": {"status": "FAILED", "error": "UNPARSEABLE_TOOL_RESULT"}})
    nested = snapshot_from_reads(*ok, {"dt_a": {"status": "OK", "result": {"status": "FAILED",
                                                                           "error": "UNKNOWN_TASK_ID"}}})
    assert nested["tasks_unreadable"] == 1


def test_tail_error_survives_the_replay():
    from terminal_mcp.tokenguard_abc import snapshot_from_reads
    snap = snapshot_from_reads({"status": "OK", "result": {"sessions": []}},
                               {"status": "OK", "result": {"targets": [
                                   {"target": "s0", "state": "IDLE", "tail": "", "tail_error": "CAPTURE_FAILED"}]}},
                               {})
    engine = ABC(["s0"], [])
    try:
        engine.round(snap)
        assert "CAPTURE_FAILED" in json.dumps(engine.view.get("panes"))
    finally:
        engine.close()


def test_the_a_b_gate_compares_task_fields():
    engine = ABC(NAMES, ["dt_a"])
    try:
        snap = _snap(0)
        snap["tasks"] = {"dt_a": {"state": "RUNNING", "target": "s0"}}
        r = engine.round(snap)
        assert r["gates"]["equivalent_A_B"]
        engine.h.snapshot["tasks"]["dt_a"]["state"] = "FAILED"   # B/C now differ from what A read
        a_tasks = {"dt_a": {"state": "RUNNING", "target": "s0"}}
        b = engine._call(action="task_batch_status", task_ids=["dt_a"])[1]
        panes = engine._call(action="inspect", targets=NAMES)[1]
        a_rows = {r["target"]: r for r in panes["result"]["targets"]}
        same = {"dt_a": {"state": "FAILED", "target": "s0"}}
        bundle = {"sessions": None, "panes": panes, "tasks": b}
        assert engine._gates(a_rows, same, bundle, {"ops": []})["equivalent_A_B"]
        assert not engine._gates(a_rows, a_tasks, bundle, {"ops": []})["equivalent_A_B"]
    finally:
        engine.close()


def test_delta_cache_bounds_total_digests_and_sweeps_expired():
    now = [0.0]
    cache = cm.DeltaCache(max_entries=100, ttl_seconds=10, clock=lambda: now[0], max_digests=50)
    big = cache.put({f"k{i}": "d" for i in range(60)})
    assert cache.get(big) == {}                                     # oversize: never stored
    tags = [cache.put({f"r{n}k{i}": "d" for i in range(20)}) for n in range(3)]
    assert cache.get(tags[0]) == {} and cache.get(tags[2])          # oldest evicted at 60 > 50
    assert cache._held <= 50
    now[0] = 100.0
    cache.put({"x": "y"})
    assert cache._held == 1                                         # expired entries swept on put


# --- review round 7 -------------------------------------------------------------

def test_replay_keeps_unreachable_nodes_and_unknown_task_errors():
    """Production sends these ops in full every time; the replay must too."""
    from terminal_mcp.tokenguard_abc import snapshot_from_reads
    listing = {"status": "OK", "result": {"sessions": [{"name": n} for n in NAMES],
                                          "unreachable_nodes": [{"node_id": "n2", "status": "offline"}],
                                          "listed_in_seconds": 0.4}}
    inspect = {"status": "OK", "result": {"targets": [{"target": n, "state": "IDLE", "tail": "x"} for n in NAMES]}}
    gone = {"dt_gone": {"status": "OK", "result": {"status": "FAILED", "error": "UNKNOWN_TASK_ID"}}}
    snap = snapshot_from_reads(listing, inspect, gone)
    engine = ABC(NAMES, ["dt_gone"])
    try:
        engine.round(snap)
        idle = engine.round(snap)
        assert idle["scenario"] == "idle" and all(idle["gates"].values())
        assert idle["C_code_mode"]["routes"].get("unchanged", 0) == 1      # only the panes op
        assert "offline" in json.dumps(engine.view["sessions"])
        assert "UNKNOWN_TASK_ID" in json.dumps(engine.view["tasks"])
    finally:
        engine.close()


# --- review round 8 -------------------------------------------------------------

def test_replay_keeps_lifecycle_blockers_in_the_listing_and_is_faithful():
    from terminal_mcp.tokenguard_abc import replay_mismatches, snapshot_from_reads
    engine = ABC(NAMES, [])
    try:
        rows = [{"name": n, "attached": False, "activity": 0} for n in NAMES]
        rows[1]["lifecycle_state"] = "RECOVERY_REQUIRED"
        listing = {"status": "OK", "action": "list_sessions", "result": {"sessions": rows}}
        inspect = {"status": "OK", "result": {"targets": [{"target": n, "state": "IDLE", "tail": "x",
                                                            "tail_truncated": True} for n in NAMES]}}
        snap = snapshot_from_reads(listing, inspect, {})
        engine.round(snap)
        idle = engine.round(snap)
        assert idle["C_code_mode"]["routes"] == {"unchanged": 1, "rows": 0, "full": 1, "fallback": 0}
        assert "RECOVERY_REQUIRED" in json.dumps(engine.last_b["sessions"])
        assert replay_mismatches(engine, engine.last_b["sessions"], engine.last_b["panes"]) == 0
        assert all(r["tail_truncated"] for r in engine.last_b["panes"]["result"]["targets"])
        assert replay_mismatches(engine, {"result": {"sessions": []}}, engine.last_b["panes"]) == 1
    finally:
        engine.close()


# --- review round 9 -------------------------------------------------------------

def test_slow_live_reads_replay_the_batch_budget_and_charge_a_follow_up():
    engine = ABC(NAMES, ["dt_a"])
    try:
        snap = _snap(0)
        snap["tasks"] = {"dt_a": {"state": "RUNNING", "target": "s0"}}
        fast = engine.round(snap)
        assert fast["C_code_mode"]["budget_cut"] == 0
        slow = engine.round(snap, {"list_sessions": 1.5, "inspect": 9.0, "task_batch_status": 0.05})
        assert slow["C_code_mode"]["budget_cut"] == 1                 # tasks skipped, as production would
        assert slow["C_code_mode"]["calls"] == 2 and all(slow["gates"].values())
        assert "dt_a" in json.dumps(engine.view["tasks"])
        again = engine.round(snap, {"list_sessions": 1.5, "inspect": 9.0, "task_batch_status": 0.05})
        assert again["C_code_mode"]["budget_cut"] == 1 and all(again["gates"].values())
        import time as _time
        assert abs(engine.tools.monotonic() - _time.monotonic()) < 5   # real clock restored after C
    finally:
        engine.close()
