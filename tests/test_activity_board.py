"""/dashboard/activity: classification, store/CLI for Muse lanes, routes.

The board's promise: every source lands in the right one of four columns
(needs_owner / running / waiting / done), a source that cannot be read
becomes a source_errors line instead of a blank page, and a low-privilege
reader never sees prompt text.
"""
from __future__ import annotations

import json
import time

import pytest
from starlette.testclient import TestClient

from terminal_mcp import muse_queue
from terminal_mcp.activity_board import (
    ACTIVITY_HTML,
    COLUMNS,
    MAIN_CHAT_ID,
    build_activity_payload,
)
from terminal_mcp.muse_queue import MuseQueueError, MuseTaskStore
from terminal_mcp.muse_queue_cli import main as cli_main

NOW = 1_800_000_000.0
SECRET_PROMPT = "PROMPT-SECRET-7f3a please refactor billing"


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class FakeMuse:
    def __init__(self, tasks=(), lanes=(), fail_tasks=False, fail_lanes=False):
        self.tasks = list(tasks)
        self.lanes = list(lanes)
        self.fail_tasks = fail_tasks
        self.fail_lanes = fail_lanes

    def list_board_tasks(self, now):
        if self.fail_tasks:
            raise RuntimeError("disk I/O error")
        return self.tasks

    def list_lanes(self, limit=100):
        if self.fail_lanes:
            raise RuntimeError("no such table")
        return self.lanes


def _task(task_id, status, *, updated, heartbeat=None, title=None, prompt=SECRET_PROMPT):
    return {"id": task_id, "status": status, "title": title, "prompt": prompt,
            "updated_at": _iso(updated), "heartbeat_at": _iso(heartbeat) if heartbeat else None,
            "progress_latest": {"ts": _iso(updated), "note": "step note"}}


def _lane(lane_id, status, *, heartbeat, title="lane", blocker=None, next_step=None,
          chat_id=None):
    return {"id": lane_id, "status": status, "title": title, "chat": "chat-1", "stage": "review",
            "blocker": blocker, "next_step": next_step, "detail": "lane detail",
            "heartbeat_at": _iso(heartbeat), "updated_at": _iso(heartbeat),
            "created_at": _iso(heartbeat), "chat_id": chat_id}


def _session(name, state, *, node="dell", last_activity=None, created=None, task=None,
             preview=SECRET_PROMPT, current_task=None, active=None, lines=None):
    return {"key": f"{node}/{name}", "session": name, "qualified": f"{node}/{name}",
            "node_id": node, "node_name": node.upper(),
            "state": state, "reason": f"{state.lower()} reason", "agent": "claude",
            "active": state in ("RUNNING", "WAITING", "ERROR") if active is None else active,
            "last_activity_at": last_activity, "created_at": created, "finished_at": None,
            "activated_at": None, "last_input_preview": preview, "task": task,
            "current_task": current_task, "blocker": None,
            "lines": ["$ make test", "ok"] if lines is None else lines}


def _snapshot(*sessions, errors=()):
    return {"sessions": list(sessions), "source_errors": list(errors), "unreachable_nodes": []}


def _ids(payload, column):
    return [c["ref_id"] for c in payload["columns"][column]]


def _all_cards(payload):
    return [c for col in COLUMNS for c in payload["columns"][col]]


# -- classification -----------------------------------------------------------

def test_muse_task_columns_and_badges():
    tasks = [
        _task("muse_wait_old", "waiting_approval", updated=NOW - 30 * 3600),
        _task("muse_wait_new", "waiting_approval", updated=NOW - 60),
        _task("muse_q", "queued", updated=NOW - 60),
        _task("muse_run_quiet", "running", updated=NOW - 20 * 60, heartbeat=NOW - 20 * 60),
        _task("muse_run", "running", updated=NOW - 60, heartbeat=NOW - 30),
        _task("muse_fail", "failed", updated=NOW - 120),
        _task("muse_done", "done", updated=NOW - 60),
        _task("muse_cancel", "cancelled", updated=NOW - 120),
    ]
    p = build_activity_payload(muse_store=FakeMuse(tasks), live_snapshot=_snapshot(), now=NOW)
    # Waiting longest first.
    assert _ids(p, "needs_owner") == ["muse_wait_old", "muse_fail", "muse_wait_new"]
    assert _ids(p, "waiting") == ["muse_q"]
    assert _ids(p, "running") == ["muse_run", "muse_run_quiet"]  # newest activity first
    assert set(_ids(p, "done")) == {"muse_done", "muse_cancel"}
    cards = {c["ref_id"]: c for c in _all_cards(p)}
    assert "cũ" in cards["muse_wait_old"]["badges"]
    assert "cũ" not in cards["muse_wait_new"]["badges"]
    assert "quiet" in cards["muse_run_quiet"]["badges"]
    assert "quiet" not in cards["muse_run"]["badges"]
    assert p["counts"]["needs_owner"] == 3
    assert p["source_errors"] == []


def test_stale_lane_is_never_running():
    lanes = [
        _lane("fresh", "running", heartbeat=NOW - 60),
        _lane("stale", "running", heartbeat=NOW - 16 * 60),
        _lane("appr", "waiting_approval", heartbeat=NOW - 60, blocker="cần duyệt merge"),
        _lane("blk", "blocked", heartbeat=NOW - 60),
        _lane("fin", "done", heartbeat=NOW - 60),
    ]
    p = build_activity_payload(muse_store=FakeMuse(lanes=lanes), live_snapshot=_snapshot(),
                               now=NOW)
    assert _ids(p, "running") == ["fresh"]
    assert "stale" in _ids(p, "waiting")
    stale = next(c for c in p["columns"]["waiting"] if c["ref_id"] == "stale")
    assert "stale" in stale["badges"]
    assert set(_ids(p, "needs_owner")) == {"appr", "blk"}
    appr = next(c for c in p["columns"]["needs_owner"] if c["ref_id"] == "appr")
    assert appr["blocker"] == "cần duyệt merge"
    assert _ids(p, "done") == ["fin"]


def test_session_states_and_old_idle_grouped_per_node():
    sessions = [
        _session("run", "RUNNING", last_activity=NOW - 5),
        _session("run-quiet", "RUNNING", last_activity=NOW - 30 * 60),
        _session("wait", "WAITING", last_activity=NOW - 60),
        _session("err", "ERROR", last_activity=NOW - 60),
        _session("idle-recent", "IDLE", last_activity=NOW - 10 * 60),
        _session("idle-old-1", "IDLE", last_activity=NOW - 5 * 3600),
        _session("idle-old-2", "DONE", created=NOW - 20 * 3600),
        _session("idle-old-3", "IDLE", node="m910", last_activity=NOW - 9 * 3600),
        _session("off-1", "OFFLINE"),
        _session("off-2", "OFFLINE"),
        _session("nope", "RESTRICTED", node="m910"),
    ]
    p = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(*sessions), now=NOW)
    assert _ids(p, "running") == ["dell/run", "dell/run-quiet"]
    quiet = p["columns"]["running"][1]
    assert "quiet" in quiet["badges"]
    assert set(_ids(p, "needs_owner")) == {"dell/wait", "dell/err"}
    waiting = p["columns"]["waiting"]
    individual = [c for c in waiting if c["kind"] == "session"]
    groups = {c["ref_id"]: c for c in waiting if c["kind"] == "session_group"}
    assert [c["ref_id"] for c in individual] == ["dell/idle-recent"]
    assert set(groups) == {"DELL:IDLE", "M910:IDLE", "DELL:OFFLINE", "M910:RESTRICTED"}
    dell_idle = groups["DELL:IDLE"]
    assert dell_idle["title"] == "2 session idle cũ"
    assert "idle-old-1" in dell_idle["detail"] and "idle-old-2" in dell_idle["detail"]
    assert "5 giờ" in dell_idle["detail"]
    assert [m["session"] for m in dell_idle["members"]] == ["idle-old-1", "idle-old-2"]
    assert groups["DELL:OFFLINE"]["badges"] == ["offline"]
    assert groups["M910:RESTRICTED"]["badges"] == ["restricted"]
    assert groups["DELL:OFFLINE"]["title"] == "2 session mất kết nối"


def test_queue_rows_dedupe_window_and_columns():
    sessions = [_session("worker", "RUNNING", last_activity=NOW - 5,
                         task={"kind": "queue", "id": "q-in-session", "status": "RUNNING",
                               "title": "queue title", "summary": SECRET_PROMPT})]
    rows = [
        {"id": "q-in-session", "status": "RUNNING", "title": "dup", "prompt": "x",
         "updated_at": _iso(NOW - 60)},
        {"id": "q-queued", "status": "QUEUED", "title": "a", "prompt": "x",
         "updated_at": _iso(NOW - 60)},
        {"id": "q-pending", "status": "PENDING", "title": "b", "prompt": "x",
         "updated_at": _iso(NOW - 60)},
        {"id": "q-blocked", "status": "BLOCKED", "title": "c", "prompt": "x",
         "last_error": "needs login", "updated_at": _iso(NOW - 60)},
        {"id": "q-failed", "status": "FAILED", "title": "d", "prompt": "x",
         "updated_at": _iso(NOW - 60)},
        {"id": "q-done", "status": "COMPLETED", "title": "e", "prompt": "x",
         "updated_at": _iso(NOW - 60)},
        {"id": "q-ancient", "status": "QUEUED", "title": "f", "prompt": "x",
         "updated_at": _iso(NOW - 72 * 3600)},
    ]
    p = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(*sessions),
                               queue_rows=rows, now=NOW)
    every = [c["ref_id"] for c in _all_cards(p)]
    assert "q-in-session" not in every          # deduped against the session card
    assert "q-ancient" not in every             # outside the 48h window
    assert set(_ids(p, "waiting")) == {"q-queued", "q-pending"}
    assert set(_ids(p, "needs_owner")) == {"q-blocked", "q-failed"}
    assert _ids(p, "done") == ["q-done"]
    assert _ids(p, "running") == ["dell/worker"]


def test_unreadable_sources_become_source_errors_and_board_survives():
    tasks = [_task("muse_x", "queued", updated=NOW - 60)]
    lanes = [_lane("l1", "running", heartbeat=NOW - 60)]
    p = build_activity_payload(
        muse_store=FakeMuse(tasks, lanes, fail_tasks=True),
        live_snapshot=_snapshot(_session("run", "RUNNING", last_activity=NOW - 5)),
        queue_rows=None, queue_error="OperationalError: database is locked", now=NOW)
    errs = p["source_errors"]
    assert any(e.startswith("muse_tasks: không đọc được (") and "disk I/O error" in e for e in errs)
    assert "queue: không đọc được (OperationalError: database is locked)" in errs
    # Everything that WAS readable is still on the board.
    assert set(_ids(p, "running")) == {"l1", "dell/run"}

    p2 = build_activity_payload(muse_store=FakeMuse(tasks, fail_lanes=True),
                                live_snapshot=None, now=NOW)
    assert _ids(p2, "waiting") == ["muse_x"]
    assert any(e.startswith("muse_lanes: không đọc được") for e in p2["source_errors"])
    assert any(e.startswith("live_sessions:") for e in p2["source_errors"])


def test_live_monitor_source_errors_are_forwarded():
    p = build_activity_payload(muse_store=FakeMuse(),
                               live_snapshot=_snapshot(errors=["audit: boom"]), now=NOW)
    assert any("audit: boom" in e for e in p["source_errors"])


def test_without_previews_no_card_leaks_the_prompt():
    tasks = [_task("muse_a", "waiting_approval", updated=NOW - 60),
             _task("muse_b", "running", updated=NOW - 60, heartbeat=NOW - 60)]
    sessions = [_session("s1", "RUNNING", last_activity=NOW - 5,
                         task={"kind": "supervised", "id": "dt-1", "status": "RUNNING",
                               "title": SECRET_PROMPT, "summary": SECRET_PROMPT}),
                _session("s2", "WAITING", last_activity=NOW - 5,
                         current_task={"summary": None, "summary_withheld": True,
                                       "task_id": None}),
                _session("old", "IDLE", last_activity=NOW - 9 * 3600)]
    rows = [{"id": "q1", "status": "QUEUED", "title": None, "prompt": SECRET_PROMPT,
             "updated_at": _iso(NOW - 60)}]
    for previews in (True, False):
        p = build_activity_payload(muse_store=FakeMuse(tasks), live_snapshot=_snapshot(*sessions),
                                   queue_rows=rows, now=NOW, include_previews=previews)
        blob = json.dumps(p, ensure_ascii=False)
        if previews:
            assert SECRET_PROMPT in blob     # operator sees it
            assert any(c["detail"] for c in _all_cards(p))
        else:
            assert "PROMPT-SECRET-7f3a" not in blob
            for card in _all_cards(p):
                assert card["summary"] is None
                assert card["detail"] is None
                assert card["title"]           # still has a title/status
                assert card["status_label"]
            # The idle group still lists names (no prompt) via members.
            group = next(c for c in p["columns"]["waiting"] if c["kind"] == "session_group")
            assert group["members"][0]["session"] == "old"


SCREEN_SECRET = "SCREEN-SECRET-91c output line"


def test_session_card_latest_output_filters_noise_and_keeps_last_three():
    lines = ["first real line", "", "   ", "\x1b[32mcolored ok\x1b[0m",
             "╭──────────────────────╮", "│ framed text here     │",
             "╰──────────────────────╯", "⠋", "✻ ", "> ", "──────", "…",
             "second-to-last", "x" * 500, "   ", "⠙"]
    p = build_activity_payload(
        muse_store=FakeMuse(),
        live_snapshot=_snapshot(_session("run", "RUNNING", last_activity=NOW - 5, lines=lines)),
        now=NOW)
    card = p["columns"]["running"][0]
    out = card["latest_output"]
    assert len(out) == 3
    assert out[0] == "framed text here"
    assert out[1] == "second-to-last"
    assert out[2].startswith("xxx") and out[2].endswith("…") and len(out[2]) <= 240
    # ANSI stripped from a kept line
    p2 = build_activity_payload(
        muse_store=FakeMuse(),
        live_snapshot=_snapshot(_session("r", "RUNNING", last_activity=NOW - 5,
                                         lines=["\x1b[32mcolored ok\x1b[0m", "⠋"])), now=NOW)
    assert p2["columns"]["running"][0]["latest_output"] == ["colored ok"]
    # A screen of nothing but noise -> no block at all (None, not []).
    p3 = build_activity_payload(
        muse_store=FakeMuse(),
        live_snapshot=_snapshot(_session("r", "RUNNING", last_activity=NOW - 5,
                                         lines=["", "╭───╮", "╰───╯", "⠋"])), now=NOW)
    assert p3["columns"]["running"][0]["latest_output"] is None


def test_session_card_open_url_matches_live_page_link():
    from terminal_mcp.activity_board import session_open_url

    p = build_activity_payload(
        muse_store=FakeMuse(),
        live_snapshot=_snapshot(_session("wait", "WAITING", node="m910", last_activity=NOW - 5)),
        now=NOW)
    card = p["columns"]["needs_owner"][0]
    # encodeURIComponent("m910/wait") == "m910%2Fwait"
    assert card["open_url"] == "/dashboard#m910%2Fwait"
    # local session: qualified is the bare name
    assert session_open_url({"qualified": "muse", "session": "muse"}) == "/dashboard#muse"
    assert session_open_url({"qualified": None, "session": "a b&c"}) == "/dashboard#a%20b%26c"
    assert session_open_url({}) is None


def test_session_group_stays_compact_without_output():
    sessions = [_session(f"idle-{i}", "IDLE", last_activity=NOW - 9 * 3600,
                         lines=[SCREEN_SECRET]) for i in range(5)]
    p = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(*sessions), now=NOW)
    groups = [c for c in p["columns"]["waiting"] if c["kind"] == "session_group"]
    assert len(groups) == 1 and len(p["columns"]["waiting"]) == 1
    assert "latest_output" not in groups[0]
    assert SCREEN_SECRET not in json.dumps(p)


def test_without_previews_no_latest_output():
    s = _session("run", "RUNNING", last_activity=NOW - 5, lines=[SCREEN_SECRET])
    on = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(s), now=NOW)
    assert on["columns"]["running"][0]["latest_output"] == [SCREEN_SECRET]
    off = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(s), now=NOW,
                                 include_previews=False)
    card = off["columns"]["running"][0]
    assert card["latest_output"] is None
    assert "SCREEN-SECRET-91c" not in json.dumps(off)
    # open_url kept: it carries only the session name the card already shows.
    assert card["open_url"] == "/dashboard#dell%2Frun"
    assert card["session"] == "run"


def test_html_renders_session_output_and_open_link():
    assert "Output mới nhất" in ACTIVITY_HTML
    assert "↗ Mở màn hình session" in ACTIVITY_HTML
    assert "latest_output" in ACTIVITY_HTML and "open_url" in ACTIVITY_HTML
    assert "text-overflow:ellipsis" in ACTIVITY_HTML


def test_html_renders_without_innerhtml_and_polls():
    assert "innerHTML" not in ACTIVITY_HTML
    assert "/dashboard/api/activity" in ACTIVITY_HTML
    assert "12000" in ACTIVITY_HTML
    for label in ("Cần anh chốt", "Đang chạy", "Đang chờ", "Xong gần đây", "Không có việc nào",
                  "cập nhật lúc"):
        assert label in ACTIVITY_HTML
    assert "@media (max-width:640px)" in ACTIVITY_HTML


# -- phần C: Đang chờ only shows real waiting --------------------------------

def test_old_sessions_hidden_behind_one_count_line():
    sessions = [
        _session("old-idle-1", "IDLE", last_activity=NOW - 30 * 3600),
        _session("old-idle-2", "DONE", created=NOW - 3 * 86400),
        _session("old-idle-3", "IDLE", node="m910", last_activity=NOW - 5 * 86400),
        _session("old-off", "OFFLINE", last_activity=NOW - 26 * 3600),
        _session("old-nope", "RESTRICTED", node="m910", created=NOW - 40 * 3600),
        # newer than 24h: current behaviour (grouped per machine / own card)
        _session("mid-idle", "IDLE", last_activity=NOW - 5 * 3600),
        _session("new-off", "OFFLINE", last_activity=NOW - 2 * 3600),
        _session("fresh-idle", "IDLE", last_activity=NOW - 10 * 60),
        # no timestamp at all: cannot be proven old -> stays grouped
        _session("ageless-off", "OFFLINE", node="m910"),
        # an active idle session keeps its own card whatever its age
        _session("old-but-active", "IDLE", last_activity=NOW - 30 * 3600, active=True),
        # real waiting: input wanted
        _session("wants-input", "WAITING", last_activity=NOW - 40 * 3600),
    ]
    p = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(*sessions), now=NOW)
    every = json.dumps(p["columns"])
    for gone in ("old-idle-1", "old-idle-2", "old-idle-3", "old-off", "old-nope"):
        assert gone not in every
    waiting = {c["ref_id"]: c for c in p["columns"]["waiting"]}
    assert set(waiting) == {"dell/fresh-idle", "dell/old-but-active", "DELL:IDLE",
                            "DELL:OFFLINE", "M910:OFFLINE"}
    assert [m["session"] for m in waiting["DELL:IDLE"]["members"]] == ["mid-idle"]
    assert [m["session"] for m in waiting["DELL:OFFLINE"]["members"]] == ["new-off"]
    assert [m["session"] for m in waiting["M910:OFFLINE"]["members"]] == ["ageless-off"]
    assert p["counts"]["waiting"] == 5

    hs = p["hidden_sessions"]
    assert hs["count"] == 5
    assert hs["link"] == "/dashboard/live"
    assert hs["older_than_seconds"] == 24 * 3600
    assert {(r["machine"], r["state"]): r["count"] for r in hs["by_machine"]} == {
        ("DELL", "IDLE"): 2, ("DELL", "OFFLINE"): 1, ("M910", "IDLE"): 1,
        ("M910", "RESTRICTED"): 1}
    assert hs["text"] == ("5 session cũ (3 idle, 1 mất kết nối, 1 không có quyền đọc) "
                          "trên DELL, M910 — xem trang Live")

    # The WAITING session is still on the board, however old, with its reason.
    wants = next(c for c in p["columns"]["needs_owner"] if c["ref_id"] == "dell/wants-input")
    assert wants["wait_reason"] == "Session chờ nhập"


def test_hidden_line_single_state_and_none_when_nothing_hidden():
    sessions = [_session(f"i{n}", "IDLE", node=node, last_activity=NOW - 2 * 86400)
                for n, node in enumerate(["dell"] * 9 + ["m910"] * 3)]
    p = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(*sessions), now=NOW)
    assert p["columns"]["waiting"] == []
    assert p["hidden_sessions"]["text"] == "12 session idle cũ trên DELL, M910 — xem trang Live"
    empty = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(), now=NOW)
    assert empty["hidden_sessions"]["count"] == 0 and empty["hidden_sessions"]["text"] is None
    # Low-tier reader: same counts (machine names only, no session content).
    low = build_activity_payload(muse_store=FakeMuse(), live_snapshot=_snapshot(*sessions),
                                 now=NOW, include_previews=False)
    assert low["hidden_sessions"]["count"] == 12


def test_old_lanes_leave_the_board_recent_ones_stay():
    lanes = [
        _lane("done-new", "done", heartbeat=NOW - 47 * 3600),
        _lane("done-old", "done", heartbeat=NOW - 49 * 3600),
        _lane("stale-new", "running", heartbeat=NOW - 32 * 60),
        _lane("stale-old", "running", heartbeat=NOW - 50 * 3600),
        _lane("blk-old", "blocked", heartbeat=NOW - 72 * 3600),  # needs owner: kept
    ]
    p = build_activity_payload(muse_store=FakeMuse(lanes=lanes), live_snapshot=_snapshot(),
                               now=NOW)
    assert _ids(p, "done") == ["done-new"]
    assert _ids(p, "waiting") == ["stale-new"]
    assert _ids(p, "needs_owner") == ["blk-old"]
    assert "done-old" not in json.dumps(p) and "stale-old" not in json.dumps(p)
    assert p["columns"]["waiting"][0]["wait_reason"] == "Lane im 32 phút"


def test_queued_task_still_waiting_with_reason():
    tasks = [_task("muse_q", "queued", updated=NOW - 3 * 3600)]
    rows = [{"id": "q-queued", "status": "QUEUED", "title": "a", "prompt": "x",
             "updated_at": _iso(NOW - 60)}]
    p = build_activity_payload(muse_store=FakeMuse(tasks), live_snapshot=_snapshot(),
                               queue_rows=rows, now=NOW)
    cards = {c["ref_id"]: c for c in p["columns"]["waiting"]}
    assert set(cards) == {"muse_q", "q-queued"}
    assert cards["muse_q"]["wait_reason"] == "Chờ Muse nhận"
    assert cards["q-queued"]["wait_reason"]


def test_html_shows_wait_reason_and_hidden_line():
    assert "c.wait_reason" in ACTIVITY_HTML
    assert 'id="act-hidden"' in ACTIVITY_HTML
    assert "hidden_sessions" in ACTIVITY_HTML
    assert '"/dashboard/live"' in ACTIVITY_HTML


def test_lane_card_chat_url():
    uid = "3f2a9c1e-5b7d-4e8f-9a01-23456789abcd"
    lanes = [
        _lane("thread", "running", heartbeat=NOW - 60, chat_id=uid),
        _lane("upper", "running", heartbeat=NOW - 60, chat_id=uid.upper()),
        _lane("main", "running", heartbeat=NOW - 60, chat_id="main"),
        _lane("mainid", "running", heartbeat=NOW - 60, chat_id=MAIN_CHAT_ID),
        _lane("none", "running", heartbeat=NOW - 60),
        _lane("empty", "running", heartbeat=NOW - 60, chat_id=""),
        # hand-edited DB junk: never becomes a link
        _lane("url", "running", heartbeat=NOW - 60, chat_id="https://evil.example"),
        _lane("js", "running", heartbeat=NOW - 60, chat_id="javascript:alert(1)"),
        _lane("pre", "running", heartbeat=NOW - 60, chat_id="hatch://thread/" + uid),
        _lane("num", "blocked", heartbeat=NOW - 60, chat_id=42),
    ]
    p = build_activity_payload(muse_store=FakeMuse(lanes=lanes), live_snapshot=_snapshot(),
                               now=NOW)
    cards = {c["ref_id"]: c for col in p["columns"].values() for c in col
             if c["kind"] == "muse_lane"}
    assert cards["thread"]["chat_url"] == "hatch://thread/" + uid
    assert cards["upper"]["chat_url"] == "hatch://thread/" + uid
    assert cards["main"]["chat_url"] == "hatch://chat"
    assert cards["mainid"]["chat_url"] == "hatch://chat"
    for key in ("none", "empty", "url", "js", "pre", "num"):
        assert cards[key]["chat_url"] is None, key
    # Low-privilege readers still get the link (it carries no prompt text).
    low = build_activity_payload(muse_store=FakeMuse(lanes=lanes), live_snapshot=_snapshot(),
                                 now=NOW, include_previews=False)
    low_cards = {c["ref_id"]: c for col in low["columns"].values() for c in col
                 if c["kind"] == "muse_lane"}
    assert low_cards["thread"]["chat_url"] == "hatch://thread/" + uid


def test_lane_chat_button_in_html():
    assert "↗ Mở chat Muse" in ACTIVITY_HTML
    assert 'u === "hatch://chat"' in ACTIVITY_HTML
    assert 'u.indexOf("hatch://thread/") === 0' in ACTIVITY_HTML
    assert 'c.kind === "muse_lane"' in ACTIVITY_HTML


def test_store_lane_chat_id_reaches_board_card(store):
    uid = "3f2a9c1e-5b7d-4e8f-9a01-23456789abcd"
    store.upsert_lane("l1", title="t", chat_id=uid)
    p = build_activity_payload(muse_store=store, live_snapshot=_snapshot(), now=time.time())
    card = p["columns"]["running"][0]
    assert card["ref_id"] == "l1" and card["chat_url"] == "hatch://thread/" + uid


# -- store / CLI --------------------------------------------------------------

@pytest.fixture()
def store(tmp_path):
    return MuseTaskStore(tmp_path / "muse_tasks.db")


def test_upsert_lane_create_update_keeps_created_at(store, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(muse_queue, "_now", lambda: clock[0])
    lane = store.upsert_lane("pr-210", title="SpecGuard", chat="c1", stage="review",
                             blocker="chờ CI", next_step="merge", detail="d")
    assert lane["status"] == "running"
    assert lane["created_at"] == lane["heartbeat_at"] == _iso(NOW)
    clock[0] = NOW + 120
    lane2 = store.upsert_lane("pr-210", status="waiting_approval", stage="deploy",
                              blocker="", next_step=None)
    assert lane2["created_at"] == _iso(NOW)
    assert lane2["heartbeat_at"] == lane2["updated_at"] == _iso(NOW + 120)
    assert lane2["title"] == "SpecGuard" and lane2["chat"] == "c1"   # None keeps
    assert lane2["stage"] == "deploy"
    assert lane2["blocker"] is None                                  # "" clears
    assert lane2["next_step"] == "merge"                             # None keeps
    assert lane2["status"] == "waiting_approval"
    clock[0] = NOW + 240
    store.upsert_lane("other")
    assert [l["id"] for l in store.list_lanes()] == ["other", "pr-210"]
    assert len(store.list_lanes(limit=1)) == 1


def test_upsert_lane_validation(store):
    for bad in ("queued", "RUNNING", "", None):
        with pytest.raises(MuseQueueError) as exc:
            store.upsert_lane("x", status=bad)
        assert exc.value.code == "INVALID_ARGUMENT"
    with pytest.raises(MuseQueueError):
        store.upsert_lane("")
    with pytest.raises(MuseQueueError):
        store.upsert_lane("x", title="t" * 301)
    with pytest.raises(MuseQueueError):
        store.upsert_lane("x", detail="d" * 5001)
    assert store.list_lanes() == []


def test_lanes_table_is_additive_on_an_old_db(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE muse_tasks (id TEXT PRIMARY KEY, created_at REAL NOT NULL,"
                 " updated_at REAL NOT NULL, source TEXT NOT NULL DEFAULT 'chatgpt', title TEXT,"
                 " prompt TEXT NOT NULL, context TEXT, acceptance TEXT, limits TEXT,"
                 " status TEXT NOT NULL DEFAULT 'queued', claimed_at REAL, heartbeat_at REAL,"
                 " attempts INTEGER NOT NULL DEFAULT 0, result_md TEXT, error TEXT,"
                 " approval_note TEXT, idempotency_key TEXT)")
    conn.execute("INSERT INTO muse_tasks (id, created_at, updated_at, prompt) "
                 "VALUES ('muse_old', 1, 1, 'p')")
    conn.commit()
    conn.close()
    store = MuseTaskStore(db)
    assert store.get("muse_old")["prompt"] == "p"
    store.upsert_lane("l")
    assert store.list_lanes()[0]["id"] == "l"


def test_list_board_tasks_48h_window(store, monkeypatch):
    clock = [NOW - 72 * 3600]
    monkeypatch.setattr(muse_queue, "_now", lambda: clock[0])
    old_done = store.submit("old done")
    store.claim_next()
    store.set_status(old_done["id"], "done", result_md="r")
    old_open = store.submit("old but still waiting")
    store.claim_next()
    store.set_status(old_open["id"], "waiting_approval")
    old_queued = store.submit("old queued")
    clock[0] = NOW - 3600
    new_cancel = store.submit("recent cancel")
    store.cancel(new_cancel["id"])          # terminal, but inside the window
    clock[0] = NOW
    ids = {t["id"] for t in store.list_board_tasks(NOW)}
    assert ids == {old_open["id"], old_queued["id"], new_cancel["id"]}
    task = next(t for t in store.list_board_tasks(NOW) if t["id"] == new_cancel["id"])
    assert task["progress_latest"]["note"] == "cancelled"
    assert {t["id"] for t in store.list_board_tasks(NOW, done_window_seconds=100 * 3600)} \
        == ids | {old_done["id"]}


def test_cli_lane_upsert_and_list(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    assert cli_main(["--db", db, "lane-upsert", "--id", "lane-a", "--status", "running",
                     "--title", "Board", "--chat", "muse-main", "--stage", "code",
                     "--next-step", "write tests"]) == 0
    lane = json.loads(capsys.readouterr().out)["lane"]
    assert lane["id"] == "lane-a" and lane["next_step"] == "write tests"
    assert cli_main(["--db", db, "lane-upsert", "--id", "lane-a", "--status", "blocked",
                     "--blocker", "chờ anh"]) == 0
    capsys.readouterr()
    assert cli_main(["--db", db, "lane-list", "--limit", "5"]) == 0
    lanes = json.loads(capsys.readouterr().out)["lanes"]
    assert len(lanes) == 1
    assert lanes[0]["status"] == "blocked" and lanes[0]["blocker"] == "chờ anh"
    assert lanes[0]["title"] == "Board"
    assert cli_main(["--db", db, "lane-upsert", "--id", "lane-a", "--status", "bogus"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "INVALID_ARGUMENT"


# -- routes -------------------------------------------------------------------

def _server(tmp_path, monkeypatch, *, access: bool = False, mutations: bool = True):
    from terminal_mcp.audit import AuditStore
    from terminal_mcp.config import (AppConfig, DashboardConfig, InputPolicyConfig,
                                     PermissionsConfig)
    from terminal_mcp.core import TerminalService
    from terminal_mcp.dashboard import register_dashboard
    from terminal_mcp.grants import SessionGrantStore
    from terminal_mcp.mcp_app import build_mcp

    monkeypatch.setenv("TERMINAL_MCP_MUSE_DB", str(tmp_path / "muse_tasks.db"))
    dashboard = DashboardConfig(cloudflare_access_team_domain="test-team.cloudflareaccess.com",
                                cloudflare_access_audience="test-aud",
                                mutations_enabled=mutations) if access \
        else DashboardConfig(mutations_enabled=mutations)
    config = AppConfig(PermissionsConfig(True, True), ("test-*",), 50, 20,
                       InputPolicyConfig(allowed_session_patterns=("test-*",)),
                       dashboard=dashboard)
    service = TerminalService(config, audit=AuditStore(tmp_path / "audit.db"),
                              grants=SessionGrantStore(tmp_path / "grants.db"))
    server = build_mcp(service)
    register_dashboard(server, service)
    return server


def test_routes_are_read_guarded_when_access_is_configured(tmp_path, monkeypatch):
    MuseTaskStore(tmp_path / "muse_tasks.db").submit(SECRET_PROMPT, title="t")
    server = _server(tmp_path, monkeypatch, access=True)
    client = TestClient(server.streamable_http_app())
    for path in ("/dashboard/activity", "/dashboard/api/activity"):
        response = client.get(path)
        assert response.status_code == 403, path
        assert response.json()["error"] == "CLOUDFLARE_ACCESS_VERIFICATION_FAILED"
        assert "PROMPT-SECRET-7f3a" not in response.text


def test_page_and_api_when_auth_is_off(tmp_path, monkeypatch):
    from terminal_mcp.dashboard_nav import NAV_MARKER

    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    store.submit(SECRET_PROMPT, title="Muse visible task")
    store.upsert_lane("lane-route", title="Route lane")
    server = _server(tmp_path, monkeypatch)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    page = client.get("/dashboard/activity")
    assert page.status_code == 200
    assert NAV_MARKER in page.text
    assert 'href="/dashboard/activity"' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-frame-options"] == "DENY"
    api = client.get("/dashboard/api/activity")
    assert api.status_code == 200
    assert api.headers["cache-control"] == "no-store"
    body = api.json()
    assert set(body["columns"]) == {"needs_owner", "running", "waiting", "done"}
    titles = [c["title"] for col in body["columns"].values() for c in col]
    assert "Muse visible task" in titles and "Route lane" in titles


def test_api_never_5xxs_when_the_build_explodes(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    import terminal_mcp.activity_board as board

    def boom(**_kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(board, "build_activity_payload", boom)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    api = client.get("/dashboard/api/activity")
    assert api.status_code == 200
    body = api.json()
    assert body["error"] == "ACTIVITY_FAILED"
    assert all(body["columns"][c] == [] for c in COLUMNS)
    assert api.headers["cache-control"] == "no-store"


# -- owner decisions: store --------------------------------------------------

def _waiting_task(store):
    task = store.submit(SECRET_PROMPT, title="Merge PR 300?")
    store.claim_next()
    store.set_status(task["id"], "waiting_approval", approval_note="cần anh duyệt merge")
    return task["id"]


def test_record_decision_idempotent_and_never_overwritten(store):
    task_id = _waiting_task(store)
    first, created = store.record_decision("task", task_id, "approve", note=" ok làm đi ",
                                           decided_by="owner@example.com")
    assert created is True
    assert first["decision"] == "approve" and first["note"] == "ok làm đi"
    assert first["card_status"] == "waiting_approval" and first["card_title"] == "Merge PR 300?"
    assert first["decided_by"] == "owner@example.com" and first["pending"] is True
    # Double click, and a resend asking the OPPOSITE: the first one stands.
    again, created2 = store.record_decision("task", task_id, "approve")
    other, created3 = store.record_decision("task", task_id, "reject", note="đổi ý")
    assert created2 is False and created3 is False
    assert again["id"] == other["id"] == first["id"]
    assert other["decision"] == "approve" and other["note"] == "ok làm đi"
    assert len(store.list_decisions(pending_only=False)) == 1


def test_record_decision_validation(store):
    task_id = _waiting_task(store)
    for kind, ref, dec in (("bogus", task_id, "approve"), ("task", task_id, "maybe"),
                           ("task", "", "approve")):
        with pytest.raises(MuseQueueError) as exc:
            store.record_decision(kind, ref, dec)
        assert exc.value.code == "INVALID_ARGUMENT"
    with pytest.raises(MuseQueueError) as exc:
        store.record_decision("task", task_id, "approve", note="n" * 501)
    assert exc.value.code == "INVALID_ARGUMENT"
    with pytest.raises(MuseQueueError) as exc:
        store.record_decision("task", "muse_nope", "approve")
    assert exc.value.code == "CARD_NOT_FOUND"
    running = store.submit("x")
    store.claim_next()
    with pytest.raises(MuseQueueError) as exc:
        store.record_decision("task", running["id"], "approve")
    assert exc.value.code == "NOT_AWAITING_DECISION"
    store.upsert_lane("lane-run", status="running")
    with pytest.raises(MuseQueueError) as exc:
        store.record_decision("lane", "lane-run", "approve")
    assert exc.value.code == "NOT_AWAITING_DECISION"
    store.upsert_lane("lane-blk", status="blocked")
    d, created = store.record_decision("lane", "lane-blk", "reject")
    assert created and d["card_kind"] == "lane"
    assert store.list_decisions(pending_only=False) == [d]


def test_ack_then_new_decision_allowed(store):
    task_id = _waiting_task(store)
    d, _ = store.record_decision("task", task_id, "reject")
    acked, newly = store.ack_decision(d["id"], note="đã hủy theo chốt")
    assert newly is True and acked["pending"] is False and acked["ack_note"] == "đã hủy theo chốt"
    again, newly2 = store.ack_decision(d["id"], note="second")
    assert newly2 is False and again["ack_note"] == "đã hủy theo chốt"
    assert store.list_decisions() == []
    with pytest.raises(MuseQueueError) as exc:
        store.ack_decision("dec_missing")
    assert exc.value.code == "DECISION_NOT_FOUND"
    # Same question, already answered and acked: no second chốt.
    same, created = store.record_decision("task", task_id, "approve")
    assert created is False and same["id"] == d["id"] and same["decision"] == "reject"
    # The card went back to waiting_approval for a new question: a new chốt.
    _reask(store, task_id, "cần anh duyệt bước 2")
    d2, created = store.record_decision("task", task_id, "approve")
    assert created and d2["id"] != d["id"]
    assert store.latest_decisions()[("task", task_id)]["id"] == d2["id"]


def test_decisions_table_is_additive_on_an_old_db(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE muse_tasks (id TEXT PRIMARY KEY, created_at REAL NOT NULL,"
                 " updated_at REAL NOT NULL, source TEXT NOT NULL DEFAULT 'chatgpt', title TEXT,"
                 " prompt TEXT NOT NULL, context TEXT, acceptance TEXT, limits TEXT,"
                 " status TEXT NOT NULL DEFAULT 'queued', claimed_at REAL, heartbeat_at REAL,"
                 " attempts INTEGER NOT NULL DEFAULT 0, result_md TEXT, error TEXT,"
                 " approval_note TEXT, idempotency_key TEXT, progress_json TEXT)")
    conn.execute("CREATE TABLE muse_lanes (id TEXT PRIMARY KEY, title TEXT, chat TEXT,"
                 " stage TEXT, status TEXT NOT NULL, blocker TEXT, next_step TEXT, detail TEXT,"
                 " heartbeat_at REAL NOT NULL, created_at REAL NOT NULL,"
                 " updated_at REAL NOT NULL)")
    conn.execute("INSERT INTO muse_tasks (id, created_at, updated_at, prompt, status) "
                 "VALUES ('muse_old', 1, 1, 'p', 'waiting_approval')")
    conn.execute("INSERT INTO muse_lanes VALUES ('l', 't', NULL, NULL, 'blocked', NULL, NULL,"
                 " NULL, 1, 1, 1)")
    conn.commit()
    conn.close()
    store = MuseTaskStore(db)
    MuseTaskStore(db)                       # second open: idempotent migration
    assert store.get("muse_old")["status"] == "waiting_approval"
    assert store.list_lanes()[0]["id"] == "l"
    d, created = store.record_decision("task", "muse_old", "approve")
    assert created and store.list_decisions()[0]["id"] == d["id"]


# -- owner decisions: payload --------------------------------------------------

def test_payload_carries_decision_and_decidable(store, monkeypatch):
    monkeypatch.setattr(muse_queue, "_now", lambda: NOW - 60)
    store.set_auto_decision(False)          # manual flow; auto-chốt tested below
    waiting = _waiting_task(store)
    decided_id = _waiting_task(store)
    store.upsert_lane("lane-blk", title="Lane chặn", status="blocked", blocker="chờ anh")
    store.upsert_lane("lane-run", title="Lane chạy", status="running")
    d, _ = store.record_decision("task", decided_id, "reject", note="NOTE-SECRET không làm",
                                 decided_by="owner@example.com")
    p = build_activity_payload(muse_store=store, live_snapshot=_snapshot(), now=NOW)
    cards = {c["ref_id"]: c for c in _all_cards(p)}
    assert cards[waiting]["decidable"] is True and cards[waiting]["decision"] is None
    assert cards[waiting]["decision_kind"] == "task"
    assert cards["lane-blk"]["decidable"] is True and cards["lane-blk"]["decision_kind"] == "lane"
    assert cards["lane-run"]["decidable"] is False
    dec = cards[decided_id]
    assert dec["decidable"] is False
    assert decided_id in _ids(p, "waiting") and decided_id not in _ids(p, "needs_owner")
    assert dec["wait_reason"] == "Đã chốt — đang chờ Muse xử lý"
    assert dec["decision"]["decision"] == "reject" and dec["decision"]["pending"] is True
    assert dec["decision"]["note"] == "NOTE-SECRET không làm"
    assert dec["decision"]["decided_at"] == NOW - 60
    assert dec["decision"]["id"] == d["id"]
    # Low role: decision visible (what/when), note + who withheld, no buttons.
    low = build_activity_payload(muse_store=store, live_snapshot=_snapshot(), now=NOW,
                                 include_previews=False)
    lc = {c["ref_id"]: c for c in _all_cards(low)}
    assert lc[decided_id]["decision"]["decision"] == "reject"
    assert all(c.get("decidable") in (None, False) for c in _all_cards(low))
    blob = json.dumps(low, ensure_ascii=False)
    assert "NOTE-SECRET" not in blob and "owner@example.com" not in blob
    # Acked, same question -> still decided: Đang chờ, no buttons.
    store.ack_decision(d["id"])
    p2 = build_activity_payload(muse_store=store, live_snapshot=_snapshot(), now=NOW)
    c2 = next(c for c in _all_cards(p2) if c["ref_id"] == decided_id)
    assert c2["decision"]["pending"] is False and c2["decidable"] is False
    assert decided_id in _ids(p2, "waiting")
    assert c2["wait_reason"].startswith("Đã chốt — đang chờ")


def test_decision_read_failure_is_a_source_error():
    class Broken(FakeMuse):
        def latest_decisions(self):
            raise RuntimeError("no such table: owner_decisions")

    p = build_activity_payload(
        muse_store=Broken([_task("muse_w", "waiting_approval", updated=NOW - 60)]),
        live_snapshot=_snapshot(), now=NOW)
    assert _ids(p, "needs_owner") == ["muse_w"]
    assert any(e.startswith("owner_decisions: không đọc được") for e in p["source_errors"])


def test_html_has_decision_controls_without_innerhtml():
    for label in ("Chốt làm", "Chốt không làm", "Anh đã chốt: ", "/dashboard/api/activity/decision",
                  "maxLength = NOTE_MAX", "NOTE_MAX = 500"):
        assert label in ACTIVITY_HTML
    assert "innerHTML" not in ACTIVITY_HTML
    assert "min-height:44px" in ACTIVITY_HTML


# -- owner decisions: CLI --------------------------------------------------------

def test_cli_decisions_list_and_ack(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = MuseTaskStore(db)
    task_id = _waiting_task(store)
    store.upsert_lane("lane-x", status="waiting_approval")
    d1, _ = store.record_decision("task", task_id, "approve", note="ok")
    d2, _ = store.record_decision("lane", "lane-x", "reject")
    assert cli_main(["--db", db, "decisions-list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)["decisions"]
    assert [d["id"] for d in listed] == [d1["id"], d2["id"]]
    assert listed[0]["card_kind"] == "task" and listed[0]["ref_id"] == task_id
    assert listed[0]["decision"] == "approve" and listed[0]["note"] == "ok"
    assert cli_main(["--db", db, "decisions-ack", "--id", d1["id"], "--note", "merged"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["already_acked"] is False and out["decision"]["ack_note"] == "merged"
    assert out["decision"]["acked_by"] == "muse"
    assert cli_main(["--db", db, "decisions-ack", "--id", d1["id"]]) == 0
    assert json.loads(capsys.readouterr().out)["already_acked"] is True
    assert cli_main(["--db", db, "decisions-list"]) == 0
    assert [d["id"] for d in json.loads(capsys.readouterr().out)["decisions"]] == [d2["id"]]
    assert cli_main(["--db", db, "decisions-list", "--all"]) == 0
    assert len(json.loads(capsys.readouterr().out)["decisions"]) == 2
    assert cli_main(["--db", db, "decisions-ack", "--id", "dec_nope"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "DECISION_NOT_FOUND"


# -- owner decisions: route ------------------------------------------------------

DECISION_URL = "/dashboard/api/activity/decision"
ORIGIN = {"Origin": "https://testserver"}


def _decision_rows(tmp_path):
    return MuseTaskStore(tmp_path / "muse_tasks.db").list_decisions(pending_only=False)


def test_decision_route_records_idempotently_and_shows_on_board(tmp_path, monkeypatch):
    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    task_id = _waiting_task(store)
    server = _server(tmp_path, monkeypatch)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    r = client.post(DECISION_URL, headers=ORIGIN,
                    json={"kind": "task", "id": task_id, "decision": "approve", "note": "làm đi"})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["created"] is True and body["decision"]["decision"] == "approve"
    assert body["decision"]["note"] == "làm đi" and body["decision"]["pending"] is True
    # Double click + a different resend: same decision back, nothing new written.
    for decision in ("approve", "reject"):
        again = client.post(DECISION_URL, headers=ORIGIN,
                            json={"kind": "task", "id": task_id, "decision": decision})
        assert again.status_code == 200
        assert again.json()["created"] is False
        assert again.json()["decision"]["id"] == body["decision"]["id"]
        assert again.json()["decision"]["decision"] == "approve"
    rows = _decision_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["decided_by"] == "dashboard:unverified"
    board = client.get("/dashboard/api/activity").json()
    card = next(c for c in board["columns"]["waiting"] if c["ref_id"] == task_id)
    assert card["decision"]["decision"] == "approve" and card["decidable"] is False
    assert all(c["ref_id"] != task_id for c in board["columns"]["needs_owner"])
    # Muse acks; a stale tab clicks again (even the opposite): nothing new.
    store.ack_decision(body["decision"]["id"])
    for decision in ("approve", "reject"):
        late = client.post(DECISION_URL, headers=ORIGIN,
                           json={"kind": "task", "id": task_id, "decision": decision})
        assert late.status_code == 200 and late.json()["created"] is False
        assert late.json()["decision"]["id"] == body["decision"]["id"]
        assert late.json()["decision"]["decision"] == "approve"
    assert len(_decision_rows(tmp_path)) == 1


def test_decision_route_validation_and_note_limit(tmp_path, monkeypatch):
    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    task_id = _waiting_task(store)
    store.upsert_lane("lane-run", status="running")
    server = _server(tmp_path, monkeypatch)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    too_long = client.post(DECISION_URL, headers=ORIGIN, json={
        "kind": "task", "id": task_id, "decision": "approve", "note": "n" * 501})
    assert too_long.status_code == 400 and too_long.json()["error"] == "NOTE_TOO_LONG"
    for bad in ({"kind": "session", "id": task_id, "decision": "approve"},
                {"kind": "task", "id": task_id, "decision": "yes"},
                {"kind": "task", "decision": "approve"},
                {"kind": "task", "id": task_id, "decision": "approve", "note": 5}):
        r = client.post(DECISION_URL, headers=ORIGIN, json=bad)
        assert r.status_code == 400 and r.json()["error"] == "INVALID_REQUEST", bad
    missing = client.post(DECISION_URL, headers=ORIGIN,
                          json={"kind": "task", "id": "muse_nope", "decision": "approve"})
    assert missing.status_code == 404 and missing.json()["error"] == "CARD_NOT_FOUND"
    running = client.post(DECISION_URL, headers=ORIGIN,
                          json={"kind": "lane", "id": "lane-run", "decision": "approve"})
    assert running.status_code == 409 and running.json()["error"] == "NOT_AWAITING_DECISION"
    exactly = client.post(DECISION_URL, headers=ORIGIN, json={
        "kind": "task", "id": task_id, "decision": "reject", "note": "n" * 500})
    assert exactly.status_code == 200 and len(exactly.json()["decision"]["note"]) == 500
    assert len(_decision_rows(tmp_path)) == 1


def test_decision_route_blocks_without_auth_origin_or_role(tmp_path, monkeypatch):
    import terminal_mcp.dashboard as dashboard_mod
    from terminal_mcp.cf_access import AccessIdentity

    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    task_id = _waiting_task(store)
    payload = {"kind": "task", "id": task_id, "decision": "approve"}
    server = _server(tmp_path, monkeypatch, access=True)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    # Not signed in through Cloudflare Access.
    r = client.post(DECISION_URL, headers=ORIGIN, json=payload)
    assert r.status_code == 403 and r.json()["error"] == "CLOUDFLARE_ACCESS_VERIFICATION_FAILED"
    # Cross-site / no Origin: CSRF check refuses before anything else.
    r = client.post(DECISION_URL, headers={"Origin": "https://evil.example"}, json=payload)
    assert r.status_code == 403 and r.json()["error"] == "ORIGIN_NOT_ALLOWED"
    r = client.post(DECISION_URL, json=payload)
    assert r.status_code == 403 and r.json()["error"] == "ORIGIN_NOT_ALLOWED"
    # Verified identity but a role below operator.
    who = AccessIdentity(email="owner@example.com", subject="s", raw_claims={})
    monkeypatch.setattr(dashboard_mod, "verify_access_assertion", lambda *a, **k: who)
    monkeypatch.setattr(dashboard_mod, "role_for_identity", lambda *a, **k: "anonymous")
    r = client.post(DECISION_URL, headers={**ORIGIN, "Cf-Access-Jwt-Assertion": "x"},
                    json=payload)
    assert r.status_code == 403 and r.json()["error"] == "OPERATOR_REQUIRED"
    assert _decision_rows(tmp_path) == []
    # Operator: recorded, attributed to the VERIFIED identity (not the body).
    monkeypatch.setattr(dashboard_mod, "role_for_identity", lambda *a, **k: "operator")
    r = client.post(DECISION_URL, headers={**ORIGIN, "Cf-Access-Jwt-Assertion": "x"},
                    json={**payload, "decided_by": "spoof@example.com"})
    assert r.status_code == 200 and r.json()["created"] is True
    rows = _decision_rows(tmp_path)
    assert len(rows) == 1 and rows[0]["decided_by"] == "owner@example.com"


def test_decision_route_refused_when_mutations_disabled(tmp_path, monkeypatch):
    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    task_id = _waiting_task(store)
    server = _server(tmp_path, monkeypatch, mutations=False)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    r = client.post(DECISION_URL, headers=ORIGIN,
                    json={"kind": "task", "id": task_id, "decision": "approve"})
    assert r.status_code == 403 and r.json()["error"] == "DASHBOARD_MUTATIONS_DISABLED"
    assert _decision_rows(tmp_path) == []


# -- auto-chốt (owner delegation 2026-12-25) -------------------------------------

def _failed_task(store):
    task = store.submit("broken", title="Task lỗi")
    store.claim_next()
    store.set_status(task["id"], "failed", error="boom")
    return task["id"]


def _reask(store, task_id, note):
    """Muse resumes the task and pauses it again on a NEW question."""
    store.set_status(task_id, "running")
    store.set_status(task_id, "waiting_approval", approval_note=note)


def test_auto_sweep_approves_only_eligible_cards_with_audit_fields(store, monkeypatch):
    monkeypatch.setattr(muse_queue, "_now", lambda: NOW)
    waiting = _waiting_task(store)
    failed = _failed_task(store)
    queued = store.submit("still queued")["id"]
    store.upsert_lane("lane-blk", title="Lane chặn", status="blocked", blocker="chờ CI đỏ")
    store.upsert_lane("lane-wait", title="Lane chờ", status="waiting_approval")
    store.upsert_lane("lane-run", status="running")
    store.upsert_lane("lane-done", status="done")
    assert store.get_auto_decision()["enabled"] is True        # default ON
    created = store.sweep_auto_decisions()
    assert {(d["card_kind"], d["ref_id"]) for d in created} == {
        ("task", waiting), ("lane", "lane-blk"), ("lane", "lane-wait")}
    for d in created:
        assert d["decision"] == "approve" and d["pending"] is True
        assert d["source"] == "auto" and d["auto"] is True and d["withdrawn"] is False
        assert d["decided_by"] == muse_queue.AUTO_DECIDED_BY
        assert "ủy quyền chủ 25/12/2026" in d["decided_by"]
        assert d["note"] == f"Auto chốt theo ủy quyền chủ 25/12/2026 — lúc {_iso(NOW)}"
        assert d["decided_at"] == _iso(NOW) and d["fingerprint"]
    task_dec = next(d for d in created if d["ref_id"] == waiting)
    assert task_dec["card_status"] == "waiting_approval"
    assert task_dec["card_title"] == "Merge PR 300?"
    # Never: failed task, queued task, running/done lanes.
    refs = {d["ref_id"] for d in store.list_decisions(pending_only=False)}
    assert not refs & {failed, queued, "lane-run", "lane-done"}
    # Second sweep: nothing new.
    assert store.sweep_auto_decisions() == []
    assert len(store.list_decisions(pending_only=False)) == 3


def test_auto_sweep_concurrent_callers_never_duplicate(tmp_path):
    import threading

    db = tmp_path / "muse_tasks.db"
    store = MuseTaskStore(db)
    for _ in range(3):
        _waiting_task(store)
    store.upsert_lane("lane-blk", status="blocked", blocker="x")
    results, errors = [], []

    def run():
        try:
            results.append(MuseTaskStore(db).sweep_auto_decisions())
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sum(len(r) for r in results) == 4
    rows = store.list_decisions(pending_only=False)
    assert len(rows) == 4 and len({(d["card_kind"], d["ref_id"]) for d in rows}) == 4


def test_auto_after_ack_waits_for_a_new_question(store):
    task_id = _waiting_task(store)
    store.upsert_lane("lane-blk", title="L", status="blocked", blocker="chờ deploy",
                      stage="s1", next_step="n1")
    first = {d["ref_id"]: d for d in store.sweep_auto_decisions()}
    for d in first.values():
        store.ack_decision(d["id"], note="đã làm")
    # Still waiting on the SAME question: no auto-chốt again, however often.
    assert store.sweep_auto_decisions() == []
    # Stage / next_step / heartbeat churn is not a new question.
    store.upsert_lane("lane-blk", status="blocked", stage="s2", next_step="n2")
    assert store.sweep_auto_decisions() == []
    # A real change of blocker / approval_note is: auto-chốt again.
    store.upsert_lane("lane-blk", status="blocked", blocker="chờ duyệt rollout")
    _reask(store, task_id, "cần anh duyệt deploy")
    again = {d["ref_id"]: d for d in store.sweep_auto_decisions()}
    assert set(again) == {task_id, "lane-blk"}
    assert again[task_id]["id"] != first[task_id]["id"]
    assert again["lane-blk"]["fingerprint"] != first["lane-blk"]["fingerprint"]


def test_auto_never_duplicates_or_overturns_a_manual_decision(store):
    store.set_auto_decision(False)
    pending_manual = _waiting_task(store)
    rejected = _waiting_task(store)
    d1, _ = store.record_decision("task", pending_manual, "approve", decided_by="owner@x")
    d2, _ = store.record_decision("task", rejected, "reject", decided_by="owner@x")
    store.ack_decision(d2["id"], note="đã hủy")
    assert d1["source"] == "manual" and d1["fingerprint"]
    result = store.set_auto_decision(True)
    # Pending manual: untouched. Acked manual reject, same question: NOT
    # turned into an auto approve.
    assert result["created"] == []
    assert len(store.list_decisions(pending_only=False)) == 2


def test_toggle_off_withdraws_pending_auto_and_on_redecides(store, monkeypatch):
    monkeypatch.setattr(muse_queue, "_now", lambda: NOW - 30)
    task_id = _waiting_task(store)
    auto, = store.sweep_auto_decisions()
    manual_task = _waiting_task(store)      # created after the sweep: no auto yet
    store.set_auto_decision(False, updated_by="owner@example.com")
    m, _ = store.record_decision("task", manual_task, "reject", decided_by="owner@x")
    result = store.set_auto_decision(False, updated_by="owner@example.com")
    assert result["withdrawn"] == []        # already off; manual pending kept
    state = store.get_auto_decision()
    assert state["enabled"] is False and state["default"] is False
    assert state["updated_by"] == "owner@example.com"
    gone = next(d for d in store.list_decisions(pending_only=False) if d["id"] == auto["id"])
    assert gone["withdrawn"] is True and gone["pending"] is False
    assert gone["acked_by"] == muse_queue.AUTO_WITHDRAWN_BY
    assert gone["ack_note"] == muse_queue.AUTO_WITHDRAWN_NOTE
    assert [d["id"] for d in store.list_decisions()] == [m["id"]]   # Muse sees no auto
    assert store.sweep_auto_decisions() == []                       # off: nothing new
    # Muse acking the rescinded one is a no-op that says so.
    acked, newly = store.ack_decision(auto["id"], note="late")
    assert newly is False and acked["withdrawn"] is True
    # Board while off: manual buttons back, the withdrawn auto shown as such.
    p = build_activity_payload(muse_store=store, live_snapshot=_snapshot(), now=NOW)
    assert p["auto_decision"]["enabled"] is False
    card = next(c for c in _all_cards(p) if c["ref_id"] == task_id)
    assert card["decidable"] is True
    assert card["decision"]["withdrawn"] is True and card["decision"]["auto"] is True
    # On again: the withdrawn card is auto-chốt'd again, at once.
    result = store.set_auto_decision(True, updated_by="owner@example.com")
    assert [d["ref_id"] for d in result["created"]] == [task_id]
    assert result["auto_decision"]["enabled"] is True
    with pytest.raises(MuseQueueError):
        store.set_auto_decision("off")


def test_auto_migration_on_an_old_db_keeps_data_and_defaults_on(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE muse_tasks (id TEXT PRIMARY KEY, created_at REAL NOT NULL,"
                 " updated_at REAL NOT NULL, source TEXT NOT NULL DEFAULT 'chatgpt', title TEXT,"
                 " prompt TEXT NOT NULL, context TEXT, acceptance TEXT, limits TEXT,"
                 " status TEXT NOT NULL DEFAULT 'queued', claimed_at REAL, heartbeat_at REAL,"
                 " attempts INTEGER NOT NULL DEFAULT 0, result_md TEXT, error TEXT,"
                 " approval_note TEXT, idempotency_key TEXT, progress_json TEXT)")
    conn.execute("CREATE TABLE muse_lanes (id TEXT PRIMARY KEY, title TEXT, chat TEXT,"
                 " stage TEXT, status TEXT NOT NULL, blocker TEXT, next_step TEXT, detail TEXT,"
                 " heartbeat_at REAL NOT NULL, created_at REAL NOT NULL,"
                 " updated_at REAL NOT NULL, chat_id TEXT)")
    conn.execute("CREATE TABLE owner_decisions (id TEXT PRIMARY KEY, card_kind TEXT NOT NULL,"
                 " ref_id TEXT NOT NULL, decision TEXT NOT NULL, note TEXT, card_status TEXT,"
                 " card_title TEXT, decided_by TEXT, decided_at REAL NOT NULL, acked_at REAL,"
                 " acked_by TEXT, ack_note TEXT)")
    conn.execute("INSERT INTO muse_tasks (id, created_at, updated_at, title, prompt, status,"
                 " approval_note) VALUES ('muse_old', 1, 1, 'Old', 'p', 'waiting_approval',"
                 " 'vc384')")
    conn.execute("INSERT INTO muse_lanes VALUES ('lane-old', 'L', NULL, NULL, 'blocked',"
                 " 'chờ anh', NULL, NULL, 1, 1, 1, NULL)")
    # The owner's 11:27 manual approve, already acked by Muse.
    conn.execute("INSERT INTO owner_decisions VALUES ('dec_old', 'task', 'muse_old', 'approve',"
                 " NULL, 'waiting_approval', 'Old', 'owner@x', 5, 6, 'muse', 'ok')")
    conn.commit()
    conn.close()
    store = MuseTaskStore(db)
    MuseTaskStore(db)                       # second open: idempotent
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(owner_decisions)")}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert {"source", "fingerprint", "withdrawn_at"} <= cols
    assert "muse_settings" in tables
    old = store.list_decisions(pending_only=False)[0]
    assert old["id"] == "dec_old" and old["source"] == "manual" and old["auto"] is False
    assert old["acked_by"] == "muse" and old["decided_by"] == "owner@x"
    assert old["fingerprint"] == muse_queue.card_fingerprint(
        "task", "waiting_approval", "vc384", "Old")
    state = store.get_auto_decision()
    assert state["enabled"] is True and state["default"] is True
    # The task the owner already approved by hand is not auto-chốt'd again;
    # the never-decided lane is.
    created = store.sweep_auto_decisions()
    assert [(d["card_kind"], d["ref_id"]) for d in created] == [("lane", "lane-old")]
    assert store.get("muse_old")["approval_note"] == "vc384"


def test_payload_auto_state_cards_and_non_auto_needs_owner(store, monkeypatch):
    monkeypatch.setattr(muse_queue, "_now", lambda: NOW - 60)
    waiting = _waiting_task(store)
    failed = _failed_task(store)
    snap = _snapshot(_session("needs-input", "WAITING", last_activity=NOW - 30))
    p = build_activity_payload(muse_store=store, live_snapshot=snap, now=NOW)
    assert p["auto_decision"]["enabled"] is True and p["auto_decision"]["available"] is True
    cards = {c["ref_id"]: c for c in p["columns"]["needs_owner"]}
    assert waiting not in cards             # auto-chốt'd -> Đang chờ
    w = next(c for c in p["columns"]["waiting"] if c["ref_id"] == waiting)
    assert w["decision"]["auto"] is True and w["decision"]["source"] == "auto"
    assert w["decision"]["pending"] is True and w["decidable"] is False
    assert w["decision"]["decided_at"] == NOW - 60
    assert w["wait_reason"] == "Đã chốt — đang chờ Muse xử lý"
    f = cards[failed]
    assert f["decision"] is None and f["decidable"] is False
    from terminal_mcp.activity_board import AUTO_NOTE_FAILED, AUTO_NOTE_SESSION_WAITING
    assert f["auto_note"] == AUTO_NOTE_FAILED
    s = cards["dell/needs-input"]
    assert s["wait_reason"] == "Session chờ nhập"
    assert s["auto_note"] == AUTO_NOTE_SESSION_WAITING
    assert "decision" not in s
    # Low role: auto state visible, who switched it withheld.
    store.set_auto_decision(True, updated_by="owner@example.com")
    low = build_activity_payload(muse_store=store, live_snapshot=snap, now=NOW,
                                 include_previews=False)
    assert low["auto_decision"]["enabled"] is True
    assert low["auto_decision"]["updated_by"] is None
    assert "owner@example.com" not in json.dumps(low, ensure_ascii=False)


def test_payload_auto_sweep_failure_is_a_source_error():
    class Broken(FakeMuse):
        def get_auto_decision(self):
            return {"enabled": True}

        def sweep_auto_decisions(self):
            raise RuntimeError("database is locked")

    p = build_activity_payload(
        muse_store=Broken([_task("muse_w", "waiting_approval", updated=NOW - 60)]),
        live_snapshot=_snapshot(), now=NOW)
    assert _ids(p, "needs_owner") == ["muse_w"]
    assert p["auto_decision"]["enabled"] is True
    assert any(e.startswith("auto_decision: không chạy được") for e in p["source_errors"])


def test_html_has_auto_toggle_and_auto_text_without_innerhtml():
    for label in ("Auto chốt:", "Tắt auto chốt", "Bật auto chốt", "Đã auto chốt",
                  "theo ủy quyền của anh", "/dashboard/api/activity/auto-decision",
                  'id="act-auto"', "c.auto_note"):
        assert label in ACTIVITY_HTML, label
    assert "innerHTML" not in ACTIVITY_HTML


def test_cli_decisions_list_sweeps_and_auto_decision_command(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    store = MuseTaskStore(db)
    task_id = _waiting_task(store)
    assert cli_main(["--db", db, "decisions-list", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["auto_decision"]["enabled"] is True
    assert len(out["auto_created"]) == 1
    dec, = out["decisions"]
    assert dec["id"] == out["auto_created"][0] and dec["ref_id"] == task_id
    assert dec["source"] == "auto" and dec["auto"] is True
    assert cli_main(["--db", db, "decisions-list"]) == 0           # repeat: no duplicate
    again = json.loads(capsys.readouterr().out)
    assert again["auto_created"] == [] and [d["id"] for d in again["decisions"]] == [dec["id"]]
    assert cli_main(["--db", db, "auto-decision"]) == 0
    assert json.loads(capsys.readouterr().out)["auto_decision"]["enabled"] is True
    assert cli_main(["--db", db, "auto-decision", "--set", "off", "--by", "muse-test"]) == 0
    off = json.loads(capsys.readouterr().out)
    assert off["auto_decision"]["enabled"] is False and off["withdrawn"] == [dec["id"]]
    assert off["auto_decision"]["updated_by"] == "muse-test"
    assert cli_main(["--db", db, "decisions-list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["decisions"] == [] and listed["auto_created"] == []
    assert cli_main(["--db", db, "decisions-ack", "--id", dec["id"]]) == 0
    ack = json.loads(capsys.readouterr().out)
    assert ack["already_acked"] is True and ack["withdrawn"] is True
    assert cli_main(["--db", db, "auto-decision", "--set", "on"]) == 0
    on = json.loads(capsys.readouterr().out)
    assert on["auto_decision"]["enabled"] is True and len(on["created"]) == 1
    assert on["created"][0] != dec["id"]


AUTO_URL = "/dashboard/api/activity/auto-decision"


def test_auto_route_toggles_and_board_follows(tmp_path, monkeypatch):
    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    task_id = _waiting_task(store)
    server = _server(tmp_path, monkeypatch)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    board = client.get("/dashboard/api/activity").json()          # GET sweeps
    assert board["auto_decision"]["enabled"] is True
    card = next(c for c in board["columns"]["waiting"] if c["ref_id"] == task_id)
    assert card["decision"]["auto"] is True and card["decidable"] is False
    auto_id = card["decision"]["id"]
    r = client.post(AUTO_URL, headers=ORIGIN, json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["auto_decision"]["enabled"] is False
    assert r.json()["withdrawn"] == [auto_id]
    board = client.get("/dashboard/api/activity").json()
    card = next(c for c in board["columns"]["needs_owner"] if c["ref_id"] == task_id)
    assert board["auto_decision"]["enabled"] is False
    assert card["decidable"] is True and card["decision"]["withdrawn"] is True
    r = client.post(AUTO_URL, headers=ORIGIN, json={"enabled": True})
    assert r.status_code == 200 and len(r.json()["created"]) == 1
    for bad in ({}, {"enabled": "off"}, {"enabled": 1}, {"enabled": None}):
        r = client.post(AUTO_URL, headers=ORIGIN, json=bad)
        assert r.status_code == 400 and r.json()["error"] == "INVALID_REQUEST", bad


def test_auto_route_blocks_without_auth_origin_or_role(tmp_path, monkeypatch):
    import terminal_mcp.dashboard as dashboard_mod
    from terminal_mcp.cf_access import AccessIdentity

    MuseTaskStore(tmp_path / "muse_tasks.db")
    server = _server(tmp_path, monkeypatch, access=True)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    body = {"enabled": False}
    r = client.post(AUTO_URL, headers=ORIGIN, json=body)
    assert r.status_code == 403 and r.json()["error"] == "CLOUDFLARE_ACCESS_VERIFICATION_FAILED"
    r = client.post(AUTO_URL, headers={"Origin": "https://evil.example"}, json=body)
    assert r.status_code == 403 and r.json()["error"] == "ORIGIN_NOT_ALLOWED"
    r = client.post(AUTO_URL, json=body)
    assert r.status_code == 403 and r.json()["error"] == "ORIGIN_NOT_ALLOWED"
    who = AccessIdentity(email="owner@example.com", subject="s", raw_claims={})
    monkeypatch.setattr(dashboard_mod, "verify_access_assertion", lambda *a, **k: who)
    monkeypatch.setattr(dashboard_mod, "role_for_identity", lambda *a, **k: "anonymous")
    r = client.post(AUTO_URL, headers={**ORIGIN, "Cf-Access-Jwt-Assertion": "x"}, json=body)
    assert r.status_code == 403 and r.json()["error"] == "OPERATOR_REQUIRED"
    assert MuseTaskStore(tmp_path / "muse_tasks.db").get_auto_decision()["enabled"] is True
    monkeypatch.setattr(dashboard_mod, "role_for_identity", lambda *a, **k: "operator")
    r = client.post(AUTO_URL, headers={**ORIGIN, "Cf-Access-Jwt-Assertion": "x"},
                    json={**body, "updated_by": "spoof@example.com"})
    assert r.status_code == 200
    state = MuseTaskStore(tmp_path / "muse_tasks.db").get_auto_decision()
    assert state["enabled"] is False and state["updated_by"] == "owner@example.com"


def test_auto_route_refused_when_mutations_disabled(tmp_path, monkeypatch):
    MuseTaskStore(tmp_path / "muse_tasks.db")
    server = _server(tmp_path, monkeypatch, mutations=False)
    client = TestClient(server.streamable_http_app(), base_url="https://testserver")
    r = client.post(AUTO_URL, headers=ORIGIN, json={"enabled": False})
    assert r.status_code == 403 and r.json()["error"] == "DASHBOARD_MUTATIONS_DISABLED"
    assert MuseTaskStore(tmp_path / "muse_tasks.db").get_auto_decision()["enabled"] is True


# -- decided cards leave "Cần anh chốt" (owner 2026-12-26) ---------------------
# "đã chốt thì ẩn nút, hiện trạng thái đang chờ gì" / "đã auto chốt rồi sao
# còn hiện task đó lên làm hiểu nhầm".

def _board(store, include_previews=True, snapshot=None):
    return build_activity_payload(muse_store=store, live_snapshot=snapshot or _snapshot(),
                                  now=NOW, include_previews=include_previews)


def _find(payload, ref_id):
    for col in COLUMNS:
        for c in payload["columns"][col]:
            if c["ref_id"] == ref_id:
                return col, c
    raise AssertionError(f"{ref_id} not on the board")


def _assert_decided(payload, ref_id):
    col, card = _find(payload, ref_id)
    assert col == "waiting", (col, card)
    assert ref_id not in _ids(payload, "needs_owner")
    assert card["decidable"] is False and card["decision"] is not None
    assert card["wait_reason"].startswith("Đã chốt — đang chờ")
    return card


def _assert_awaiting(payload, ref_id):
    col, card = _find(payload, ref_id)
    assert col == "needs_owner", (col, card)
    assert card["decidable"] is True
    return card


def test_acked_manual_same_question_is_waiting_without_buttons(store):
    store.set_auto_decision(False)
    task_id = _waiting_task(store)
    store.upsert_lane("lane-blk", title="L", status="blocked", blocker="chờ deploy")
    d, _ = store.record_decision("task", task_id, "reject", decided_by="owner@x")
    dl, _ = store.record_decision("lane", "lane-blk", "approve", decided_by="owner@x")
    store.ack_decision(d["id"])
    store.ack_decision(dl["id"])
    p = _board(store)
    card = _assert_decided(p, task_id)
    assert card["decision"]["id"] == d["id"] and card["decision"]["decision"] == "reject"
    assert card["decision"]["pending"] is False and card["decision"]["auto"] is False
    assert card["status_label"] == "Đã chốt, đang chờ"
    lane = _assert_decided(p, "lane-blk")
    assert lane["decision"]["id"] == dl["id"]
    assert p["counts"]["needs_owner"] == 0 and p["counts"]["waiting"] == 2
    # Stage / next_step churn is not a new question.
    store.upsert_lane("lane-blk", status="blocked", stage="s2", next_step="n2")
    _assert_decided(_board(store), "lane-blk")
    # Internal raw basis never reaches the payload.
    assert "_decision_basis" not in json.dumps(p, ensure_ascii=False)


def test_acked_auto_same_question_is_waiting_and_never_reswept(store):
    task_id = _waiting_task(store)
    store.upsert_lane("lane-blk", title="L", status="blocked", blocker="chờ deploy")
    made = store.sweep_auto_decisions()
    assert len(made) == 2
    for d in made:
        store.ack_decision(d["id"], note="đã làm")
    p = _board(store)                       # the board build sweeps again
    for ref in (task_id, "lane-blk"):
        card = _assert_decided(p, ref)
        assert card["decision"]["auto"] is True and card["decision"]["pending"] is False
    assert store.sweep_auto_decisions() == []
    assert len(store.list_decisions(pending_only=False)) == 2


def test_pending_manual_and_auto_are_waiting_for_muse(store):
    store.set_auto_decision(False)
    manual = _waiting_task(store)
    store.record_decision("task", manual, "approve")
    store.set_auto_decision(True)           # sweeps the lane
    store.upsert_lane("lane-blk", title="L", status="blocked", blocker="chờ deploy",
                      next_step="chạy deploy HP")
    store.sweep_auto_decisions()
    p = _board(store)
    m = _assert_decided(p, manual)
    assert m["decision"]["pending"] is True and m["decision"]["auto"] is False
    assert m["wait_reason"] == "Đã chốt — đang chờ Muse xử lý"
    lane = _assert_decided(p, "lane-blk")
    assert lane["decision"]["auto"] is True and lane["decision"]["pending"] is True
    assert lane["wait_reason"] == "Đã chốt — đang chờ Muse xử lý · bước tiếp: chạy deploy HP"
    low = _board(store, include_previews=False)
    _, ll = _find(low, "lane-blk")
    assert ll["wait_reason"] == "Đã chốt — đang chờ Muse xử lý"


def test_new_question_after_ack_returns_to_needs_owner(store):
    store.set_auto_decision(False)          # see the manual buttons
    t_note = _waiting_task(store)
    t_title = _waiting_task(store)
    store.upsert_lane("lane-blk", title="L", status="blocked", blocker="chờ deploy")
    store.upsert_lane("lane-ttl", title="L2", status="waiting_approval", blocker="x")
    for kind, ref in (("task", t_note), ("task", t_title), ("lane", "lane-blk"),
                      ("lane", "lane-ttl")):
        d, _ = store.record_decision(kind, ref, "approve")
        store.ack_decision(d["id"])
    p = _board(store)
    for ref in (t_note, t_title, "lane-blk", "lane-ttl"):
        _assert_decided(p, ref)
    _reask(store, t_note, "cần anh duyệt bước 2")               # approval_note
    import sqlite3
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE muse_tasks SET title='Merge PR 301?' WHERE id=?", (t_title,))
    conn.commit()
    conn.close()
    store.upsert_lane("lane-blk", status="blocked", blocker="chờ duyệt rollout")  # blocker
    store.upsert_lane("lane-ttl", title="L2 mới", status="waiting_approval")    # title
    p = _board(store)
    for ref in (t_note, t_title, "lane-blk", "lane-ttl"):
        card = _assert_awaiting(p, ref)
        assert card["decision"]["pending"] is False  # old one still shown as history
    # A new question can be decided by hand again.
    d2, created = store.record_decision("task", t_note, "approve")
    assert created and d2["fingerprint"]
    # Auto on: the new questions are auto-chốt'd and move to Đang chờ (pending).
    store.set_auto_decision(True)
    p = _board(store)
    for ref in (t_title, "lane-blk", "lane-ttl"):
        card = _assert_decided(p, ref)
        assert card["decision"]["auto"] is True and card["decision"]["pending"] is True


def test_withdrawn_auto_and_undecided_stay_in_needs_owner(store, monkeypatch):
    monkeypatch.setattr(muse_queue, "_now", lambda: NOW - 60)
    task_id = _waiting_task(store)
    store.sweep_auto_decisions()
    _assert_decided(_board(store), task_id)
    store.set_auto_decision(False)          # withdraws the pending auto decision
    never = _waiting_task(store)
    failed = _failed_task(store)
    snap = _snapshot(_session("needs-input", "WAITING", last_activity=NOW - 30))
    p = _board(store, snapshot=snap)
    card = _assert_awaiting(p, task_id)
    assert card["decision"]["withdrawn"] is True
    card = _assert_awaiting(p, never)
    assert card["decision"] is None
    # Unchanged: failed task and a session waiting for input.
    from terminal_mcp.activity_board import AUTO_NOTE_FAILED, AUTO_NOTE_SESSION_WAITING
    col, f = _find(p, failed)
    assert col == "needs_owner" and f["decidable"] is False and f["auto_note"] == AUTO_NOTE_FAILED
    col, s = _find(p, "dell/needs-input")
    assert col == "needs_owner" and s["auto_note"] == AUTO_NOTE_SESSION_WAITING


@pytest.mark.parametrize("blocker,next_step,stage,expected", [
    ("chờ xác nhận bundle", None, None, "Đã chốt — đang chờ xác nhận bundle trong Muse"),
    ("x", "xác nhận cổng quyền", None, "Đã chốt — đang chờ xác nhận bundle trong Muse"),
    ("chờ bằng chứng CI", None, None, "Đã chốt — đang chờ bằng chứng/báo cáo"),
    ("x", None, "nghiệm thu", "Đã chốt — đang chờ bằng chứng/báo cáo"),
    ("x", "gửi report", None, "Đã chốt — đang chờ bằng chứng/báo cáo"),
    ("chờ anh chốt riêng ngoài trang", None, None, "Đã chốt — đang chờ chốt riêng trong Muse"),
    ("BLK-TEXT chờ deploy", "NEXT-TEXT chạy deploy", None,
     "Đã chốt — đang chờ: NEXT-TEXT chạy deploy"),
    ("BLK-TEXT chờ deploy", None, None, "Đã chốt — đang chờ xử lý: BLK-TEXT chờ deploy"),
    (None, None, None, "Đã chốt — đang chờ Muse cập nhật trạng thái"),
])
def test_decided_wait_reason_mapping(store, blocker, next_step, stage, expected):
    store.upsert_lane("lane-x", title="L", status="blocked", blocker=blocker,
                      next_step=next_step, stage=stage)
    d, = store.sweep_auto_decisions()
    store.ack_decision(d["id"])
    card = _assert_decided(_board(store), "lane-x")
    assert card["wait_reason"] == expected
    low = _board(store, include_previews=False)
    col, lc = _find(low, "lane-x")
    assert col == "waiting" and lc["decidable"] is False
    assert lc["wait_reason"] == "Đã chốt — đang chờ Muse cập nhật trạng thái"
    assert "TEXT" not in lc["wait_reason"]


def test_task_wait_reason_and_low_tier_hide_approval_note(store):
    task_id = _waiting_task(store)          # approval_note "cần anh duyệt merge"
    d, = store.sweep_auto_decisions()
    store.ack_decision(d["id"])
    card = _assert_decided(_board(store), task_id)
    assert card["wait_reason"] == "Đã chốt — đang chờ xử lý: cần anh duyệt merge"
    low = _board(store, include_previews=False)
    _, lc = _find(low, task_id)
    assert lc["wait_reason"] == "Đã chốt — đang chờ Muse cập nhật trạng thái"
    assert lc["blocker"] is None
    assert "cần anh duyệt merge" not in json.dumps(low, ensure_ascii=False)


def test_record_decision_never_twice_for_an_answered_question(store):
    store.set_auto_decision(False)
    task_id = _waiting_task(store)
    store.upsert_lane("lane-blk", title="L", status="blocked", blocker="chờ deploy")
    d, _ = store.record_decision("task", task_id, "approve", note="làm")
    dl, _ = store.record_decision("lane", "lane-blk", "reject")
    store.ack_decision(d["id"])
    store.ack_decision(dl["id"])
    for kind, ref, first in (("task", task_id, d), ("lane", "lane-blk", dl)):
        for choice in ("approve", "reject"):
            again, created = store.record_decision(kind, ref, choice, note="tab cũ")
            assert created is False and again["id"] == first["id"]
            assert again["decision"] == first["decision"] and again["note"] == first["note"]
    assert len(store.list_decisions(pending_only=False)) == 2
    # An acked AUTO decision counts the same.
    store.upsert_lane("lane-auto", title="A", status="blocked", blocker="b")
    store.set_auto_decision(True)
    auto = next(x for x in store.list_decisions() if x["ref_id"] == "lane-auto")
    store.ack_decision(auto["id"])
    again, created = store.record_decision("lane", "lane-auto", "reject")
    assert created is False and again["id"] == auto["id"] and again["decision"] == "approve"
    # New question: a new decision is accepted.
    store.set_auto_decision(False)
    store.upsert_lane("lane-blk", status="blocked", blocker="chờ rollout")
    d3, created = store.record_decision("lane", "lane-blk", "approve")
    assert created is True and d3["id"] != dl["id"]


def test_withdrawn_decision_does_not_block_a_manual_chot(store):
    task_id = _waiting_task(store)
    auto, = store.sweep_auto_decisions()
    store.set_auto_decision(False)
    d, created = store.record_decision("task", task_id, "reject")
    assert created is True and d["id"] != auto["id"]


def test_newest_withdrawn_over_older_acked_same_question_accepts_manual_chot(
        store, monkeypatch):
    # Board and record_decision must agree: the board looks at the NEWEST
    # decision only, so an older acked decision for the same fingerprint must
    # not swallow the owner's click when the newest one was withdrawn.
    clock = iter(range(1, 100))
    monkeypatch.setattr(muse_queue, "_now", lambda: NOW - 1000 + next(clock))
    store.set_auto_decision(False)
    store.upsert_lane("lane-loop", title="L", status="blocked", blocker="chờ deploy")
    manual, _ = store.record_decision("lane", "lane-loop", "approve")   # fp1
    store.ack_decision(manual["id"])
    store.upsert_lane("lane-loop", status="blocked", blocker="chờ rollout")  # fp2
    store.set_auto_decision(True)           # sweeps -> pending auto on fp2
    auto = next(x for x in store.list_decisions() if x["ref_id"] == "lane-loop")
    assert auto["auto"] is True
    store.set_auto_decision(False)          # withdraws it
    store.upsert_lane("lane-loop", status="blocked", blocker="chờ deploy")   # back to fp1
    card = _assert_awaiting(_board(store), "lane-loop")
    assert card["decision"]["id"] == auto["id"] and card["decision"]["withdrawn"] is True
    rows = len(store.list_decisions(pending_only=False))
    d, created = store.record_decision("lane", "lane-loop", "reject")
    assert created is True and d["id"] not in (manual["id"], auto["id"])
    assert len(store.list_decisions(pending_only=False)) == rows + 1
    _assert_decided(_board(store), "lane-loop")
    # Newest acked on the same question still blocks a second chốt.
    store.ack_decision(d["id"])
    again, created = store.record_decision("lane", "lane-loop", "approve")
    assert created is False and again["id"] == d["id"] and again["decision"] == "reject"
    assert len(store.list_decisions(pending_only=False)) == rows + 1


def test_long_title_and_blocker_still_match_after_clip(store):
    long_title = "T" * 290                  # store max 300; card clips to 160
    long_blocker = "chờ deploy " + "B" * 600
    store.upsert_lane("lane-long", title=long_title, status="blocked", blocker=long_blocker)
    task = store.submit("p", title=long_title)
    store.claim_next()
    store.set_status(task["id"], "waiting_approval", approval_note="N" * 900)
    for d in store.sweep_auto_decisions():
        store.ack_decision(d["id"])
    p = _board(store)
    for ref in ("lane-long", task["id"]):
        card = _assert_decided(p, ref)
        assert len(card["title"]) <= 160
    assert store.sweep_auto_decisions() == []


def test_null_fingerprint_legacy_decision_matches_on_status_and_title(store):
    import sqlite3
    store.set_auto_decision(False)
    same = _waiting_task(store)
    moved = _waiting_task(store)
    for ref in (same, moved):
        d, _ = store.record_decision("task", ref, "approve")
        store.ack_decision(d["id"])
    db = store.path
    conn = sqlite3.connect(db)
    conn.execute("UPDATE owner_decisions SET fingerprint=NULL")
    conn.execute("UPDATE owner_decisions SET card_title='Tiêu đề cũ' WHERE ref_id=?", (moved,))
    conn.commit()
    conn.close()
    p = _board(store)
    _assert_decided(p, same)
    _assert_awaiting(p, moved)
    again, created = store.record_decision("task", same, "reject")
    assert created is False and again["decision"] == "approve"
    _, created = store.record_decision("task", moved, "approve")
    assert created is True


def test_html_decided_text_and_local_hide_after_post():
    assert "Thẻ đã chốt chuyển sang Đang chờ kèm lý do" in ACTIVITY_HTML
    assert "var pendingLocal = !!decided[key];" in ACTIVITY_HTML
    # Local decision is dropped only once the server payload is no longer
    # decidable (a stale payload with the same decision keeps buttons hidden).
    assert ("c.decision.id === decided[key].id && !c.decidable) delete decided[key];"
            in ACTIVITY_HTML)
    assert "unlocks the card" not in ACTIVITY_HTML
    assert "innerHTML" not in ACTIVITY_HTML
