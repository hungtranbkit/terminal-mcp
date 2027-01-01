"""Durable task queue for the ChatGPT -> Muse bridge (docs/MUSE_BRIDGE.md).

ChatGPT reaches this queue through the EXISTING terminal-mcp surface only:
the OpenAI tunnel -> chatgpt sidecar (8768, one tool ``terminal_turn``) ->
controller (8766) -> ``terminal_enqueue_task(session="muse", ...)``.
Muse drains it over SSH with the ``terminal-mcp-muse-queue`` CLI.
No new port, sidecar, tunnel or connector is involved.

The queue is deliberately NOT the retired tmux queue: a ``muse`` task is
never typed into a pane. It is a durable record Muse polls, claims
atomically, executes with its own tools/memory, and answers by writing
``result_md`` back for ChatGPT to read via ``task_status``.

Lifecycle: queued -> claimed -> running -> done | failed | cancelled,
with waiting_approval as a pause Muse sets when the task needs the
owner's explicit approval (merge/deploy/delete/post/spend). A claimed or
running task whose heartbeat goes stale (Muse poller died mid-task) is
requeued up to MAX_ATTEMPTS times, then failed -- never silently lost,
never claimed twice. waiting_approval never expires: the owner may take
as long as they take.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

MUSE_TARGET = "muse"
TASK_ID_PREFIX = "muse_"

STATUSES = ("queued", "claimed", "running", "waiting_approval",
            "done", "failed", "cancelled")
TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})
# Legal transitions Muse (or a cancel) may drive. queued->claimed happens
# only inside claim_next(); it is listed so the table reads as the full
# lifecycle, and set_status refuses it explicitly.
_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"claimed", "cancelled"}),
    "claimed": frozenset({"running", "waiting_approval", "done", "failed", "cancelled"}),
    "running": frozenset({"waiting_approval", "done", "failed", "cancelled"}),
    "waiting_approval": frozenset({"running", "done", "failed", "cancelled"}),
    "done": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

MAX_TITLE_CHARS = 300
MAX_PROMPT_CHARS = 20_000
MAX_FIELD_CHARS = 5_000          # context / acceptance / limits / approval_note
MAX_RESULT_CHARS = 50_000
MAX_ERROR_CHARS = 5_000
MAX_IDEMPOTENCY_KEY_CHARS = 200
MAX_PROGRESS_NOTE_CHARS = 500
MAX_PROGRESS_ENTRIES = 50       # oldest milestones drop off
# System milestones written on lifecycle transitions, so ChatGPT sees
# movement even when the worker forgets to log its own progress.
_STATUS_NOTES = {
    "queued": "queued: task received, waiting for Muse",
    "claimed": "claimed: Muse picked up the task",
    "running": "running: Muse is working on it",
    "waiting_approval": "waiting_approval: paused for the owner's decision in Muse",
    "done": "done: result recorded",
    "failed": "failed: see error",
    "cancelled": "cancelled",
}
MAX_OPEN_TASKS = 100             # queued+claimed+running+waiting_approval
# Muse lanes (/dashboard/activity). A lane is one line of work Muse is
# driving (a chat, a PR, a rollout); Muse upserts its status on each step.
LANE_STATUSES = ("running", "waiting_approval", "blocked", "done")
MAX_LANE_ID_CHARS = 200
MAX_LANE_SHORT_CHARS = 300       # title / chat / stage
OPEN_TASK_STATUSES = ("queued", "claimed", "running", "waiting_approval")
BOARD_DONE_WINDOW_SECONDS = 48 * 3600
# Owner decisions (/dashboard/activity "Chốt làm" / "Chốt không làm").
DECISION_KINDS = ("task", "lane")
DECISIONS = ("approve", "reject")
MAX_DECISION_NOTE_CHARS = 500
DECIDABLE_STATUSES = {"task": ("waiting_approval",),
                      "lane": ("waiting_approval", "blocked")}
HEARTBEAT_TTL_SECONDS = 1_800    # claimed/running with no heartbeat -> requeue
MAX_ATTEMPTS = 3
# Auto-chốt (owner delegation 2026-12-25 11:28: "gio auto het di"). Default
# ON; the owner can switch it off on /dashboard/activity or with the CLI.
# An auto decision replaces only the owner's DUYỆT click on the board for a
# card in DECIDABLE_STATUSES -- failed tasks and sessions waiting for input
# are never auto-decided (they are not in this table at all).
DECISION_SOURCES = ("manual", "auto")
AUTO_DECISION_SETTING = "auto_decision"
AUTO_DECIDED_BY = "auto (ủy quyền chủ 25/12/2026)"
AUTO_DECISION_NOTE = "Auto chốt theo ủy quyền chủ 25/12/2026"
AUTO_WITHDRAWN_BY = "auto-off"
AUTO_WITHDRAWN_NOTE = "Rút lại: Auto chốt đã tắt trước khi Muse xử lý"


def card_fingerprint(card_kind: str, status: Any, question: Any, title: Any) -> str:
    """Stable identity of "what the card is waiting on": status + the
    blocker (lane) / approval_note (task) + title. stage / next_step /
    heartbeats are deliberately left out -- they move on every upsert and
    must not make auto-chốt fire again for the same question."""
    def norm(v: Any) -> str:
        return " ".join(str(v).split()) if v is not None else ""

    raw = json.dumps([card_kind, norm(status), norm(question), norm(title)],
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _norm_text(v: Any) -> str:
    return " ".join(str(v).split()) if v is not None else ""


def decision_answers_card(decision: Any, fingerprint: str, status: Any,
                          title: Any) -> bool:
    """True when ``decision`` (a row/dict of owner_decisions) was about the
    card's CURRENT question, given the card's raw ``fingerprint`` /
    ``status`` / ``title``. Used by record_decision (no second chốt) and
    the activity board (decided card -> Đang chờ, no buttons) so both
    agree. A NULL fingerprint only exists on a legacy / hand-edited row
    (real writes always store one and old DBs were backfilled): fall back
    to the status + title recorded at decision time -- if those still
    match, the card has not visibly moved on, so it must not reappear as
    undecided; if they differ, it is a new question."""
    keys = set(decision.keys())

    def get(key: str) -> Any:
        return decision[key] if key in keys else None

    if get("fingerprint"):
        return get("fingerprint") == fingerprint
    return (_norm_text(get("card_status")) == _norm_text(status)
            and _norm_text(get("card_title")) == _norm_text(title))


def _card_question_column(card_kind: str) -> str:
    return "approval_note" if card_kind == "task" else "blocker"


class MuseQueueError(ValueError):
    """Validation / transition refusal with a stable machine-readable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def default_muse_db_path() -> Path:
    override = os.environ.get("TERMINAL_MCP_MUSE_DB")
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "muse_tasks.db"


def _now() -> float:
    return time.time()


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _check_text(name: str, value: Any, limit: int, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise MuseQueueError("INVALID_ARGUMENT", f"{name} is required")
        return None
    if not isinstance(value, str):
        raise MuseQueueError("INVALID_ARGUMENT", f"{name} must be a string")
    if required and not value.strip():
        raise MuseQueueError("INVALID_ARGUMENT", f"{name} must not be empty")
    if len(value) > limit:
        raise MuseQueueError(
            "INVALID_ARGUMENT", f"{name} is {len(value)} chars; limit is {limit}")
    if "\x00" in value:
        raise MuseQueueError("INVALID_ARGUMENT", f"{name} must not contain NUL")
    return value


# Literal chat_id meaning "Muse's main chat" (no thread UUID needed).
LANE_MAIN_CHAT = "main"


def _check_chat_id(value: Any) -> str | None:
    """Lane chat_id: None keeps, "" clears, else a UUID (stored canonical
    lowercase) or the literal "main". Anything else -- a free URL, junk
    text -- is rejected so the board never links somewhere unexpected."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise MuseQueueError("INVALID_ARGUMENT", "chat_id must be a string")
    value = value.strip()
    if value == "":
        return ""
    if value == LANE_MAIN_CHAT:
        return LANE_MAIN_CHAT
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise MuseQueueError(
            "INVALID_ARGUMENT",
            'chat_id must be a Muse chat UUID or "main"') from None


class MuseTaskStore:
    """SQLite-backed muse_tasks queue. One short connection per operation,
    WAL + busy_timeout, so the controller process and the SSH CLI process
    can share the file safely."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_muse_db_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            # DDL + migration under the write lock: on the first open after
            # a deploy the controller, the hook poller and a worker CLI can
            # construct the store concurrently; without BEGIN IMMEDIATE two
            # of them see the column missing and one ALTER dies with
            # "duplicate column name". The loser now waits on busy_timeout
            # and then sees the migrated schema.
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("""
                CREATE TABLE IF NOT EXISTS muse_tasks (
                    id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    source TEXT NOT NULL DEFAULT 'chatgpt',
                    title TEXT,
                    prompt TEXT NOT NULL,
                    context TEXT,
                    acceptance TEXT,
                    limits TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    claimed_at REAL,
                    heartbeat_at REAL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result_md TEXT,
                    error TEXT,
                    approval_note TEXT,
                    idempotency_key TEXT,
                    progress_json TEXT
                )""")
            # Additive migration: a muse_tasks.db created before progress
            # notes gains the column in place; existing tasks are kept and
            # an old-release CLI writing named columns still works.
                cols = {r[1] for r in conn.execute(
                    "PRAGMA table_info(muse_tasks)")}
                if "progress_json" not in cols:
                    conn.execute("ALTER TABLE muse_tasks "
                                 "ADD COLUMN progress_json TEXT")
                conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS muse_tasks_idempotency
                ON muse_tasks(idempotency_key)
                WHERE idempotency_key IS NOT NULL""")
                conn.execute("""
                CREATE INDEX IF NOT EXISTS muse_tasks_status_created
                ON muse_tasks(status, created_at)""")
                # Muse lane status for /dashboard/activity: Muse pushes
                # "what each of my lanes is doing" here. Additive table: a
                # DB from an older release gains it in place, and an old
                # CLI that never touches it keeps working unchanged.
                conn.execute("""
                CREATE TABLE IF NOT EXISTS muse_lanes (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    chat TEXT,
                    stage TEXT,
                    status TEXT NOT NULL,
                    blocker TEXT,
                    next_step TEXT,
                    detail TEXT,
                    heartbeat_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    chat_id TEXT
                )""")
                # Additive migration: a muse_lanes table from before the
                # "Mở chat Muse" link gains chat_id in place (old rows keep
                # NULL). Idempotent; runs under the BEGIN IMMEDIATE above.
                lane_cols = {r[1] for r in conn.execute(
                    "PRAGMA table_info(muse_lanes)")}
                if "chat_id" not in lane_cols:
                    conn.execute("ALTER TABLE muse_lanes "
                                 "ADD COLUMN chat_id TEXT")
                # Owner decisions from /dashboard/activity "Cần anh chốt"
                # cards. Additive table, same in-place migration story as
                # muse_lanes. At most ONE pending (un-acked) decision per
                # card, enforced by the partial unique index -- a double
                # click or a resend can never record a second or a
                # different decision while Muse has not handled the first.
                conn.execute("""
                CREATE TABLE IF NOT EXISTS owner_decisions (
                    id TEXT PRIMARY KEY,
                    card_kind TEXT NOT NULL,
                    ref_id TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    note TEXT,
                    card_status TEXT,
                    card_title TEXT,
                    decided_by TEXT,
                    decided_at REAL NOT NULL,
                    acked_at REAL,
                    acked_by TEXT,
                    ack_note TEXT
                )""")
                conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS owner_decisions_pending
                ON owner_decisions(card_kind, ref_id) WHERE acked_at IS NULL""")
                conn.execute("""
                CREATE INDEX IF NOT EXISTS owner_decisions_card
                ON owner_decisions(card_kind, ref_id, decided_at)""")
                # Auto-chốt (2026-12-25): additive columns. Old rows become
                # source='manual'. A withdrawn auto decision (owner switched
                # auto off before Muse acked) is closed with acked_at set too,
                # so the pending unique index and any older CLI never see it
                # as pending; withdrawn_at marks it -- nothing is deleted.
                dec_cols = {r[1] for r in conn.execute(
                    "PRAGMA table_info(owner_decisions)")}
                if "source" not in dec_cols:
                    conn.execute("ALTER TABLE owner_decisions ADD COLUMN"
                                 " source TEXT NOT NULL DEFAULT 'manual'")
                if "withdrawn_at" not in dec_cols:
                    conn.execute("ALTER TABLE owner_decisions ADD COLUMN"
                                 " withdrawn_at REAL")
                if "fingerprint" not in dec_cols:
                    conn.execute("ALTER TABLE owner_decisions ADD COLUMN"
                                 " fingerprint TEXT")
                    self._backfill_fingerprints(conn)
                # Small key/value settings (auto_decision on/off). Absent
                # key = default, so an old or new DB starts with auto ON.
                conn.execute("""
                CREATE TABLE IF NOT EXISTS muse_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    updated_by TEXT
                )""")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        # Prompt/result may carry owner-sensitive content; match the
        # codebase convention (audit.db etc.) of 0600 state files.
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(str(self.path) + suffix, 0o600)
            except OSError:
                pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @staticmethod
    def _parse_progress(raw: Any) -> list[dict[str, Any]]:
        try:
            entries = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            return []
        if not isinstance(entries, list):
            return []
        # Normalize on read too: a progress_json bloated or hand-edited
        # outside the write path must not echo unbounded into task_status.
        clean = [{"ts": e.get("ts") if isinstance(e.get("ts"), str) else None,
                  "note": e["note"][:MAX_PROGRESS_NOTE_CHARS]}
                 for e in entries
                 if isinstance(e, dict) and isinstance(e.get("note"), str)]
        return clean[-MAX_PROGRESS_ENTRIES:]

    @classmethod
    def _append_progress(cls, conn: sqlite3.Connection, task_id: str,
                         now: float, note: str) -> None:
        """Append one milestone inside the caller's write transaction.
        Consecutive duplicates are skipped; only the newest
        MAX_PROGRESS_ENTRIES milestones are kept."""
        row = conn.execute(
            "SELECT progress_json FROM muse_tasks WHERE id = ?",
            (task_id,)).fetchone()
        entries = cls._parse_progress(row[0] if row else None)
        if entries and entries[-1].get("note") == note:
            entries[-1]["ts"] = _iso(now)   # still on this step; say when
        else:
            entries.append({"ts": _iso(now), "note": note})
        conn.execute(
            "UPDATE muse_tasks SET progress_json = ? WHERE id = ?",
            (json.dumps(entries[-MAX_PROGRESS_ENTRIES:],
                        ensure_ascii=False), task_id))

    @classmethod
    def _row_to_task(cls, row: sqlite3.Row) -> dict[str, Any]:
        task = dict(row)
        for key in ("created_at", "updated_at", "claimed_at", "heartbeat_at"):
            task[key] = _iso(task.get(key))
        progress = cls._parse_progress(task.pop("progress_json", None))
        task["progress"] = progress
        task["progress_latest"] = progress[-1] if progress else None
        task["task_id"] = task["id"]
        task["target"] = MUSE_TARGET
        return task

    # -- submit ---------------------------------------------------------
    def submit(self, prompt: Any, *, title: Any = None, context: Any = None,
               acceptance: Any = None, limits: Any = None,
               source: Any = "chatgpt",
               idempotency_key: Any = None) -> dict[str, Any]:
        prompt = _check_text("prompt", prompt, MAX_PROMPT_CHARS, required=True)
        title = _check_text("title", title, MAX_TITLE_CHARS)
        context = _check_text("context", context, MAX_FIELD_CHARS)
        acceptance = _check_text("acceptance", acceptance, MAX_FIELD_CHARS)
        limits = _check_text("limits", limits, MAX_FIELD_CHARS)
        source = _check_text("source", source, 64) or "chatgpt"
        key = _check_text("idempotency_key", idempotency_key,
                          MAX_IDEMPOTENCY_KEY_CHARS)
        if key is not None and not key.strip():
            raise MuseQueueError("INVALID_ARGUMENT",
                                 "idempotency_key must not be empty")
        now = _now()
        task_id = TASK_ID_PREFIX + uuid.uuid4().hex[:24]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if key:
                    existing = conn.execute(
                        "SELECT * FROM muse_tasks WHERE idempotency_key = ?",
                        (key,)).fetchone()
                    if existing is not None:
                        if existing["prompt"] != prompt:
                            raise MuseQueueError(
                                "IDEMPOTENCY_CONFLICT",
                                "idempotency_key already used for a different "
                                "prompt; use a new key for a new task")
                        conn.execute("COMMIT")
                        task = self._row_to_task(existing)
                        task["deduplicated"] = True
                        return task
                open_count = conn.execute(
                    "SELECT COUNT(*) FROM muse_tasks WHERE status IN "
                    "('queued','claimed','running','waiting_approval')"
                ).fetchone()[0]
                if open_count >= MAX_OPEN_TASKS:
                    raise MuseQueueError(
                        "QUEUE_FULL",
                        f"{open_count} open muse tasks; limit is {MAX_OPEN_TASKS}")
                conn.execute(
                    "INSERT INTO muse_tasks (id, created_at, updated_at, source,"
                    " title, prompt, context, acceptance, limits, status,"
                    " idempotency_key) VALUES (?,?,?,?,?,?,?,?,?,'queued',?)",
                    (task_id, now, now, source, title, prompt, context,
                     acceptance, limits, key))
                self._append_progress(conn, task_id, now,
                                      _STATUS_NOTES["queued"])
                row = conn.execute("SELECT * FROM muse_tasks WHERE id = ?",
                                   (task_id,)).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        task = self._row_to_task(row)
        task["deduplicated"] = False
        return task

    # -- read -----------------------------------------------------------
    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM muse_tasks WHERE id = ?",
                               (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def count_queued(self) -> int:
        """Count-only probe for the Muse hook poller: no task content
        leaves the queue, one indexed COUNT. Counts queued tasks PLUS
        claimed/running tasks whose heartbeat is stale -- otherwise a
        poller that died mid-task would leave the task claimed forever:
        count 0, hook never wakes, nobody calls claim_next to reap it.
        The woken agent's claim_next reaps and re-claims as usual."""
        cutoff = _now() - HEARTBEAT_TTL_SECONDS
        with self._connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM muse_tasks WHERE status = 'queued'"
                " OR (status IN ('claimed','running')"
                "     AND COALESCE(heartbeat_at, claimed_at, 0) < ?)",
                (cutoff,)).fetchone()[0])

    def list_queued(self, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM muse_tasks WHERE status = 'queued'"
                " ORDER BY created_at ASC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_task(r) for r in rows]

    # -- claim / heartbeat ----------------------------------------------
    def _reap_expired(self, conn: sqlite3.Connection, now: float) -> None:
        """claimed/running with a stale heartbeat: requeue, or fail after
        MAX_ATTEMPTS. Runs inside the caller's write transaction."""
        cutoff = now - HEARTBEAT_TTL_SECONDS
        stale = conn.execute(
            "SELECT id, attempts FROM muse_tasks WHERE status IN"
            " ('claimed','running') AND COALESCE(heartbeat_at, claimed_at, 0) < ?",
            (cutoff,)).fetchall()
        for row in stale:
            if row["attempts"] >= MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE muse_tasks SET status='failed', updated_at=?,"
                    " error=? WHERE id=?",
                    (now, "heartbeat expired after "
                     f"{row['attempts']} attempts; Muse poller presumed dead",
                     row["id"]))
                self._append_progress(
                    conn, row["id"], now,
                    "failed: heartbeat expired, Muse presumed dead")
            else:
                conn.execute(
                    "UPDATE muse_tasks SET status='queued', claimed_at=NULL,"
                    " heartbeat_at=NULL, updated_at=? WHERE id=?",
                    (now, row["id"]))
                self._append_progress(
                    conn, row["id"], now,
                    "requeued: heartbeat expired, waiting for Muse again")

    def claim_next(self) -> dict[str, Any] | None:
        """Atomically claim the oldest queued task. BEGIN IMMEDIATE takes
        the write lock before the SELECT, so two concurrent claimants can
        never receive the same task."""
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._reap_expired(conn, now)
                row = conn.execute(
                    "SELECT id FROM muse_tasks WHERE status = 'queued'"
                    " ORDER BY created_at ASC LIMIT 1").fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                cur = conn.execute(
                    "UPDATE muse_tasks SET status='claimed', claimed_at=?,"
                    " heartbeat_at=?, attempts=attempts+1, updated_at=?"
                    " WHERE id=? AND status='queued'",
                    (now, now, now, row["id"]))
                if cur.rowcount != 1:  # lost a race despite the lock; be honest
                    conn.execute("COMMIT")
                    return None
                self._append_progress(conn, row["id"], now,
                                      _STATUS_NOTES["claimed"])
                claimed = conn.execute(
                    "SELECT * FROM muse_tasks WHERE id = ?",
                    (row["id"],)).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_task(claimed)

    def heartbeat(self, task_id: str) -> dict[str, Any]:
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE muse_tasks SET heartbeat_at=?, updated_at=?"
                " WHERE id=? AND status IN ('claimed','running','waiting_approval')",
                (now, now, task_id))
            if cur.rowcount != 1:
                raise MuseQueueError(
                    "INVALID_TRANSITION",
                    f"heartbeat refused: task {task_id} is not claimed/running")
            row = conn.execute("SELECT * FROM muse_tasks WHERE id = ?",
                               (task_id,)).fetchone()
        return self._row_to_task(row)

    # -- status ---------------------------------------------------------
    def set_status(self, task_id: str, status: str, *,
                   result_md: Any = None, error: Any = None,
                   approval_note: Any = None) -> dict[str, Any]:
        if status not in STATUSES:
            raise MuseQueueError("INVALID_ARGUMENT",
                                 f"status must be one of {STATUSES}")
        if status in ("queued", "claimed"):
            raise MuseQueueError(
                "INVALID_TRANSITION",
                f"set_status cannot move a task to {status}; "
                "claim_next owns claiming, requeue is automatic on heartbeat expiry")
        result_md = _check_text("result_md", result_md, MAX_RESULT_CHARS)
        error = _check_text("error", error, MAX_ERROR_CHARS)
        approval_note = _check_text("approval_note", approval_note, MAX_FIELD_CHARS)
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM muse_tasks WHERE id = ?",
                                   (task_id,)).fetchone()
                if row is None:
                    raise MuseQueueError("TASK_NOT_FOUND", f"no muse task {task_id}")
                current = row["status"]
                if status not in _TRANSITIONS[current]:
                    raise MuseQueueError(
                        "INVALID_TRANSITION",
                        f"muse task {task_id} is {current}; cannot become {status}")
                conn.execute(
                    "UPDATE muse_tasks SET status=?, updated_at=?,"
                    " heartbeat_at=?,"
                    " result_md=COALESCE(?, result_md),"
                    " error=COALESCE(?, error),"
                    " approval_note=COALESCE(?, approval_note)"
                    " WHERE id=?",
                    (status, now, now, result_md, error, approval_note, task_id))
                self._append_progress(conn, task_id, now,
                                      _STATUS_NOTES[status])
                updated = conn.execute(
                    "SELECT * FROM muse_tasks WHERE id = ?",
                    (task_id,)).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_task(updated)

    def add_progress(self, task_id: str, note: Any) -> dict[str, Any]:
        """Record one worker milestone and refresh the heartbeat, so a
        long task that reports progress never looks dead. Only an
        in-flight task accepts progress; a terminal task's log is
        closed. Never put credentials in a note -- it is readable by
        ChatGPT via task_status, like result_md."""
        if isinstance(note, str):
            note = note.strip()
        note = _check_text("note", note, MAX_PROGRESS_NOTE_CHARS,
                           required=True)
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM muse_tasks WHERE id = ?",
                    (task_id,)).fetchone()
                if row is None:
                    raise MuseQueueError("TASK_NOT_FOUND",
                                         f"no muse task {task_id}")
                if row["status"] not in ("claimed", "running",
                                         "waiting_approval"):
                    raise MuseQueueError(
                        "INVALID_TRANSITION",
                        f"progress refused: muse task {task_id} is "
                        f"{row['status']}; only claimed/running/"
                        "waiting_approval tasks accept progress")
                conn.execute(
                    "UPDATE muse_tasks SET heartbeat_at=?, updated_at=?"
                    " WHERE id=?", (now, now, task_id))
                self._append_progress(conn, task_id, now, note)
                updated = conn.execute(
                    "SELECT * FROM muse_tasks WHERE id = ?",
                    (task_id,)).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_task(updated)

    # -- board reads (/dashboard/activity) --------------------------------
    def list_board_tasks(self, now: float | None = None, *,
                         done_window_seconds: float = BOARD_DONE_WINDOW_SECONDS,
                         limit: int = 100) -> list[dict[str, Any]]:
        """Every non-terminal task, plus terminal tasks (done/failed/
        cancelled) updated within ``done_window_seconds`` of ``now``.
        Newest activity first. Read-only: no reaping, no writes."""
        now = _now() if now is None else float(now)
        limit = max(1, min(int(limit), 500))
        cutoff = now - float(done_window_seconds)
        marks = ",".join("?" for _ in OPEN_TASK_STATUSES)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM muse_tasks WHERE status IN (" + marks + ")"
                " OR updated_at >= ? ORDER BY updated_at DESC LIMIT ?",
                (*OPEN_TASK_STATUSES, cutoff, limit)).fetchall()
        return [self._row_to_task(r) for r in rows]

    # -- lanes ------------------------------------------------------------
    @staticmethod
    def _row_to_lane(row: sqlite3.Row) -> dict[str, Any]:
        lane = dict(row)
        for key in ("heartbeat_at", "created_at", "updated_at"):
            lane[key] = _iso(lane.get(key))
        lane["lane_id"] = lane["id"]
        return lane

    def upsert_lane(self, lane_id: Any, *, title: Any = None, chat: Any = None,
                    stage: Any = None, status: Any = "running",
                    blocker: Any = None, next_step: Any = None,
                    detail: Any = None, chat_id: Any = None) -> dict[str, Any]:
        """Create or update one Muse lane; refreshes heartbeat_at.

        On update a None field keeps the stored value. blocker/next_step/
        chat_id may be cleared by passing an empty string (stored as NULL).
        chat_id is a Muse chat UUID (stored canonical lowercase) or "main"."""
        lane_id = _check_text("id", lane_id, MAX_LANE_ID_CHARS, required=True)
        lane_id = lane_id.strip()
        if status not in LANE_STATUSES:
            raise MuseQueueError("INVALID_ARGUMENT",
                                 f"lane status must be one of {LANE_STATUSES}")
        title = _check_text("title", title, MAX_LANE_SHORT_CHARS)
        chat = _check_text("chat", chat, MAX_LANE_SHORT_CHARS)
        stage = _check_text("stage", stage, MAX_LANE_SHORT_CHARS)
        blocker = _check_text("blocker", blocker, MAX_FIELD_CHARS)
        next_step = _check_text("next_step", next_step, MAX_FIELD_CHARS)
        detail = _check_text("detail", detail, MAX_FIELD_CHARS)
        chat_id = _check_chat_id(chat_id)
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute("SELECT * FROM muse_lanes WHERE id = ?",
                                        (lane_id,)).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO muse_lanes (id, title, chat, stage, status,"
                        " blocker, next_step, detail, heartbeat_at, created_at,"
                        " updated_at, chat_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (lane_id, title, chat, stage, status, blocker or None,
                         next_step or None, detail, now, now, now,
                         chat_id or None))
                else:
                    def keep(new: Any, column: str, *, clearable: bool = False) -> Any:
                        if new is None:
                            return existing[column]
                        if clearable and new == "":
                            return None
                        return new
                    conn.execute(
                        "UPDATE muse_lanes SET title=?, chat=?, stage=?, status=?,"
                        " blocker=?, next_step=?, detail=?, heartbeat_at=?,"
                        " updated_at=?, chat_id=? WHERE id=?",
                        (keep(title, "title"), keep(chat, "chat"),
                         keep(stage, "stage"), status,
                         keep(blocker, "blocker", clearable=True),
                         keep(next_step, "next_step", clearable=True),
                         keep(detail, "detail"), now, now,
                         keep(chat_id, "chat_id", clearable=True), lane_id))
                row = conn.execute("SELECT * FROM muse_lanes WHERE id = ?",
                                   (lane_id,)).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_lane(row)

    def list_lanes(self, limit: int = 100) -> list[dict[str, Any]]:
        """Lanes, most recently updated first."""
        limit = max(1, min(int(limit), 500))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM muse_lanes ORDER BY updated_at DESC, id ASC"
                " LIMIT ?", (limit,)).fetchall()
        return [self._row_to_lane(r) for r in rows]

    # -- owner decisions ----------------------------------------------------
    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["decided_at_ts"] = out.get("decided_at")
        out["acked_at_ts"] = out.get("acked_at")
        out["withdrawn_at_ts"] = out.get("withdrawn_at")
        out["decided_at"] = _iso(out.get("decided_at"))
        out["acked_at"] = _iso(out.get("acked_at"))
        out["withdrawn_at"] = _iso(out.get("withdrawn_at"))
        out["source"] = out.get("source") or "manual"
        out["auto"] = out["source"] == "auto"
        out["withdrawn"] = out["withdrawn_at"] is not None
        out["pending"] = out["acked_at"] is None
        return out

    @staticmethod
    def _card_row(conn: sqlite3.Connection, card_kind: str,
                  ref_id: str) -> sqlite3.Row | None:
        table = "muse_tasks" if card_kind == "task" else "muse_lanes"
        question = _card_question_column(card_kind)
        return conn.execute(
            f"SELECT status, title, {question} AS question FROM {table}"  # noqa: S608 -- fixed names
            " WHERE id = ?", (ref_id,)).fetchone()

    @classmethod
    def _backfill_fingerprints(cls, conn: sqlite3.Connection) -> None:
        """One-time, when the fingerprint column is added: a decision made
        before auto-chốt is taken to be about the card's current question
        (they are all recent). Without this, a manual chốt acked by Muse
        on a card still waiting would be auto-chốt'd again -- and a manual
        REJECT would be turned into an approve."""
        rows = conn.execute(
            "SELECT id, card_kind, ref_id FROM owner_decisions"
            " WHERE fingerprint IS NULL").fetchall()
        for row in rows:
            if row["card_kind"] not in DECISION_KINDS:
                continue
            card = cls._card_row(conn, row["card_kind"], row["ref_id"])
            if card is None:
                continue
            conn.execute(
                "UPDATE owner_decisions SET fingerprint=? WHERE id=?",
                (card_fingerprint(row["card_kind"], card["status"],
                                  card["question"], card["title"]), row["id"]))

    def record_decision(self, card_kind: Any, ref_id: Any, decision: Any, *,
                        note: Any = None, decided_by: Any = None
                        ) -> tuple[dict[str, Any], bool]:
        """Record the owner's decision for one needs-owner card.

        Returns ``(decision, created)``. Idempotent: if the card already has
        a pending (un-acked) decision, that one is returned unchanged with
        ``created=False`` -- never overwritten, never a second row, even if
        the new request asks for the opposite decision. Same for a card
        whose question was already answered: if the card's NEWEST decision
        is acked, non-withdrawn and has the card's CURRENT fingerprint, it
        is returned as-is
        (owner rule 2026-12-26: a decided card is never decided twice -- a
        stale tab clicking again must not add or overturn a decision). A
        new decision is accepted only for a card currently awaiting the
        owner (task waiting_approval; lane waiting_approval/blocked) on a
        question whose newest decision does not answer it (new fingerprint,
        or the newest one was withdrawn)."""
        if card_kind not in DECISION_KINDS:
            raise MuseQueueError("INVALID_ARGUMENT",
                                 f"kind must be one of {DECISION_KINDS}")
        if decision not in DECISIONS:
            raise MuseQueueError("INVALID_ARGUMENT",
                                 f"decision must be one of {DECISIONS}")
        ref_id = _check_text("id", ref_id, MAX_LANE_ID_CHARS, required=True).strip()
        if isinstance(note, str):
            note = note.strip()
        note = _check_text("note", note, MAX_DECISION_NOTE_CHARS) or None
        decided_by = _check_text("decided_by", decided_by, 320)
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM owner_decisions WHERE card_kind=? AND ref_id=?"
                    " AND acked_at IS NULL", (card_kind, ref_id)).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    return self._row_to_decision(existing), False
                card = self._card_row(conn, card_kind, ref_id)
                if card is None:
                    raise MuseQueueError("CARD_NOT_FOUND", f"no {card_kind} {ref_id}")
                if card["status"] not in DECIDABLE_STATUSES[card_kind]:
                    raise MuseQueueError(
                        "NOT_AWAITING_DECISION",
                        f"{card_kind} {ref_id} is {card['status']}; nothing to decide")
                fp = card_fingerprint(card_kind, card["status"], card["question"],
                                      card["title"])
                # Only the card's NEWEST decision can block a manual chốt --
                # the same rule as activity_board.decision_is_current (pending
                # already handled above). If the board shows the buttons
                # (newest withdrawn, or a different question), the owner's
                # click must take; otherwise the stale-tab loop "click does
                # nothing, buttons come back" would appear. Auto sweep keeps
                # scanning ANY live decision for the fingerprint on purpose:
                # the machine never overturns an earlier answer (even a manual
                # reject), whereas here the owner clicks by hand on a page that
                # is inviting the click.
                latest = conn.execute(
                    "SELECT * FROM owner_decisions WHERE card_kind=? AND ref_id=?"
                    " ORDER BY decided_at DESC, id DESC LIMIT 1",
                    (card_kind, ref_id)).fetchone()
                if (latest is not None and latest["withdrawn_at"] is None
                        and decision_answers_card(latest, fp, card["status"],
                                                  card["title"])):
                    conn.execute("COMMIT")
                    return self._row_to_decision(latest), False
                decision_id = "dec_" + uuid.uuid4().hex[:24]
                # Manual decisions carry the fingerprint too, so auto-chốt
                # never re-decides (or overturns) a question the owner
                # already answered by hand.
                conn.execute(
                    "INSERT INTO owner_decisions (id, card_kind, ref_id, decision, note,"
                    " card_status, card_title, decided_by, decided_at, source,"
                    " fingerprint) VALUES (?,?,?,?,?,?,?,?,?,'manual',?)",
                    (decision_id, card_kind, ref_id, decision, note, card["status"],
                     card["title"], decided_by, now, fp))
                row = conn.execute("SELECT * FROM owner_decisions WHERE id = ?",
                                   (decision_id,)).fetchone()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_decision(row), True

    def list_decisions(self, *, pending_only: bool = True,
                       limit: int = 100) -> list[dict[str, Any]]:
        """Decisions, oldest first (Muse handles them in the order made)."""
        limit = max(1, min(int(limit), 500))
        where = " WHERE acked_at IS NULL" if pending_only else ""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM owner_decisions" + where +
                " ORDER BY decided_at ASC, id ASC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_decision(r) for r in rows]

    def latest_decisions(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Newest decision per (card_kind, ref_id), for the board payload."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM owner_decisions ORDER BY decided_at ASC, id ASC"
            ).fetchall()
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:  # later rows win
            d = self._row_to_decision(row)
            out[(d["card_kind"], d["ref_id"])] = d
        return out

    def ack_decision(self, decision_id: Any, *, acked_by: Any = "muse",
                     note: Any = None) -> tuple[dict[str, Any], bool]:
        """Mark a decision handled. Returns ``(decision, newly_acked)``;
        acking an already-acked decision is a no-op that keeps the first
        ack's time/by/note."""
        decision_id = _check_text("id", decision_id, 64, required=True).strip()
        acked_by = _check_text("acked_by", acked_by, 200)
        note = _check_text("note", note, MAX_DECISION_NOTE_CHARS)
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE owner_decisions SET acked_at=?, acked_by=?, ack_note=?"
                    " WHERE id=? AND acked_at IS NULL",
                    (now, acked_by, note, decision_id))
                row = conn.execute("SELECT * FROM owner_decisions WHERE id = ?",
                                   (decision_id,)).fetchone()
                if row is None:
                    raise MuseQueueError("DECISION_NOT_FOUND",
                                         f"no owner decision {decision_id}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_decision(row), cur.rowcount == 1

    # -- auto-chốt ------------------------------------------------------------
    @staticmethod
    def _auto_setting(conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            "SELECT value, updated_at, updated_by FROM muse_settings WHERE key = ?",
            (AUTO_DECISION_SETTING,)).fetchone()
        if row is None:
            return {"enabled": True, "default": True, "updated_at": None,
                    "updated_at_ts": None, "updated_by": None}
        return {"enabled": row["value"] != "off", "default": False,
                "updated_at": _iso(row["updated_at"]),
                "updated_at_ts": row["updated_at"], "updated_by": row["updated_by"]}

    def get_auto_decision(self) -> dict[str, Any]:
        """{"enabled": bool, ...}; enabled unless explicitly switched off."""
        with self._connect() as conn:
            return self._auto_setting(conn)

    @classmethod
    def _auto_candidates(cls, conn: sqlite3.Connection) -> list[tuple[str, str, Any, str]]:
        """(kind, ref_id, card row, fingerprint) for every card awaiting the
        owner that has no pending decision and no non-withdrawn decision
        (manual or auto, pending or acked) for the same fingerprint."""
        out: list[tuple[str, str, Any, str]] = []
        for kind in DECISION_KINDS:
            table = "muse_tasks" if kind == "task" else "muse_lanes"
            question = _card_question_column(kind)
            statuses = DECIDABLE_STATUSES[kind]
            marks = ",".join("?" for _ in statuses)
            rows = conn.execute(
                f"SELECT id, status, title, {question} AS question FROM {table}"  # noqa: S608
                f" WHERE status IN ({marks}) ORDER BY created_at ASC, id ASC",
                statuses).fetchall()
            for card in rows:
                fp = card_fingerprint(kind, card["status"], card["question"],
                                      card["title"])
                seen = conn.execute(
                    "SELECT 1 FROM owner_decisions WHERE card_kind=? AND ref_id=?"
                    " AND (acked_at IS NULL OR (fingerprint=? AND withdrawn_at IS NULL))"
                    " LIMIT 1", (kind, card["id"], fp)).fetchone()
                if seen is None:
                    out.append((kind, card["id"], card, fp))
        return out

    def sweep_auto_decisions(self) -> list[dict[str, Any]]:
        """Auto-approve every eligible card (auto ON only). Returns the
        decisions created by THIS call. Idempotent and safe to run from
        the board build, the CLI and several processes at once: a cheap
        read finds candidates first; the writes happen under BEGIN
        IMMEDIATE with the candidates re-checked, and the pending unique
        index turns any remaining race into a skipped row."""
        with self._connect() as conn:
            if not self._auto_setting(conn)["enabled"] or not self._auto_candidates(conn):
                return []
        created: list[dict[str, Any]] = []
        now = _now()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self._auto_setting(conn)["enabled"]:
                    note = f"{AUTO_DECISION_NOTE} — lúc {_iso(now)}"
                    for kind, ref_id, card, fp in self._auto_candidates(conn):
                        decision_id = "dec_" + uuid.uuid4().hex[:24]
                        try:
                            conn.execute(
                                "INSERT INTO owner_decisions (id, card_kind, ref_id,"
                                " decision, note, card_status, card_title, decided_by,"
                                " decided_at, source, fingerprint)"
                                " VALUES (?,?,?,'approve',?,?,?,?,?,'auto',?)",
                                (decision_id, kind, ref_id, note, card["status"],
                                 card["title"], AUTO_DECIDED_BY, now, fp))
                        except sqlite3.IntegrityError:
                            continue  # someone recorded a pending one first
                        row = conn.execute("SELECT * FROM owner_decisions WHERE id = ?",
                                           (decision_id,)).fetchone()
                        created.append(self._row_to_decision(row))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return created

    def set_auto_decision(self, enabled: bool, *, updated_by: Any = None
                          ) -> dict[str, Any]:
        """Switch auto-chốt on/off (durable). OFF withdraws every pending
        AUTO decision (marked withdrawn, history kept) so Muse does not act
        on it and the manual buttons return; ON sweeps immediately -- a
        card whose auto decision was withdrawn is auto-chốt'd again.
        Returns {"auto_decision", "withdrawn", "created"}."""
        if not isinstance(enabled, bool):
            raise MuseQueueError("INVALID_ARGUMENT", "enabled must be true/false")
        updated_by = _check_text("updated_by", updated_by, 320)
        now = _now()
        withdrawn: list[dict[str, Any]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO muse_settings (key, value, updated_at, updated_by)"
                    " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                    " value=excluded.value, updated_at=excluded.updated_at,"
                    " updated_by=excluded.updated_by",
                    (AUTO_DECISION_SETTING, "on" if enabled else "off", now, updated_by))
                if not enabled:
                    ids = [r["id"] for r in conn.execute(
                        "SELECT id FROM owner_decisions WHERE source='auto'"
                        " AND acked_at IS NULL ORDER BY decided_at, id").fetchall()]
                    for decision_id in ids:
                        conn.execute(
                            "UPDATE owner_decisions SET withdrawn_at=?, acked_at=?,"
                            " acked_by=?, ack_note=? WHERE id=? AND acked_at IS NULL",
                            (now, now, AUTO_WITHDRAWN_BY, AUTO_WITHDRAWN_NOTE, decision_id))
                        row = conn.execute("SELECT * FROM owner_decisions WHERE id = ?",
                                           (decision_id,)).fetchone()
                        withdrawn.append(self._row_to_decision(row))
                setting = self._auto_setting(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        created = self.sweep_auto_decisions() if enabled else []
        return {"auto_decision": setting, "withdrawn": withdrawn, "created": created}

    def cancel(self, task_id: str) -> dict[str, Any]:
        """Cancel only a task that is not already terminal. A claimed/
        running task may be cancelled too -- Muse checks status before
        consequential steps -- but a done task stays done."""
        return self.set_status(task_id, "cancelled")
