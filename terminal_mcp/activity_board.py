"""Activity board: ONE screen answering "what needs me, what is running,
what is waiting, what just finished" across every work source the owner has.

Owner decision 2026-12-24 (/dashboard/activity): one page inside the
existing dashboard, no new port/server. Sources, each failure-isolated:

  * Muse tasks (muse_queue.MuseTaskStore.list_board_tasks) -- ChatGPT->Muse.
  * Muse lanes (MuseTaskStore.list_lanes) -- Muse pushes "what each of my
    lanes is doing" over SSH with ``terminal-mcp-muse-queue lane-upsert``.
  * Live sessions (LiveSessionMonitor.snapshot) -- REUSED as-is: the session
    state classification (RUNNING/WAITING/...) is the monitor's, never
    re-derived here.
  * Retired ChatGPT->Claude/Codex queue rows (queue_store.live_task_rows),
    which may be empty or stale in production; deduped against sessions.

``build_activity_payload`` is pure data in / data out so it is testable
without a server. A source that cannot be read becomes a line in
``source_errors``; the rest of the board still renders.

Privacy: prompts are untrusted, owner-sensitive content. With
``include_previews=False`` (role below operator) no card carries a summary
or detail -- only title/status -- and titles never fall back to prompt text.
Session cards' ``latest_output`` (screen lines) is withheld the same way.

Owner decisions: Muse task/lane cards carry their newest owner decision
(muse_queue owner_decisions table) and ``decidable`` when the "Chốt làm" /
"Chốt không làm" buttons apply. Clicks go to POST
/dashboard/api/activity/decision (dashboard.py).

Auto-chốt (owner delegation 2026-12-25 11:28, default ON): building the
payload first runs ``muse_store.sweep_auto_decisions()`` -- an eligible card
(task waiting_approval; lane waiting_approval/blocked) gets an approve
decision with source=auto, so it does not depend on the owner having the
page open (the Muse CLI ``decisions-list`` sweeps too). Failed tasks and
sessions waiting for input are never auto-decided; they carry ``auto_note``
saying so. ``auto_decision`` in the payload is the on/off state; the toggle
is POST /dashboard/api/activity/auto-decision.

Đang chờ shows only real waiting (owner decision 2026-12-24, phần C): each
card carries a plain-Vietnamese ``wait_reason``. Idle/offline/restricted/
unknown sessions quiet for over 24h are not carded -- ``hidden_sessions``
counts them per machine for one line linking /dashboard/live. Done or stale
lanes older than 48h leave the board. All of this is display filtering:
no DB row is deleted and no session is touched.
"""
from __future__ import annotations

import re
import time
import uuid
from typing import Any, Iterable
from urllib.parse import quote

from .muse_queue import card_fingerprint, decision_answers_card
from .terminal_wall import _epoch

COLUMNS = ("needs_owner", "running", "waiting", "done")

QUIET_SECONDS = 10 * 60          # running but silent this long -> "quiet"
LANE_STALE_SECONDS = 15 * 60     # lane heartbeat older -> never "running"
APPROVAL_OLD_SECONDS = 24 * 3600  # waiting_approval this old -> "cũ"
SESSION_RECENT_SECONDS = 3600    # idle/done session newer -> own card
# Idle/offline/restricted/unknown sessions quieter than this leave the board:
# only a per-machine count line ("hidden_sessions") remains, pointing at
# /dashboard/live. Display filter only -- no session is touched.
SESSION_HIDE_SECONDS = 24 * 3600
QUEUE_WINDOW_SECONDS = 48 * 3600
# A done lane, or a stale (heartbeat-silent) lane, older than this leaves the
# board. Display filter only -- muse_lanes rows are never deleted.
LANE_WINDOW_SECONDS = 48 * 3600
LIVE_PAGE_URL = "/dashboard/live"
# Muse's main chat. A lane whose chat_id is this UUID (or the literal
# "main") opens the main chat view (hatch://chat) rather than a thread.
MAIN_CHAT_ID = "0c4374fc-a8de-458e-8040-260371af33c6"
SUMMARY_CHARS = 200
DETAIL_CHARS = 4000
DETAIL_TAIL_LINES = 8
LATEST_OUTPUT_LINES = 3          # "Output mới nhất" on a session card
LATEST_OUTPUT_CHARS = 240        # per line; the card CSS also clamps

STATUS_LABELS = {
    # muse tasks
    "queued": "Đang xếp hàng",
    "claimed": "Muse đã nhận",
    "running": "Đang chạy",
    "waiting_approval": "Chờ anh duyệt",
    "done": "Xong",
    "failed": "Lỗi",
    "cancelled": "Đã hủy",
    # lanes
    "blocked": "Bị chặn",
    # sessions
    "RUNNING": "Đang chạy",
    "WAITING": "Chờ nhập",
    "ERROR": "Lỗi",
    "IDLE": "Rảnh",
    "DONE": "Xong",
    "OFFLINE": "Mất kết nối",
    "RESTRICTED": "Không có quyền đọc",
    "UNKNOWN": "Không rõ",
    # queue
    "QUEUED": "Đang xếp hàng",
    "PENDING": "Đang chờ",
    "BLOCKED": "Bị chặn",
    "FAILED": "Lỗi",
    "COMPLETED": "Xong",
}

_SESSION_GROUP_TITLES = {
    "IDLE": "{n} session idle cũ",
    "OFFLINE": "{n} session mất kết nối",
    "RESTRICTED": "{n} session không có quyền đọc",
    "UNKNOWN": "{n} session không rõ trạng thái",
}
_SESSION_GROUP_BADGES = {"OFFLINE": "offline", "RESTRICTED": "restricted", "UNKNOWN": "unknown"}
# "Why is this waiting?" -- one plain-Vietnamese line per Đang chờ card.
_SESSION_WAIT_REASONS = {
    "IDLE": "Session rảnh, chưa có việc mới",
    "DONE": "Session xong, chưa có việc mới",
    "OFFLINE": "Session mất kết nối",
    "RESTRICTED": "Không có quyền đọc session",
    "UNKNOWN": "Không rõ trạng thái session",
}
_HIDDEN_STATE_LABELS = {
    "IDLE": "idle", "OFFLINE": "mất kết nối",
    "RESTRICTED": "không có quyền đọc", "UNKNOWN": "không rõ trạng thái",
}


def _clip(text: Any, limit: int = SUMMARY_CHARS) -> str | None:
    if text is None:
        return None
    compact = " ".join(str(text).split())
    if not compact:
        return None
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _block(text: Any, limit: int = DETAIL_CHARS) -> str | None:
    if text is None:
        return None
    value = str(text).strip()
    if not value:
        return None
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _join(*parts: Any) -> str | None:
    kept = [str(p) for p in parts if p]
    return _block("\n\n".join(kept)) if kept else None


def _card(*, kind: str, source_label: str, title: str, status: str,
          now: float, last_activity_at: float | None, machine: str | None = None,
          session: str | None = None, summary: str | None = None,
          detail: str | None = None, badges: Iterable[str] = (),
          blocker: str | None = None, next_step: str | None = None,
          progress_latest: Any = None, ref_id: str | None = None,
          include_previews: bool = True, **extra: Any) -> dict[str, Any]:
    card = {
        "kind": kind,
        "source_label": source_label,
        "machine": machine,
        "session": session,
        "title": title,
        "summary": summary if include_previews else None,
        "detail": detail if include_previews else None,
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "last_activity_at": last_activity_at,
        "age_seconds": round(max(0.0, now - last_activity_at), 1)
        if last_activity_at is not None else None,
        "badges": list(badges),
        "blocker": blocker,
        "next_step": next_step,
        "progress_latest": progress_latest,
        "ref_id": ref_id,
    }
    card.update(extra)
    return card


# -- Muse tasks ---------------------------------------------------------------

# Internal, never in the payload (popped by _attach_decisions): the RAW
# values a decision is matched against. Card title/blocker are clipped for
# display (160/300 chars), so the fingerprint must come from the row itself
# -- the same muse_queue.card_fingerprint the store writes -- or a long
# title would look like a "new question" and bring the buttons back.
_BASIS_KEY = "_decision_basis"


def _decision_basis(kind: str, row: dict[str, Any], question_col: str) -> dict[str, Any]:
    status = row.get("status")
    return {_BASIS_KEY: {
        "fingerprint": card_fingerprint(kind, status, row.get(question_col), row.get("title")),
        "status": status, "title": row.get("title"),
        # wait_reason keyword source (raw, never shown as-is).
        "question": row.get(question_col), "next_step": row.get("next_step"),
        "stage": row.get("stage")}}


def _muse_task_cards(tasks: list[dict[str, Any]], now: float,
                     include_previews: bool) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for task in tasks:
        status = str(task.get("status") or "")
        updated = _epoch(task.get("updated_at"))
        heartbeat = _epoch(task.get("heartbeat_at"))
        latest = max([t for t in (updated, heartbeat) if t is not None], default=None)
        badges: list[str] = []
        if status == "waiting_approval":
            column = "needs_owner"
            if updated is not None and now - updated > APPROVAL_OLD_SECONDS:
                badges.append("cũ")
        elif status == "queued":
            column = "waiting"
        elif status in ("running", "claimed"):
            column = "running"
            if latest is not None and now - latest > QUIET_SECONDS:
                badges.append("quiet")
        elif status == "failed":
            column = "needs_owner"
        elif status in ("done", "cancelled"):
            column = "done"
        else:
            continue
        task_id = task.get("id") or task.get("task_id")
        title = _clip(task.get("title"), 160)
        if not title:
            title = (_clip(task.get("prompt"), 120) if include_previews else None) \
                or f"Muse task {task_id}"
        progress = task.get("progress_latest")
        if not include_previews:
            progress = None  # progress notes are task content, same tier as result_md
        blocker = None
        if status == "failed":
            blocker = _clip(task.get("error"), 300) if include_previews else "Task lỗi"
        elif status == "waiting_approval":
            blocker = _clip(task.get("approval_note"), 300) if include_previews \
                else "Chờ anh duyệt"
        out.append((column, _card(
            kind="muse_task", source_label="ChatGPT → Muse", machine=None, session="muse",
            title=title, status=status, now=now, last_activity_at=latest,
            summary=_clip(task.get("prompt")),
            detail=_join(task.get("prompt"),
                         task.get("context") and f"Bối cảnh: {task.get('context')}",
                         task.get("acceptance") and f"Nghiệm thu: {task.get('acceptance')}",
                         task.get("limits") and f"Giới hạn: {task.get('limits')}",
                         task.get("result_md") and f"Kết quả:\n{task.get('result_md')}",
                         task.get("error") and f"Lỗi: {task.get('error')}"),
            badges=badges, blocker=blocker, progress_latest=progress, ref_id=task_id,
            include_previews=include_previews,
            wait_reason="Chờ Muse nhận" if status == "queued" else None,
            waiting_since=updated,
            **_decision_basis("task", task, "approval_note"))))
    return out


# -- Muse lanes ---------------------------------------------------------------

def lane_chat_url(chat_id: Any) -> str | None:
    """"↗ Mở chat Muse" target for a lane. Re-validated here (defense in
    depth: the DB may be hand-edited) -- only "main"/MAIN_CHAT_ID or a real
    UUID produce a link; anything else gives None (no button)."""
    if not isinstance(chat_id, str):
        return None
    value = chat_id.strip()
    if not value:
        return None
    if value == "main":
        return "hatch://chat"
    try:
        canonical = str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None
    if canonical == MAIN_CHAT_ID:
        return "hatch://chat"
    return "hatch://thread/" + canonical


def _lane_cards(lanes: list[dict[str, Any]], now: float,
                include_previews: bool) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for lane in lanes:
        status = str(lane.get("status") or "")
        heartbeat = _epoch(lane.get("heartbeat_at"))
        updated = _epoch(lane.get("updated_at"))
        latest = max([t for t in (heartbeat, updated) if t is not None], default=None)
        badges: list[str] = []
        wait_reason = None
        age = None if latest is None else now - latest
        if status in ("waiting_approval", "blocked"):
            column = "needs_owner"
        elif status == "running":
            if age is None or age > LANE_STALE_SECONDS:
                # A lane Muse stopped reporting on is NOT running, however
                # it last described itself.
                if age is not None and age > LANE_WINDOW_SECONDS:
                    continue  # silent for 2 days: off the board (row kept)
                column = "waiting"
                badges.append("stale")
                wait_reason = (f"Lane im {_age_text(age)}" if age is not None
                               else "Lane chưa từng báo heartbeat")
            else:
                column = "running"
        elif status == "done":
            if age is not None and age > LANE_WINDOW_SECONDS:
                continue  # finished more than 48h ago: off "Xong gần đây"
            column = "done"
        else:
            continue
        lane_id = lane.get("id") or lane.get("lane_id")
        title = _clip(lane.get("title"), 160) or f"Lane {lane_id}"
        stage = _clip(lane.get("stage"), 120)
        out.append((column, _card(
            kind="muse_lane", source_label="Muse lane", machine=None,
            session=_clip(lane.get("chat"), 120),
            title=title, status=status, now=now, last_activity_at=latest,
            summary=stage, detail=_join(stage and f"Giai đoạn: {stage}", lane.get("detail")),
            badges=badges, blocker=_clip(lane.get("blocker"), 300),
            next_step=_clip(lane.get("next_step"), 300), ref_id=lane_id,
            include_previews=include_previews, wait_reason=wait_reason,
            waiting_since=updated,
            # Only "hatch://chat" / "hatch://thread/<uuid>" -- see
            # lane_chat_url; the JS re-checks the prefix before linking.
            chat_url=lane_chat_url(lane.get("chat_id")),
            **_decision_basis("lane", lane, "blocker"))))
    return out


# -- live sessions ------------------------------------------------------------

def _session_activity(entry: dict[str, Any]) -> float | None:
    times = [t for t in (entry.get("last_activity_at"), entry.get("finished_at"),
                         entry.get("activated_at"), entry.get("created_at"))
             if isinstance(t, (int, float))]
    return max(times) if times else None


def _session_task_ids(entry: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    task = entry.get("task") if isinstance(entry.get("task"), dict) else None
    current = entry.get("current_task") if isinstance(entry.get("current_task"), dict) else None
    for value in ((task or {}).get("id"), (current or {}).get("task_id")):
        if value:
            ids.add(str(value))
    return ids


def _session_title(entry: dict[str, Any], include_previews: bool) -> str:
    current = entry.get("current_task") if isinstance(entry.get("current_task"), dict) else {}
    task = entry.get("task") if isinstance(entry.get("task"), dict) else {}
    # current_task.summary is already withheld by the monitor for low roles.
    if current.get("summary"):
        return _clip(current["summary"], 160) or ""
    # A supervised task's "title" is its first prompt step: prompt-derived.
    if task.get("title") and (include_previews or task.get("kind") != "supervised"):
        return _clip(task["title"], 160) or ""
    agent = entry.get("agent") or "session"
    return f"{agent} · {entry.get('session') or '?'}"


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f]")
# Box-drawing / block elements: TUI frames (Claude/Codex input boxes, rules).
_FRAME_CHARS = "".join(chr(c) for c in range(0x2500, 0x25A0))
# Spinner glyphs agents print while thinking; a line of only these (plus
# punctuation) says nothing.
_SPINNER_CHARS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⠁⠂⠄⡀⢀⠠⠐⠈✻✽✢✶✳·*|/\\-—–•◐◓◑◒"
_NOISE_STRIP = _FRAME_CHARS + _SPINNER_CHARS + " \t.:>…"


def _latest_output(lines: Iterable[Any], limit: int = LATEST_OUTPUT_LINES) -> list[str]:
    """The last ``limit`` meaningful screen lines, oldest first.

    Dropped (conservatively -- only lines that carry no text at all):
    blank lines, lines made only of box-drawing/frame glyphs, spinner
    glyphs, or bare prompt marks (``>``). A framed text line
    (``│ text │``) keeps its text with the frame trimmed. ANSI escapes and
    control characters are removed. Each kept line is clipped."""
    kept: list[str] = []
    for raw in lines or []:
        text = _ANSI_RE.sub("", str(raw)).rstrip()
        if not text.strip(_NOISE_STRIP):
            continue
        text = text.strip(_FRAME_CHARS + " \t")
        if not text:
            continue
        if len(text) > LATEST_OUTPUT_CHARS:
            text = text[: LATEST_OUTPUT_CHARS - 1] + "…"
        kept.append(text)
    return kept[-limit:] if limit > 0 else []


def session_open_url(entry: dict[str, Any]) -> str | None:
    """Same deep link as /dashboard/live's "↗ Mở session" button:
    ``/dashboard#`` + encodeURIComponent(qualified || session)."""
    target = entry.get("qualified") or entry.get("session")
    if not target:
        return None
    return "/dashboard#" + quote(str(target), safe="-_.!~*'()")


def _session_card(entry: dict[str, Any], column_status: str, now: float,
                  include_previews: bool, badges: list[str],
                  wait_reason: str | None = None) -> dict[str, Any]:
    task = entry.get("task") if isinstance(entry.get("task"), dict) else {}
    preview = entry.get("last_input_preview") if include_previews else None
    lines = [ln for ln in (entry.get("lines") or []) if str(ln).strip()]
    summary = _clip(preview) or _clip(task.get("summary"))
    tail = "\n".join(str(ln) for ln in lines[-DETAIL_TAIL_LINES:]) if lines else None
    detail = _join(preview and f"Yêu cầu gần nhất: {preview}",
                   task.get("summary") and f"Task: {task.get('summary')}",
                   entry.get("reason") and f"Trạng thái: {entry.get('reason')}",
                   tail and f"Màn hình cuối:\n{tail}")
    completion = entry.get("completion") if isinstance(entry.get("completion"), dict) else None
    return _card(
        kind="session", source_label=f"Session {entry.get('agent') or ''}".strip(),
        machine=entry.get("node_name") or entry.get("node_id"),
        session=entry.get("session"),
        title=_session_title(entry, include_previews), status=column_status, now=now,
        last_activity_at=_session_activity(entry), summary=summary, detail=detail,
        badges=badges, blocker=_clip(entry.get("blocker"), 300),
        next_step=None,
        progress_latest=({"ts": None, "note": _clip(completion.get("summary"), 300)}
                         if completion and completion.get("summary") and include_previews
                         else None),
        ref_id=entry.get("key"), include_previews=include_previews,
        branch=entry.get("branch"), repo=entry.get("repo"),
        # Screen output is session content: same tier as detail/summary.
        latest_output=(_latest_output(entry.get("lines") or []) or None)
        if include_previews else None,
        # A plain in-app link; carries only the session name the card's
        # own `session`/`ref_id` already show, and /dashboard re-guards.
        open_url=session_open_url(entry),
        wait_reason=wait_reason,
        waiting_since=_session_activity(entry))


def _session_cards(snapshot: dict[str, Any], now: float, include_previews: bool
                   ) -> tuple[list[tuple[str, dict[str, Any]]], set[str],
                              dict[tuple[str, str], int]]:
    """Cards for live sessions, the task ids they cover, and the count of
    sessions hidden as old (``(machine, state) -> n``).

    Age = now - newest of last_activity_at / finished_at / activated_at /
    created_at (``_session_activity``). An idle/done session older than
    SESSION_RECENT_SECONDS is grouped per machine; an idle/done/offline/
    restricted/unknown one older than SESSION_HIDE_SECONDS is not shown at
    all, only counted. A session with no timestamp at all cannot be proven
    old and stays grouped as before; an ``active`` idle session keeps its
    own card whatever its age."""
    out: list[tuple[str, dict[str, Any]]] = []
    seen_task_ids: set[str] = set()
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    hidden: dict[tuple[str, str], int] = {}

    def park(node: str, key_state: str, entry: dict[str, Any], activity: float | None) -> None:
        if activity is not None and now - activity > SESSION_HIDE_SECONDS:
            hidden[(node, key_state)] = hidden.get((node, key_state), 0) + 1
        else:
            groups.setdefault((node, key_state), []).append(entry)

    for entry in snapshot.get("sessions") or []:
        if not isinstance(entry, dict):
            continue
        seen_task_ids |= _session_task_ids(entry)
        state = str(entry.get("state") or "UNKNOWN").upper()
        activity = _session_activity(entry)
        if state == "RUNNING":
            badges = []
            last = entry.get("last_activity_at")
            if isinstance(last, (int, float)) and now - last > QUIET_SECONDS:
                badges.append("quiet")
            out.append(("running", _session_card(entry, state, now, include_previews, badges)))
        elif state in ("WAITING", "ERROR"):
            out.append(("needs_owner", _session_card(
                entry, state, now, include_previews, [],
                "Session chờ nhập" if state == "WAITING" else None)))
        elif state in ("IDLE", "DONE"):
            recent = activity is not None and now - activity <= SESSION_RECENT_SECONDS
            if recent or entry.get("active"):
                out.append(("waiting", _session_card(entry, state, now, include_previews, [],
                                                     _SESSION_WAIT_REASONS[state])))
            else:
                node = str(entry.get("node_name") or entry.get("node_id") or "?")
                park(node, "IDLE", entry, activity)
        else:  # OFFLINE / RESTRICTED / UNKNOWN / anything new
            node = str(entry.get("node_name") or entry.get("node_id") or "?")
            key_state = state if state in _SESSION_GROUP_TITLES else "UNKNOWN"
            park(node, key_state, entry, activity)

    for (node, state), entries in sorted(groups.items()):
        members = []
        for entry in entries:
            activity = _session_activity(entry)
            members.append({"session": entry.get("session"),
                            "age_seconds": round(now - activity, 1) if activity else None})
        members.sort(key=lambda m: (m["age_seconds"] is None, m["age_seconds"] or 0))
        newest = max([a for a in (_session_activity(e) for e in entries) if a is not None],
                     default=None)
        badges = [_SESSION_GROUP_BADGES[state]] if state in _SESSION_GROUP_BADGES else ["cũ"]
        title = _SESSION_GROUP_TITLES[state].format(n=len(entries))
        listing = "\n".join(f"{m['session']} — {_age_text(m['age_seconds'])}" for m in members)
        out.append(("waiting", _card(
            kind="session_group", source_label="Sessions", machine=node, session=None,
            title=title, status=state, now=now, last_activity_at=newest,
            summary=None, detail=listing, badges=badges, ref_id=f"{node}:{state}",
            include_previews=include_previews, members=members,
            wait_reason=_SESSION_WAIT_REASONS.get(state), waiting_since=newest)))

    for node in snapshot.get("unreachable_nodes") or []:
        if not isinstance(node, dict):
            continue
        name = node.get("node_name") or node.get("node_id") or "?"
        out.append(("waiting", _card(
            kind="node", source_label="Node", machine=name, session=None,
            title=f"Node {name} không liên lạc được", status="OFFLINE", now=now,
            last_activity_at=None, badges=["offline"],
            blocker=_clip(node.get("status"), 80), ref_id=f"node:{node.get('node_id')}",
            include_previews=include_previews, wait_reason="Node không liên lạc được",
            waiting_since=None)))
    return out, seen_task_ids, hidden


def hidden_sessions_summary(hidden: dict[tuple[str, str], int]) -> dict[str, Any]:
    """The single line that replaces every old idle/offline session on the
    board, e.g. "12 session idle cũ trên DELL, M910 — xem trang Live"."""
    total = sum(hidden.values())
    by_machine = [{"machine": m, "state": s, "count": n} for (m, s), n in sorted(hidden.items())]
    text = None
    if total:
        machines = ", ".join(sorted({m for m, _ in hidden}))
        states: dict[str, int] = {}
        for (_, s), n in hidden.items():
            states[s] = states.get(s, 0) + n
        if len(states) == 1:
            what = f"session {_HIDDEN_STATE_LABELS.get(next(iter(states)), 'khác')} cũ"
        else:
            parts = ", ".join(f"{n} {_HIDDEN_STATE_LABELS.get(s, s)}"
                              for s, n in sorted(states.items(), key=lambda kv: -kv[1]))
            what = f"session cũ ({parts})"
        text = f"{total} {what} trên {machines} — xem trang Live"
    return {"count": total, "older_than_seconds": SESSION_HIDE_SECONDS,
            "by_machine": by_machine, "text": text, "link": LIVE_PAGE_URL}


def _age_text(age: float | None) -> str:
    if age is None:
        return "không rõ"
    minutes = int(age // 60)
    if minutes < 60:
        return f"{minutes} phút"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} giờ"
    return f"{hours // 24} ngày"


# -- retired queue ------------------------------------------------------------

_QUEUE_COLUMNS = {
    "QUEUED": "waiting", "PENDING": "waiting",
    "RUNNING": "running",
    "BLOCKED": "needs_owner", "FAILED": "needs_owner",
    "COMPLETED": "done",
}


def _queue_cards(rows: list[dict[str, Any]], now: float, include_previews: bool,
                 seen_task_ids: set[str]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        task_id = str(row.get("id") or "")
        if task_id and task_id in seen_task_ids:
            continue  # already on the board as its session's card
        status = str(row.get("status") or "").upper()
        column = _QUEUE_COLUMNS.get(status)
        if column is None:
            continue
        times = [_epoch(row.get(k)) for k in ("updated_at", "completed_at", "started_at",
                                              "created_at")]
        latest = max([t for t in times if t is not None], default=None)
        if latest is None or now - latest > QUEUE_WINDOW_SECONDS:
            continue
        title = _clip(row.get("title"), 160)
        if not title:
            title = (_clip(row.get("prompt"), 120) if include_previews else None) \
                or f"Queue task {task_id}"
        out.append((column, _card(
            kind="queue_task", source_label="ChatGPT → queue",
            machine=row.get("execution_node_id") or row.get("node_id"),
            session=row.get("execution_session") or row.get("session"),
            title=title, status=status, now=now, last_activity_at=latest,
            summary=_clip(row.get("prompt")),
            detail=_join(row.get("prompt"),
                         row.get("last_error") and f"Lỗi: {row.get('last_error')}"),
            blocker=(_clip(row.get("last_error"), 300) if column == "needs_owner" else None),
            ref_id=task_id or None, include_previews=include_previews,
            wait_reason={"QUEUED": "Chờ tới lượt chạy",
                         "PENDING": "Chờ điều kiện để chạy"}.get(status),
            waiting_since=_epoch(row.get("updated_at")) or latest)))
    return out


# -- owner decisions ------------------------------------------------------------

_DECISION_CARD_KINDS = {"muse_task": "task", "muse_lane": "lane"}
# Mirrors muse_queue.DECIDABLE_STATUSES (the server re-checks on POST).
_DECIDABLE = {"task": ("waiting_approval",), "lane": ("waiting_approval", "blocked")}


def public_decision(d: dict[str, Any], include_previews: bool) -> dict[str, Any]:
    return {
        "id": d.get("id"),
        "decision": d.get("decision"),
        "decided_at": d.get("decided_at_ts"),
        "pending": bool(d.get("pending")),
        "acked_at": d.get("acked_at_ts"),
        "source": d.get("source") or "manual",
        "auto": d.get("source") == "auto",
        "withdrawn": bool(d.get("withdrawn")),
        "withdrawn_at": d.get("withdrawn_at_ts"),
        # Owner-written note and the decider's identity: operator tier only.
        "note": d.get("note") if include_previews else None,
        "decided_by": d.get("decided_by") if include_previews else None,
        "ack_note": d.get("ack_note") if include_previews else None,
    }


def decision_is_current(found: dict[str, Any] | None, basis: dict[str, Any]) -> bool:
    """Has the card's CURRENT question already been decided?

    * pending (not acked; a withdrawn one is never pending): yes, whatever
      the fingerprint -- the pending unique index blocks a second one and
      the owner must not be asked again;
    * acked, not withdrawn, same question (fingerprint; NULL-fingerprint
      legacy rows: status + title, see muse_queue.decision_answers_card):
      yes;
    * withdrawn (auto switched off before Muse acked), a changed question,
      or no decision at all: no -- the card awaits the owner."""
    if not found:
        return False
    if found.get("pending"):
        return True
    if found.get("withdrawn"):
        return False
    return decision_answers_card(found, basis["fingerprint"], basis["status"],
                                 basis["title"])


_WAIT_BUNDLE = re.compile(r"bundle|cổng quyền|cong quyen", re.I)
_WAIT_EVIDENCE = re.compile(
    r"bằng chứng|bang chung|evidence|report|báo cáo|bao cao|verify|nghiệm thu|nghiem thu",
    re.I)
_WAIT_PRIVATE = re.compile(r"chốt riêng|chot rieng|ngoài trang|ngoai trang", re.I)


def decided_wait_reason(found: dict[str, Any], basis: dict[str, Any],
                        include_previews: bool) -> str:
    """Plain-Vietnamese "đang chờ gì" for a card whose question is decided.
    Below operator tier no blocker / next_step text (nor anything derived
    from it) is used -- the same tier as a task card's blocker."""
    if found.get("pending"):
        reason = "Đã chốt — đang chờ Muse xử lý"
        step = _clip(basis.get("next_step"), 160) if include_previews else None
        return f"{reason} · bước tiếp: {step}" if step else reason
    if not include_previews:
        return "Đã chốt — đang chờ Muse cập nhật trạng thái"
    text = " ".join(str(basis.get(k) or "") for k in ("question", "next_step", "stage"))
    if _WAIT_BUNDLE.search(text):
        return "Đã chốt — đang chờ xác nhận bundle trong Muse"
    if _WAIT_EVIDENCE.search(text):
        return "Đã chốt — đang chờ bằng chứng/báo cáo"
    if _WAIT_PRIVATE.search(text):
        return "Đã chốt — đang chờ chốt riêng trong Muse"
    step = _clip(basis.get("next_step"), 160)
    if step:
        return f"Đã chốt — đang chờ: {step}"
    blocker = _clip(basis.get("question"), 160)
    if blocker:
        return f"Đã chốt — đang chờ xử lý: {blocker}"
    return "Đã chốt — đang chờ Muse cập nhật trạng thái"


def _attach_decisions(placed: list[tuple[str, dict[str, Any]]],
                      decisions: dict[tuple[str, str], dict[str, Any]],
                      include_previews: bool) -> list[tuple[str, dict[str, Any]]]:
    """Every Muse task/lane card gets ``decision`` (its newest owner
    decision or None) and ``decision_kind``. Returns the new placement.

    A card in a decidable status (task waiting_approval; lane
    waiting_approval/blocked) whose current question is already decided
    (decision_is_current) leaves "Cần anh chốt" for "Đang chờ", with no
    buttons and a ``wait_reason`` saying what it now waits for (owner
    2026-12-26: "đã chốt thì ẩn nút, hiện trạng thái đang chờ gì"). A card
    still awaiting the owner gets ``decidable=True`` -- only for
    operator-tier readers, the only ones the POST accepts."""
    out: list[tuple[str, dict[str, Any]]] = []
    for column, card in placed:
        kind = _DECISION_CARD_KINDS.get(card.get("kind"))
        if kind is None:
            out.append((column, card))
            continue
        basis = card.pop(_BASIS_KEY, None) or {}
        found = decisions.get((kind, str(card.get("ref_id"))))
        card["decision_kind"] = kind
        card["decision"] = public_decision(found, include_previews) if found else None
        awaiting = column == "needs_owner" and card.get("status") in _DECIDABLE[kind]
        if awaiting and basis and decision_is_current(found, basis):
            column = "waiting"
            awaiting = False
            card["status_label"] = "Đã chốt, đang chờ"
            card["wait_reason"] = decided_wait_reason(found, basis, include_previews)
            if not include_previews and kind == "task":
                card["blocker"] = None  # was the "Chờ anh duyệt" placeholder
        card["decidable"] = bool(include_previews and awaiting)
        out.append((column, card))
    return out


def _drop_internal(placed: list[tuple[str, dict[str, Any]]]) -> None:
    for _column, card in placed:
        card.pop(_BASIS_KEY, None)


# Needs-owner cards auto-chốt never touches, and why (shown on the card).
AUTO_NOTE_SESSION_WAITING = "Session đang chờ người nhập — auto chốt không áp dụng, cần anh nhập"
AUTO_NOTE_FAILED = "Task lỗi — auto chốt không áp dụng, cần anh xem"


def public_auto_state(state: dict[str, Any] | None, include_previews: bool) -> dict[str, Any]:
    if not state:
        return {"enabled": None, "available": False}
    return {
        "enabled": bool(state.get("enabled")),
        "available": True,
        "default": bool(state.get("default")),
        "updated_at": state.get("updated_at_ts"),
        "updated_by": state.get("updated_by") if include_previews else None,
    }


def _attach_auto_notes(placed: list[tuple[str, dict[str, Any]]]) -> None:
    for column, card in placed:
        if column != "needs_owner":
            continue
        if card.get("kind") == "session" and card.get("status") == "WAITING":
            card["auto_note"] = AUTO_NOTE_SESSION_WAITING
        elif card.get("kind") == "muse_task" and card.get("status") == "failed":
            card["auto_note"] = AUTO_NOTE_FAILED


# -- assembly -----------------------------------------------------------------

def _err_text(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 300 else text[:299] + "…"


def _sort_columns(columns: dict[str, list[dict[str, Any]]]) -> None:
    def ts(card: dict[str, Any], key: str = "last_activity_at") -> float:
        value = card.get(key)
        return float(value) if isinstance(value, (int, float)) else 0.0

    # Waiting longest first; a card with no time sorts last.
    columns["needs_owner"].sort(key=lambda c: (
        not isinstance(c.get("waiting_since"), (int, float)), ts(c, "waiting_since")))
    columns["running"].sort(key=lambda c: -ts(c))
    columns["waiting"].sort(key=lambda c: (c.get("kind") in ("session_group", "node"), -ts(c)))
    columns["done"].sort(key=lambda c: -ts(c))


def build_activity_payload(*, muse_store: Any, live_snapshot: dict[str, Any] | None,
                           queue_rows: list[dict[str, Any]] | None = None,
                           queue_error: str | None = None, now: float | None = None,
                           include_previews: bool = True) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    errors: list[str] = []
    placed: list[tuple[str, dict[str, Any]]] = []

    auto_state: dict[str, Any] | None = None
    if muse_store is None:
        errors.append("muse_tasks: không đọc được (store unavailable)")
    else:
        # Auto-chốt first, so the cards below already show its decisions.
        # Failure-isolated like every source: the board still renders.
        sweep = getattr(muse_store, "sweep_auto_decisions", None)
        get_auto = getattr(muse_store, "get_auto_decision", None)
        if callable(sweep) and callable(get_auto):
            try:
                auto_state = get_auto()
                if auto_state.get("enabled"):
                    sweep()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"auto_decision: không chạy được ({_err_text(exc)})")
        try:
            tasks = muse_store.list_board_tasks(now)
            placed += _muse_task_cards(list(tasks or []), now, include_previews)
        except Exception as exc:  # noqa: BLE001 -- one source never blanks the board
            errors.append(f"muse_tasks: không đọc được ({_err_text(exc)})")
        try:
            lanes = muse_store.list_lanes()
            placed += _lane_cards(list(lanes or []), now, include_previews)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"muse_lanes: không đọc được ({_err_text(exc)})")

        latest_decisions = getattr(muse_store, "latest_decisions", None)
        if callable(latest_decisions):
            try:
                placed = _attach_decisions(placed, latest_decisions() or {},
                                           include_previews)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"owner_decisions: không đọc được ({_err_text(exc)})")
        _drop_internal(placed)

    seen_task_ids: set[str] = set()
    hidden: dict[tuple[str, str], int] = {}
    if live_snapshot is None:
        errors.append("live_sessions: không đọc được (no snapshot)")
    else:
        try:
            session_cards, seen_task_ids, hidden = _session_cards(
                live_snapshot, now, include_previews)
            placed += session_cards
        except Exception as exc:  # noqa: BLE001
            errors.append(f"live_sessions: không đọc được ({_err_text(exc)})")
        if live_snapshot.get("error"):
            errors.append(f"live_sessions: không đọc được ({live_snapshot.get('error')}: "
                          f"{live_snapshot.get('detail') or ''})")
        for err in live_snapshot.get("source_errors") or []:
            errors.append(f"live_sessions/{err}")

    if queue_error:
        errors.append(f"queue: không đọc được ({queue_error})")
    if queue_rows:
        try:
            placed += _queue_cards(list(queue_rows), now, include_previews, seen_task_ids)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"queue: không đọc được ({_err_text(exc)})")

    _attach_auto_notes(placed)
    columns: dict[str, list[dict[str, Any]]] = {name: [] for name in COLUMNS}
    for column, card in placed:
        columns[column].append(card)
    _sort_columns(columns)
    return {
        "generated_at": now,
        "columns": columns,
        "counts": {name: len(cards) for name, cards in columns.items()},
        # Old idle/offline sessions: counted here, not carded (UI: one line
        # under the Đang chờ column, linking to /dashboard/live).
        "hidden_sessions": hidden_sessions_summary(hidden),
        "source_errors": errors,
        "include_previews": include_previews,
        "auto_decision": public_auto_state(auto_state, include_previews),
        "read_only": True,
    }


def empty_payload(error: str, detail: str, now: float | None = None) -> dict[str, Any]:
    """What the route answers when the whole build failed: same shape, empty
    columns, never a blank 5xx page."""
    return {
        "generated_at": time.time() if now is None else now,
        "columns": {name: [] for name in COLUMNS},
        "counts": {name: 0 for name in COLUMNS},
        "hidden_sessions": hidden_sessions_summary({}),
        "source_errors": [f"activity: {error} ({detail})"],
        "error": error,
        "detail": detail,
        "read_only": True,
    }


ACTIVITY_HTML = r"""<!doctype html>
<html lang="vi"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tổng hợp hoạt động · Terminal MCP</title>
<style>
:root{--bg:#0f1115;--panel:#171a21;--card:#1e222b;--line:#2b303b;--text:#e6e8ee;
--muted:#9aa3b2;--accent:#6ea8fe;--warn:#f0b429;--bad:#ef6b6b;--ok:#5ccf8f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.act-wrap{padding:12px 16px 32px}
.act-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 16px;margin-bottom:10px}
.act-head h1{font-size:18px;margin:0}
.act-updated{color:var(--muted);font-size:13px}
.act-errors{background:#3a2a10;border:1px solid var(--warn);color:#ffd98a;border-radius:6px;
padding:6px 10px;margin:0 0 10px;font-size:13px}
.act-errors[hidden]{display:none}
.act-errors ul{margin:4px 0 0;padding-left:18px}
.act-board{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;align-items:start}
.act-col{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px;min-width:0}
.act-col h2{font-size:14px;margin:2px 4px 8px;display:flex;justify-content:space-between}
.act-col h2 .n{color:var(--muted);font-weight:400}
.act-col[data-col=needs_owner] h2{color:var(--warn)}
.act-col[data-col=running] h2{color:var(--accent)}
.act-col[data-col=done] h2{color:var(--ok)}
.act-empty{color:var(--muted);font-size:13px;padding:6px 4px}
.act-card{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px;
margin-bottom:8px;overflow-wrap:anywhere}
.act-src{color:var(--muted);font-size:12px}
.act-title{font-weight:600;margin:2px 0}
.act-summary{color:#c9ced8;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.act-meta{color:var(--muted);font-size:12px;margin-top:4px}
.act-badge{display:inline-block;font-size:11px;padding:0 6px;border-radius:9px;margin-right:4px;
background:#33394a;color:#dfe3ea}
.act-badge.b-stale,.act-badge.b-cũ{background:#5a3b10;color:#ffd98a}
.act-badge.b-quiet{background:#2b3b55;color:#b9d2ff}
.act-badge.b-offline,.act-badge.b-restricted,.act-badge.b-unknown{background:#4a2730;color:#ffb3bf}
.act-line{font-size:12px;margin-top:3px}
.act-line b{color:var(--muted);font-weight:500}
.act-card details{margin-top:4px}
.act-card summary{cursor:pointer;color:var(--accent);font-size:12px}
.act-card pre{white-space:pre-wrap;font-size:12px;background:#12151b;padding:6px;border-radius:4px;
max-height:320px;overflow:auto;margin:4px 0 0}
.act-out{margin-top:6px;background:#12151b;border:1px solid var(--line);border-radius:4px;
padding:4px 6px;font:12px/1.35 ui-monospace,SFMono-Regular,Menlo,monospace;min-width:0}
.act-out-h{color:var(--muted);font:11px system-ui,sans-serif;margin-bottom:2px}
.act-out-l{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#d6deeb}
.act-open{display:inline-block;margin-top:6px;padding:9px 12px;min-height:44px;line-height:24px;
border:1px solid var(--line);border-radius:6px;color:var(--accent);text-decoration:none;font-size:13px}
.act-dec{margin-top:8px;border-top:1px dashed var(--line);padding-top:6px}
.act-dec-in{width:100%;min-height:44px;resize:vertical;background:#12151b;color:var(--text);
border:1px solid var(--line);border-radius:6px;padding:6px;font:13px/1.35 system-ui,sans-serif}
.act-dec-btns{display:flex;gap:8px;margin-top:6px;flex-wrap:wrap}
.act-dec-b{flex:1 1 120px;min-height:44px;border-radius:6px;border:1px solid var(--line);
font:600 14px system-ui,sans-serif;cursor:pointer;color:#fff}
.act-dec-b.ok{background:#1f5a3a;border-color:#2f8a5a}
.act-dec-b.no{background:#5a2626;border-color:#8a3a3a}
.act-dec-b:disabled{opacity:.5;cursor:default}
.act-dec-done{font-weight:600;font-size:13px}
.act-dec-done.ok{color:var(--ok)}
.act-dec-done.no{color:var(--bad)}
.act-dec-note{font-size:12px;color:#c9ced8;margin-top:2px;white-space:pre-wrap}
.act-dec-err{font-size:12px;color:var(--bad);margin-top:4px}
.act-why{display:inline-block;font-size:12px;font-weight:600;color:var(--warn);margin:2px 0}
.act-auto{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;background:var(--panel);
border:1px solid var(--line);border-radius:8px;padding:6px 10px;margin:0 0 10px;font-size:13px}
.act-auto[hidden]{display:none}
.act-auto-b{min-height:44px;min-width:120px;border-radius:6px;border:1px solid var(--line);
font:600 14px system-ui,sans-serif;cursor:pointer;color:#fff;background:#33394a}
.act-auto-b.on{background:#1f5a3a;border-color:#2f8a5a}
.act-auto-b:disabled{opacity:.6;cursor:default}
.act-auto-st{font-weight:600}
.act-auto-st.on{color:var(--ok)}
.act-auto-st.off{color:var(--warn)}
.act-auto-help{color:var(--muted);font-size:12px;flex:1 1 260px}
.act-dec-done.auto{color:var(--ok)}
.act-dec-done.wd{color:var(--muted)}
.act-hidden{font-size:12px;color:var(--muted);padding:6px 4px 2px;border-top:1px dashed var(--line)}
.act-hidden[hidden]{display:none}
.act-hidden a{color:var(--accent);display:inline-block;min-height:44px;line-height:44px}
@media (max-width:900px){.act-board{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:640px){.act-board{grid-template-columns:1fr}.act-wrap{padding:8px}}
</style></head>
<body>
<div class="act-wrap">
  <div class="act-head">
    <h1>Tổng hợp hoạt động</h1>
    <span class="act-updated" id="act-updated">đang tải…</span>
  </div>
  <div class="act-auto" id="act-auto" hidden></div>
  <div class="act-errors" id="act-errors" hidden></div>
  <div class="act-board" id="act-board">
    <section class="act-col" data-col="needs_owner"><h2>Cần anh chốt <span class="n"></span></h2><div class="act-list"></div></section>
    <section class="act-col" data-col="running"><h2>Đang chạy <span class="n"></span></h2><div class="act-list"></div></section>
    <section class="act-col" data-col="waiting"><h2>Đang chờ <span class="n"></span></h2><div class="act-list"></div><div class="act-hidden" id="act-hidden" hidden></div></section>
    <section class="act-col" data-col="done"><h2>Xong gần đây <span class="n"></span></h2><div class="act-list"></div></section>
  </div>
</div>
<script>
(function(){
  "use strict";
  var API = "/dashboard/api/activity";
  var POLL_MS = 12000;
  var open = {};  // ref_id -> details open, kept across refreshes

  function el(tag, cls, text){
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }
  function pad(x){ return (x < 10 ? "0" : "") + x; }
  function clock(ts){
    var d = ts ? new Date(ts * 1000) : new Date();
    return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }
  function ago(sec){
    if (sec === null || sec === undefined) return "";
    var m = Math.floor(sec / 60);
    if (m < 1) return "vừa xong";
    if (m < 60) return m + " phút trước";
    var h = Math.floor(m / 60);
    if (h < 48) return h + " giờ trước";
    return Math.floor(h / 24) + " ngày trước";
  }
  function line(card, label, value){
    if (!value) return;
    var p = el("div", "act-line");
    p.appendChild(el("b", null, label + ": "));
    p.appendChild(document.createTextNode(String(value)));
    card.appendChild(p);
  }
  // Session card: newest meaningful screen lines + deep link to the
  // session screen (same target as /dashboard/live "↗ Mở session").
  // Session output is untrusted: textContent only.
  function renderSessionExtras(card, c){
    if (c.latest_output && c.latest_output.length){
      var box = el("div", "act-out");
      box.appendChild(el("div", "act-out-h", "Output mới nhất"));
      c.latest_output.forEach(function(t){ box.appendChild(el("div", "act-out-l", t)); });
      card.appendChild(box);
    }
    if (c.open_url && c.open_url.indexOf("/dashboard#") === 0){
      var a = el("a", "act-open", "↗ Mở màn hình session");
      a.href = c.open_url;
      card.appendChild(a);
    }
  }
  // Lane card: link to the Muse chat running this lane. Only the two
  // hatch:// shapes the server builds are accepted.
  function renderLaneExtras(card, c){
    var u = c.chat_url;
    if (typeof u === "string" &&
        (u === "hatch://chat" || u.indexOf("hatch://thread/") === 0)){
      var a = el("a", "act-open", "↗ Mở chat Muse");
      a.href = u;
      card.appendChild(a);
    }
  }
  // -- owner decisions ("Cần anh chốt") ---------------------------------
  var DECISION_API = "/dashboard/api/activity/decision";
  var NOTE_MAX = 500;
  var drafts = {};    // card key -> note being typed, survives re-render
  var sending = {};   // card key -> true while a POST is in flight
  var decided = {};   // card key -> decision returned by the POST
  var decErr = {};    // card key -> last error text
  var lastData = null;
  function hhmm(ts){
    var d = new Date(ts * 1000);
    return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
  function decisionText(d){
    var at = d.decided_at ? " lúc " + hhmm(d.decided_at) : "";
    if (d.auto && d.withdrawn) return "Auto chốt" + at + " đã rút lại (Auto chốt đang tắt)";
    if (d.auto) return "Đã auto chốt" + at + " theo ủy quyền của anh";
    var what = d.decision === "approve" ? "làm" : "không làm";
    return "Anh đã chốt: " + what + at;
  }
  function decisionClass(d){
    if (d.withdrawn) return "wd";
    if (d.auto) return "auto";
    return d.decision === "approve" ? "ok" : "no";
  }
  // -- auto-chốt toggle ---------------------------------------------------
  var AUTO_API = "/dashboard/api/activity/auto-decision";
  var autoSending = false;
  var autoErr = "";
  function renderAuto(data){
    var st = (data && data.auto_decision) || {};
    var box = document.getElementById("act-auto");
    box.replaceChildren();
    if (!st.available){ box.hidden = true; return; }
    box.hidden = false;
    var on = !!st.enabled;
    box.appendChild(el("b", null, "Auto chốt:"));
    box.appendChild(el("span", "act-auto-st " + (on ? "on" : "off"), on ? "Bật" : "Tắt"));
    var canSet = !!(data && data.include_previews);
    if (canSet){
      var b = el("button", "act-auto-b" + (on ? "" : " on"), on ? "Tắt auto chốt" : "Bật auto chốt");
      b.type = "button";
      b.disabled = autoSending;
      b.addEventListener("click", function(){ setAuto(!on); });
      box.appendChild(b);
    }
    box.appendChild(el("span", "act-auto-help", on
      ? "Thẻ Muse chờ duyệt (task chờ duyệt, lane bị chặn/chờ duyệt) tự chốt làm theo ủy quyền của anh 25/12/2026. Thẻ đã chốt chuyển sang Đang chờ kèm lý do; chỉ việc chưa chốt mới ở Cần anh chốt. Task lỗi và session chờ nhập vẫn cần anh. Tắt: quyết định auto Muse chưa xử lý sẽ được rút lại, nút bấm tay hiện lại."
      : "Đang tắt: thẻ chưa chốt ở Cần anh chốt chờ anh bấm tay; thẻ đã chốt ở Đang chờ kèm lý do. Bật lại: các thẻ đủ điều kiện được auto chốt ngay."));
    if (autoErr) box.appendChild(el("span", "act-dec-err", autoErr));
  }
  function setAuto(enabled){
    if (autoSending) return;
    autoSending = true;
    autoErr = "";
    if (lastData) renderAuto(lastData);
    fetch(AUTO_API, {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({enabled: !!enabled})
    }).then(function(r){
      return r.json().catch(function(){ return {}; }).then(function(j){
        if (!r.ok) throw new Error((j && j.error) || ("HTTP " + r.status));
        return j;
      });
    }).then(function(j){
      if (lastData && j.auto_decision) lastData.auto_decision = j.auto_decision;
    }).catch(function(e){
      autoErr = "Không đổi được: " + e.message;
    }).then(function(){
      autoSending = false;
      if (lastData) renderAuto(lastData);
      poll();
    });
  }
  function renderDecision(card, c){
    var key = c.decision_kind + ":" + c.ref_id;
    // Server caught up with what this tab POSTed: trust the server again.
    // The server decides placement: a card whose question is decided
    // (pending, or acked with the same fingerprint) comes back in "Đang
    // chờ" with decidable=false; only a NEW question (fingerprint changed,
    // or the auto decision was withdrawn) brings the buttons back.
    // Drop the local decision only once the server payload reflects it
    // (decidable falsy). A stale payload (tab opened before deploy/ack)
    // may carry the same decision yet decidable=true -- keep hiding then.
    if (decided[key] && c.decision && c.decision.id === decided[key].id && !c.decidable) delete decided[key];
    var d = decided[key] || c.decision;
    // Until the next poll, a decision this tab just got back (new, or the
    // existing one returned with created=false) hides the buttons.
    var pendingLocal = !!decided[key];
    var box = el("div", "act-dec");
    if (d){
      var shown = el("div", "act-dec-done " + decisionClass(d),
                     decisionText(d) + (d.pending || d.withdrawn ? "" : " · Muse đã xử lý"));
      box.appendChild(shown);
      if (d.note) box.appendChild(el("div", "act-dec-note", "Ghi chú: " + d.note));
    }
    var canDecide = c.decidable && !pendingLocal;
    if (!canDecide){
      if (d) card.appendChild(box);
      return;
    }
    var note = el("textarea", "act-dec-in");
    note.maxLength = NOTE_MAX;
    note.rows = 2;
    note.placeholder = "Ghi chú ngắn (không bắt buộc, tối đa " + NOTE_MAX + " ký tự)";
    note.value = drafts[key] || "";
    note.addEventListener("input", function(){ drafts[key] = note.value; });
    box.appendChild(note);
    var row = el("div", "act-dec-btns");
    var yes = el("button", "act-dec-b ok", "Chốt làm");
    var no = el("button", "act-dec-b no", "Chốt không làm");
    yes.type = no.type = "button";
    function send(choice){
      if (sending[key]) return;           // double click: one request only
      sending[key] = true;
      yes.disabled = no.disabled = note.disabled = true;
      delete decErr[key];
      fetch(DECISION_API, {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({kind: c.decision_kind, id: c.ref_id, decision: choice,
                              note: (note.value || "").slice(0, NOTE_MAX)})
      }).then(function(r){
        return r.json().catch(function(){ return {}; }).then(function(j){
          if (!r.ok) throw new Error((j && j.error) || ("HTTP " + r.status));
          return j;
        });
      }).then(function(j){
        decided[key] = j.decision;
        delete drafts[key];
      }).catch(function(e){
        decErr[key] = "Không gửi được: " + e.message;
      }).then(function(){
        delete sending[key];
        if (lastData) render(lastData);
        poll();
      });
    }
    yes.addEventListener("click", function(){ send("approve"); });
    no.addEventListener("click", function(){ send("reject"); });
    if (sending[key]) yes.disabled = no.disabled = note.disabled = true;
    row.appendChild(yes);
    row.appendChild(no);
    box.appendChild(row);
    if (decErr[key]) box.appendChild(el("div", "act-dec-err", decErr[key]));
    card.appendChild(box);
  }
  function renderCard(c){
    var card = el("div", "act-card");
    var where = [c.source_label, c.machine, c.session].filter(Boolean).join(" · ");
    card.appendChild(el("div", "act-src", where));
    card.appendChild(el("div", "act-title", c.title || "(không tiêu đề)"));
    if (c.wait_reason) card.appendChild(el("div", "act-why", c.wait_reason));
    if (c.auto_note) card.appendChild(el("div", "act-why", c.auto_note));
    if (c.summary) card.appendChild(el("div", "act-summary", c.summary));
    var meta = el("div", "act-meta");
    meta.appendChild(document.createTextNode(c.status_label || c.status || ""));
    var a = ago(c.age_seconds);
    if (a) meta.appendChild(document.createTextNode(" · hoạt động cuối " + a));
    card.appendChild(meta);
    if (c.badges && c.badges.length){
      var bs = el("div", "act-meta");
      c.badges.forEach(function(b){ bs.appendChild(el("span", "act-badge b-" + b, b)); });
      card.appendChild(bs);
    }
    line(card, "Chặn bởi", c.blocker);
    line(card, "Bước tiếp", c.next_step);
    if (c.progress_latest && c.progress_latest.note) line(card, "Tiến độ", c.progress_latest.note);
    if (c.kind === "session") renderSessionExtras(card, c);
    if (c.kind === "muse_lane") renderLaneExtras(card, c);
    if (c.decision_kind && c.ref_id) renderDecision(card, c);
    var body = c.detail;
    if (!body && c.members && c.members.length){
      body = c.members.map(function(m){
        return m.session + " — " + (m.age_seconds === null ? "không rõ" : ago(m.age_seconds));
      }).join("\n");
    }
    if (body){
      var det = el("details");
      var key = c.kind + ":" + (c.ref_id || c.title);
      if (open[key]) det.open = true;
      det.addEventListener("toggle", function(){ open[key] = det.open; });
      det.appendChild(el("summary", null, "Xem chi tiết"));
      det.appendChild(el("pre", null, body));
      card.appendChild(det);
    }
    return card;
  }
  function typing(){
    var a = document.activeElement;
    return !!(a && a.classList && a.classList.contains("act-dec-in"));
  }
  function render(data){
    lastData = data;
    renderAuto(data);
    var cols = (data && data.columns) || {};
    document.querySelectorAll(".act-col").forEach(function(sec){
      var name = sec.getAttribute("data-col");
      var list = sec.querySelector(".act-list");
      var cards = cols[name] || [];
      sec.querySelector(".n").textContent = String(cards.length);
      list.replaceChildren();
      if (!cards.length){ list.appendChild(el("div", "act-empty", "Không có việc nào")); return; }
      cards.forEach(function(c){ list.appendChild(renderCard(c)); });
    });
    // Old idle/offline sessions: one count line, never cards.
    var hs = (data && data.hidden_sessions) || {};
    var hbox = document.getElementById("act-hidden");
    hbox.replaceChildren();
    if (hs.count && hs.text){
      var link = el("a", null, hs.text);
      link.href = (hs.link && hs.link.indexOf("/dashboard/") === 0) ? hs.link : "/dashboard/live";
      hbox.appendChild(link);
      hbox.hidden = false;
    } else {
      hbox.hidden = true;
    }
    var errs = (data && data.source_errors) || [];
    var box = document.getElementById("act-errors");
    box.replaceChildren();
    if (errs.length){
      box.appendChild(el("div", null, "Một số nguồn không đọc được:"));
      var ul = el("ul");
      errs.forEach(function(e){ ul.appendChild(el("li", null, e)); });
      box.appendChild(ul);
      box.hidden = false;
    } else {
      box.hidden = true;
    }
    document.getElementById("act-updated").textContent =
      "cập nhật lúc " + clock(data && data.generated_at);
  }
  function poll(){
    fetch(API, {credentials: "same-origin", cache: "no-store"})
      .then(function(r){
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function(data){
        // Never rebuild the board under the owner's fingers: while a note
        // box has focus, keep the data and render on the next tick.
        if (typing()){ lastData = data; return; }
        render(data);
      })
      .catch(function(e){
        document.getElementById("act-updated").textContent =
          "lỗi tải lúc " + clock() + " (" + e.message + ")";
      });
  }
  poll();
  setInterval(poll, POLL_MS);
})();
</script>
</body></html>
"""
