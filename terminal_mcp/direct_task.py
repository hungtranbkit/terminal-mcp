"""Supervised direct-session tasks: an agent turn ending is not the task ending.

WHY THIS EXISTS (2026-09-30 hotfix). With the durable queue retired, long
coding work is sent straight to a session (`send` / `send_wait`). Every time a
shell command or an agent turn finishes, the pane returns to its prompt or
composer and the status classifier correctly reports IDLE -- but IDLE was the
only completion signal a direct caller had, so "the agent stopped typing" was
read as "the business task is done" and long tasks stalled until a human
re-sent them.

A supervised task separates the two:

* ``turn_state``  -- what the pane is doing (RUNNING / IDLE / WAITING_INPUT),
* ``task state``  -- DISPATCHING -> EXECUTION_ACCEPTED -> RUNNING after an
  observed running signal, until an
  EXPLICIT outcome: DONE, BLOCKED, DISPATCH_UNCERTAIN, WAITING_INPUT,
  CANCELLED, or FAILED (continuation limit / target lost).

When the pane settles IDLE and no explicit outcome has been seen, the
supervisor dispatches the next queued step or a bounded continuation prompt.
It never spins: continuations are capped, dispatches need a settled IDLE, and
unconfirmed dispatches stop as DISPATCH_UNCERTAIN and are never resent
automatically, because the target may have accepted the first submission.

Explicit completion is either a client call (``supervise_complete``) or a
marker line printed by the target: ``TMCP-DONE:<task_id>`` or
``TMCP-BLOCKED:<task_id> <reason>``. The instruction text sent to an agent
deliberately never contains the contiguous marker, so a prompt echoed in the
pane can never complete its own task.

This is direct-session orchestration only. It creates no queue rows and does
not depend on the retired queue. Prompts are stored here (they must survive a
restart to be dispatched) in their own database, never in the content-free
run journal.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .adapters import codex_folder_trust_prompt
from .redaction import redact_text
from .dispatch_principal import DispatchPrincipal
from .status import codex_rate_limit_model_switch_menu

_log = logging.getLogger(__name__)

#: Not finished. DISPATCHING = persisted and (being) sent, but no independent
#: observation yet proves the agent received it; RUNNING only after one does.
ACTIVE_STATES = ("DISPATCHING", "EXECUTION_ACCEPTED", "RUNNING", "WAITING_INPUT", "STUCK_COMPOSER",
                 "DISPATCH_UNCERTAIN")
TERMINAL_STATES = ("DONE", "BLOCKED", "CANCELLED", "FAILED")
#: Dispatch receipt ladder (issue #52). Each rung is separate evidence;
#: SUBMIT_CONFIRMED (Enter + adapter ack) is NOT execution.
RECEIPT_PERSISTED = "PERSISTED"
RECEIPT_INPUT_SENT = "INPUT_SENT"          # persisted BEFORE the send call
RECEIPT_SUBMIT_CONFIRMED = "SUBMIT_CONFIRMED"
RECEIPT_EXECUTION_ACCEPTED = "EXECUTION_ACCEPTED"
RECEIPT_NOT_SENT = "NOT_SENT"              # guard refused before typing
RECEIPT_UNCERTAIN = "DISPATCH_UNCERTAIN"   # typed, outcome unknown
EXECUTION_START_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_CONTINUATIONS = 6
MAX_CONTINUATIONS_CAP = 30
MAX_STEPS = 20
MAX_TEXT_CHARS = 8_000
MAX_REASON_CHARS = 500
#: IDLE must be observed continuously this long, starting no earlier than the
#: last dispatch, before the next dispatch. Guards the gap between a submit and
#: the agent's first redraw, and brief idle frames between tool calls.
DEFAULT_SETTLE_SECONDS = 8.0
MAX_SEND_FAILURES = 3
MAX_OBSERVE_FAILURES = 20
#: A node/tunnel outage is not the task failing: keep observing (with
#: backoff) this long before giving up. A missing session fails faster.
NODE_UNREACHABLE_FAIL_SECONDS = 1_800.0
MAX_OBSERVE_BACKOFF_SECONDS = 60.0
#: Composer still holding the prompt this long after the send -> STUCK.
STUCK_GRACE_SECONDS = 6.0
#: Enter-only recoveries per dispatch (never a text resend), and their spacing.
MAX_RECOVERY_ATTEMPTS = 2
RECOVERY_COOLDOWN_SECONDS = 10.0
#: No independent execution evidence this long after a submit -> UNCERTAIN.
ACCEPT_TIMEOUT_SECONDS = 45.0
DISPATCH_ACK_DEADLINE_SECONDS = 300.0
#: A finished-by-limit task whose marker shows up within this window is
#: upgraded to the explicit outcome (late completion).
LATE_COMPLETION_WINDOW_SECONDS = 86_400.0
MARKER_TAIL_LINES = 60
#: mode=auto that cannot see which CLI runs fails (nothing sent) after this.
MODE_RESOLVE_TIMEOUT_SECONDS = 60.0
#: An INPUT_SENT row younger than this may be a send in flight in ANOTHER
#: process sharing the store (stdio + HTTP servers); only older is "lost".
MAX_SEND_SECONDS = 90.0
#: Bottom rows searched for a boot dialog title (not prose higher up).
DIALOG_TAIL_LINES = 12
LOOP_INTERVAL_SECONDS = 3.0
TASK_ID_PLACEHOLDER = "{TMCP_TASK_ID}"
_TASK_ID = re.compile(r"^dt_[0-9a-f]{16}$")
# Leading decoration an agent UI may put before its own output line (Claude's
# ●/⏺, Codex's •, list bullets, box-drawing borders). `>` is deliberately NOT
# stripped: it is the prompt-echo prefix in agent composers.
_MARKER_PREFIX = r"^[ \t●⏺•◦·*\-–—│|`]*"
#: Wrapped rows of a BLOCKED reason that are folded back into it.
MARKER_REASON_MAX_LINES = 6
# A row that starts something new, so it cannot continue a wrapped reason.
_REASON_STOP = re.compile(r"^\s*(?:[●⏺•❯›»>■⎿╭╰│┃║─]|TMCP-)")
# A provider usage/quota limit the agent CLI printed instead of working.
# Anchored at row start (after the CLI's own glyphs) so prose that merely
# mentions a limit does not match.
_USAGE_LIMIT = re.compile(
    r"^[ \t■⎿●⏺•✗⚠]*(?:You've hit your (?:usage )?limit|You have hit your (?:usage )?limit"
    r"|Claude(?: AI)? usage limit reached|\d+-hour limit reached|Weekly limit reached"
    r"|Rate limit reached|Usage limit reached|Quota exceeded)\b.*$",
    re.IGNORECASE | re.MULTILINE)
_AGENT_HINTS = ("claude", "codex")
_COMMAND_IN_REASON = re.compile(r"current command is '([^']+)'")
_COMPOSER_MARKER = re.compile(r"^[│┃║]?\s*[❯›»>](?:\s|$)")
_PASTE_PLACEHOLDER = re.compile(r"\[Pasted (?:text #\d+|Content \d+ chars)", re.IGNORECASE)
# An agent's own output line after the submitted prompt: Claude ●/⏺,
# Codex • or its "─ Worked for" separator.
_AGENT_OUTPUT_LINE = re.compile(r"^\s*(?:[●⏺•]\s+\S|─+\s*Worked for\b)")
_BOOT_DIALOG = re.compile(r"hooks need review|trust this folder|do you trust the files",
                          re.IGNORECASE)
_DEFINITELY_NOT_TYPED = {"BLOCKED", "ERROR", None}
# classify_status's timer fallback ("current command is 'claude'; tmux
# activity age is 3s") -- weak evidence, see _verify_acceptance.
_WEAK_RUNNING = re.compile(r"tmux activity age is \d+s")
_NODE_ERRORS = ("NODE", "REMOTE", "UNREACHABLE", "OFFLINE", "TUNNEL", "CONNECT", "TIMEOUT")


def default_direct_task_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "direct_tasks.db"


def _now() -> float:
    return time.time()


def _clip(value: Any, limit: int = MAX_REASON_CHARS) -> str | None:
    if value is None:
        return None
    return redact_text(str(value))[:limit]


def completion_instruction(task_id: str) -> str:
    # Never write the contiguous marker here: this text is echoed in the pane.
    return (
        f"[Terminal MCP supervised task {task_id}] Work autonomously until the WHOLE task "
        "is complete; ending a turn does not end the task and you will be asked to "
        "continue. Only when every completion criterion is met and verified, print a "
        "final line made of the word TMCP-DONE, then a colon, then the task id "
        f"{task_id}. If you truly cannot proceed without a human, print TMCP-BLOCKED, a "
        "colon, the task id, a space and the reason instead."
    )


def continuation_prompt(task_id: str, number: int, limit: int) -> str:
    return (
        f"[Terminal MCP supervised task {task_id}, continuation {number}/{limit}] Your "
        "turn ended but the task is not marked complete. Continue working toward the "
        "original goal and its completion criteria; do not repeat finished work. When "
        "everything is verified print TMCP-DONE, a colon and the task id; if blocked "
        "print TMCP-BLOCKED, a colon, the task id, a space and the reason."
    )


def find_marker(output: str, task_id: str) -> tuple[str, str] | None:
    """Latest explicit outcome marker for ``task_id`` in ``output``."""
    pattern = re.compile(
        _MARKER_PREFIX + r"TMCP-(DONE|BLOCKED):" + re.escape(task_id)
        + r"(?![0-9A-Za-z_])[ \t:\-–—]*(.*)$", re.MULTILINE)
    text = output or ""
    found = None
    for match in pattern.finditer(text):
        detail = match.group(2)
        if match.group(1) == "BLOCKED":
            # The pane hard-wraps a long reason; fold the wrapped rows back.
            for row in text[match.end():].split("\n")[1:MARKER_REASON_MAX_LINES + 1]:
                if not row.strip() or _REASON_STOP.match(row):
                    break
                detail += " " + row
        found = (match.group(1), _collapse(detail).strip("*` "))
    return found


def usage_limit_notice(output: str, needle: str) -> str | None:
    """The agent CLI's usage-limit notice printed after the latest dispatch.

    Only rows after the newest echo of this dispatch's needle count, so an
    old notice (or the prompt text itself) never blocks a fresh dispatch;
    when the echo has scrolled away, only the bottom rows are searched.
    """
    lines = [line for line in str(output or "").splitlines() if line.strip()]
    region = _composer_region(lines)
    history = lines[:len(lines) - len(region)] if region else lines
    wanted = _collapse(needle)
    start = None
    if wanted:
        for index in range(len(history) - 1, -1, -1):
            if wanted in _collapse(history[index]):
                start = index + 1
                break
    rows = history[start:] if start is not None else history[-DIALOG_TAIL_LINES:]
    found = None
    for match in _USAGE_LIMIT.finditer("\n".join(rows)):
        found = _collapse(match.group(0)).lstrip("■⎿●⏺•✗⚠ ")
    return found


def _collapse(text: str) -> str:
    return " ".join(str(text or "").split())


def _composer_region(lines: list[str]) -> list[str] | None:
    """Rows from the LAST composer marker to the pane bottom, or None.

    The composer is always the bottom-most marker row; a prompt echoed into
    the transcript sits above it. A long draft wraps below the marker row,
    so the whole region (not just the marker row) is the draft.
    """
    for index in range(len(lines) - 1, -1, -1):
        if _COMPOSER_MARKER.match(lines[index]):
            region = lines[index:]
            # Agent output below the marker row means this is a prompt echo
            # in the transcript, not a live composer.
            if any(_AGENT_OUTPUT_LINE.match(line) for line in region[1:]):
                return None
            return region
    return None


def composer_holds(output: str, needle: str) -> bool:
    """True when the pane's composer still holds the dispatched prompt."""
    lines = [line for line in str(output or "").splitlines() if line.strip()]
    region = _composer_region(lines)
    if region is None:
        return False
    joined = _collapse(" ".join(line.strip(" │┃║") for line in region))
    if needle and _collapse(needle) in joined:
        return True
    return bool(_PASTE_PLACEHOLDER.search(joined))


def echoed_then_answered(output: str, needle: str) -> bool:
    """The prompt was echoed into the transcript AND the agent wrote output
    after it -- independent evidence the agent took the prompt. The needle
    is matched across wrapped rows; it is per-dispatch (see _needle), so an
    earlier prompt's echo can never vouch for a later one."""
    lines = [line for line in str(output or "").splitlines() if line.strip()]
    region = _composer_region(lines)
    history = lines[:len(lines) - len(region)] if region else lines
    wanted = _collapse(needle)
    if not wanted:
        return False
    starts, parts, position = [], [], 0
    for line in history:
        part = _collapse(line.strip(" │┃║"))
        starts.append(position)
        parts.append(part)
        position += len(part) + 1
    found = " ".join(parts).rfind(wanted)
    if found < 0:
        return False
    end = found + len(wanted)
    last = max(index for index, start in enumerate(starts) if start <= end)
    return any(_AGENT_OUTPUT_LINE.match(line) for line in history[last + 1:])


def _done_marker_follows_dispatch_echo(output: str, task_id: str, needle: str) -> bool:
    """Bind an advisory-menu completion marker to this exact dispatch."""
    lines = [line for line in str(output or "").splitlines() if line.strip()]
    region = _composer_region(lines)
    history = lines[:len(lines) - len(region)] if region else lines
    parts = [_collapse(line.strip(" │┃║")) for line in history]
    wanted = _collapse(needle)
    if not wanted:
        return False
    joined = " ".join(parts)
    echo_start = joined.rfind(wanted)
    if echo_start < 0:
        return False
    offset = 0
    for line, part in zip(history, parts):
        marker = find_marker(line, task_id)
        if marker is not None and marker[0] == "DONE" and offset > echo_start + len(wanted):
            return True
        offset += len(part) + 1
    return False


def _rate_limit_menu_follows_done_marker(output: str, task_id: str) -> bool:
    """Require this pane's advisory to appear after its explicit DONE marker."""
    lines = [line for line in str(output or "").splitlines() if line.strip()]
    marker_positions = [i for i, line in enumerate(lines)
                        if (marker := find_marker(line, task_id)) is not None
                        and marker[0] == "DONE"]
    menu_positions = [i for i, line in enumerate(lines)
                      if re.fullmatch(r"\s*Approaching rate limits\s*", line, re.IGNORECASE)]
    return bool(marker_positions and menu_positions and max(menu_positions) > max(marker_positions))


def agent_of(observed: dict[str, Any]) -> str | None:
    """Which agent CLI runs in the pane, from structured fields first."""
    resource = observed.get("resource")
    if isinstance(resource, dict) and str(resource.get("agent") or "").lower() in _AGENT_HINTS:
        return str(resource["agent"]).lower()
    for key in ("agent", "agent_type", "pane_current_command", "current_command"):
        value = str(observed.get(key) or "").lower()
        if value in _AGENT_HINTS:
            return value
    reason = str(observed.get("reason") or "")
    match = _COMMAND_IN_REASON.search(reason)
    if match:
        command = match.group(1).lower()
        return command if command in _AGENT_HINTS else "shell"
    lowered = reason.lower()
    for agent in _AGENT_HINTS:
        if agent in lowered:
            return agent
    # classify_status's shell-only rules do not restate the command.
    if "shell prompt is back" in lowered or "shell pane has no tmux activity" in lowered:
        return "shell"
    return None


def _error_hop(observed: dict[str, Any]) -> str:
    code = str(observed.get("error") or "").upper()
    if code == "SESSION_NOT_FOUND" or observed.get("exists") is False:
        return "session"
    if code == "STATUS_PROBE_TIMEOUT":
        return "controller->node"
    if any(word in code for word in _NODE_ERRORS):
        return "node"
    return "controller"


class DirectTaskStore:
    """SQLite/WAL persistence so supervision survives a controller restart."""

    #: Columns added for issue #52, migrated in place on open. Each ALTER is
    #: its own statement; a crash part-way just leaves the rest for next time.
    _ADDED_COLUMNS = (
        ("receipt", "TEXT"), ("dispatch_key", "TEXT"), ("dispatch_needle", "TEXT"),
        ("pending_advance", "TEXT"), ("input_sent_at", "REAL"),
        ("submit_confirmed_at", "REAL"), ("accepted_at", "REAL"),
        ("recovery_attempts", "INTEGER NOT NULL DEFAULT 0"), ("last_recovery_at", "REAL"),
        ("agent", "TEXT"), ("submission_id", "TEXT"), ("last_error", "TEXT"),
        ("last_error_hop", "TEXT"), ("unreachable_since", "REAL"), ("next_observe_at", "REAL"),
        ("late_completion", "INTEGER NOT NULL DEFAULT 0"),
        ("title", "TEXT"), ("session_instance", "TEXT"), ("request_digest", "TEXT"),
        ("dispatch_channel", "TEXT"), ("dispatch_service", "TEXT"), ("verified_requester", "TEXT"),
        ("dispatch_target", "TEXT"),
        # pf-fence-v1 (docs/PF_FENCE_V1.md): the fence the task was accepted
        # (or last adopted) under. NULL for every unfenced caller.
        ("fence_authority", "TEXT"), ("fence_generation", "INTEGER"), ("fence_holder", "TEXT"),
        ("fence_not_after", "REAL"),
    )

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_direct_task_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS direct_tasks (
                    task_id TEXT PRIMARY KEY,
                    target TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    state TEXT NOT NULL,
                    wait_reason TEXT,
                    steps TEXT NOT NULL,
                    next_step INTEGER NOT NULL DEFAULT 0,
                    continue_text TEXT,
                    continuations INTEGER NOT NULL DEFAULT 0,
                    max_continuations INTEGER NOT NULL,
                    dispatches INTEGER NOT NULL DEFAULT 0,
                    send_failures INTEGER NOT NULL DEFAULT 0,
                    observe_failures INTEGER NOT NULL DEFAULT 0,
                    last_dispatch_at REAL,
                    idle_since REAL,
                    last_turn_state TEXT,
                    reason TEXT,
                    idempotency_key TEXT UNIQUE,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_direct_tasks_active "
                "ON direct_tasks(completed_at, target)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS direct_task_meta (key TEXT PRIMARY KEY, value TEXT)")
            # pf-fence-v1 high-water mark per fence authority. Same file as
            # direct_tasks so the stale check and the dt_* insert share ONE
            # transaction; durable across restart.
            connection.execute(
                "CREATE TABLE IF NOT EXISTS direct_task_fences (authority TEXT PRIMARY KEY, "
                "generation INTEGER NOT NULL, holder TEXT NOT NULL, updated_at REAL NOT NULL)")
        with self._connection() as connection:
            # Serialized: two servers (stdio + HTTP) may open the store at once.
            connection.execute("BEGIN IMMEDIATE")
            existing = {row["name"] for row in connection.execute(
                "PRAGMA table_info(direct_tasks)").fetchall()}
            for name, kind in self._ADDED_COLUMNS:
                if name not in existing:
                    try:
                        connection.execute(f"ALTER TABLE direct_tasks ADD COLUMN {name} {kind}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_direct_tasks_instance "
                "ON direct_tasks(session_instance) WHERE completed_at IS NULL")
        with contextlib.suppress(OSError):
            self.path.chmod(0o600)

    @contextlib.contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["steps"] = json.loads(result["steps"])
        return result

    @staticmethod
    def _fence_admit(connection: sqlite3.Connection, fence: dict[str, Any]) -> tuple[str, int] | None:
        """Inside the caller's transaction: None if admitted (high-water mark
        raised to this generation), else ``(error, stored generation)``.

        D1 mints every generation for exactly one holder, so the same
        generation presented by a different holder is a forgery or a replay
        (review F2): FENCE_HOLDER_MISMATCH, nothing stored or sent."""
        row = connection.execute("SELECT generation, holder FROM direct_task_fences WHERE authority = ?",
                                 (fence["authority"],)).fetchone()
        if row is not None and fence["generation"] < row["generation"]:
            return "FENCE_STALE", int(row["generation"])
        if row is not None and fence["generation"] == row["generation"] and fence["holder"] != row["holder"]:
            return "FENCE_HOLDER_MISMATCH", int(row["generation"])
        connection.execute(
            "INSERT INTO direct_task_fences (authority, generation, holder, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(authority) DO UPDATE SET generation = excluded.generation, holder = excluded.holder, "
            "updated_at = excluded.updated_at WHERE excluded.generation >= direct_task_fences.generation",
            (fence["authority"], fence["generation"], fence["holder"], _now()))
        return None

    def fence_generation(self, authority: str) -> int | None:
        with self._connection() as connection:
            row = connection.execute("SELECT generation FROM direct_task_fences WHERE authority = ?",
                                     (authority,)).fetchone()
        return None if row is None else int(row["generation"])

    def fence_superseded(self, task_id: str) -> bool:
        """True when the task's fence authority has moved past the generation
        the task was accepted or adopted under (a deposed holder's task)."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM direct_tasks t JOIN direct_task_fences f ON f.authority = t.fence_authority "
                "WHERE t.task_id = ? AND t.fence_generation < f.generation", (task_id,)).fetchone()
        return row is not None

    def insert(self, task: dict[str, Any], *, exclusive_target: bool = False,
               fence: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if fence is not None:
                # FIRST, in the same transaction as the insert: a stale holder
                # gets nothing -- no row, no dedup view, no send.
                refused = self._fence_admit(connection, fence)
                if refused is not None:
                    return {"fence_refused": refused[0], "current_generation": refused[1]}
            if task.get("idempotency_key"):
                existing = connection.execute(
                    "SELECT * FROM direct_tasks WHERE idempotency_key = ?",
                    (task["idempotency_key"],)).fetchone()
                if existing is not None:
                    if (fence is not None and existing["completed_at"] is None
                            and existing["target"] == task["target"]
                            # Review F7: a legacy row without a digest cannot
                            # prove it is the same request; never adopt it.
                            and existing["request_digest"] is not None
                            and existing["request_digest"] == task.get("request_digest")):
                        # The admitted (current) holder adopts the task, so
                        # its continuations are fenced by this generation.
                        # pf-fence-v2: the same generation RENEWS not_after
                        # (never lowers it); a higher generation replaces it.
                        # An untimed (v1) request at the SAME generation keeps
                        # the persisted bound: a rollback or mixed-version
                        # receiver must never erase it (Codex review of #173).
                        not_after = fence.get("not_after")
                        connection.execute(
                            "UPDATE direct_tasks SET fence_not_after = CASE "
                            "WHEN fence_generation = ? AND ? IS NULL THEN fence_not_after "
                            "WHEN fence_generation = ? AND fence_not_after IS NOT NULL "
                            "THEN MAX(fence_not_after, ?) ELSE ? END, "
                            "fence_authority = ?, fence_generation = ?, fence_holder = ? WHERE task_id = ?",
                            (fence["generation"], not_after, fence["generation"], not_after, not_after,
                             fence["authority"], fence["generation"], fence["holder"], existing["task_id"]))
                        existing = connection.execute("SELECT * FROM direct_tasks WHERE task_id = ?",
                                                      (existing["task_id"],)).fetchone()
                    return {**self._row(existing), "deduplicated": True}
            if exclusive_target:
                bare = task["target"].split("/", 1)[-1]
                active = connection.execute(
                    "SELECT * FROM direct_tasks WHERE completed_at IS NULL AND "
                    "(target IN (?, ?) OR (? = ? AND substr(target, instr(target, '/') + 1) = ?)) "
                    "ORDER BY created_at LIMIT 1", (task["target"], bare, task["target"], bare, bare)).fetchone()
                if active is not None:
                    return {**self._row(active), "conflict": True}
            values = {**task, "steps": json.dumps(task["steps"])}
            if fence is not None:
                values.update(fence_authority=fence["authority"], fence_generation=fence["generation"],
                              fence_holder=fence["holder"])
                if fence.get("not_after") is not None:
                    values["fence_not_after"] = fence["not_after"]
            columns = ", ".join(values)
            marks = ", ".join("?" for _ in values)
            connection.execute(f"INSERT INTO direct_tasks ({columns}) VALUES ({marks})",
                               tuple(values.values()))
            row = connection.execute("SELECT * FROM direct_tasks WHERE task_id = ?",
                                     (task["task_id"],)).fetchone()
        return self._row(row)

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE idempotency_key = ?", (key,)).fetchone())

    def update(self, task_id: str, *, expect_active: bool = True, **fields: Any) -> dict[str, Any] | None:
        """Update one task; with ``expect_active`` a finished task is left untouched."""
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        guard = " AND completed_at IS NULL" if expect_active else ""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(f"UPDATE direct_tasks SET {assignments} WHERE task_id = ?{guard}",
                               (*fields.values(), task_id))
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def bind_instance(self, task_id: str, instance: str, dispatch_target: str) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            conflict = connection.execute(
                "SELECT 1 FROM direct_tasks WHERE session_instance = ? "
                "AND completed_at IS NULL AND task_id != ?", (instance, task_id)
            ).fetchone()
            if conflict:
                connection.execute(
                    "UPDATE direct_tasks SET state = 'BLOCKED', reason = 'SESSION_INSTANCE_CONFLICT', "
                    "completed_at = ?, updated_at = ? WHERE task_id = ? AND completed_at IS NULL",
                    (_now(), _now(), task_id),
                )
                return self._row(connection.execute(
                    "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())
            connection.execute(
                "UPDATE direct_tasks SET session_instance = ?, dispatch_target = ? "
                "WHERE task_id = ? AND session_instance IS NULL AND completed_at IS NULL "
                "AND dispatches = 0 AND receipt IN (?, ?)",
                (instance, dispatch_target, task_id, RECEIPT_PERSISTED, RECEIPT_NOT_SENT))
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def active_instance(self, instance: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM direct_tasks WHERE session_instance = ? "
                "AND completed_at IS NULL LIMIT 2", (instance,)
            ).fetchall()
            return [self._row(row) for row in rows]

    def active(self, target: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as connection:
            if target is None:
                rows = connection.execute(
                    "SELECT * FROM direct_tasks WHERE completed_at IS NULL ORDER BY created_at").fetchall()
            else:
                bare = target.split("/", 1)[-1]
                rows = connection.execute(
                    "SELECT * FROM direct_tasks WHERE completed_at IS NULL AND "
                    "(target IN (?, ?) OR (? = ? AND substr(target, instr(target, '/') + 1) = ?)) "
                    "ORDER BY created_at", (target, bare, target, bare, bare)).fetchall()
        return [self._row(row) for row in rows]

    def claim_dispatch(self, task_id: str, expected_dispatches: int, expected_receipt: str | None,
                       *, not_after_floor: float | None = None, **fields: Any) -> dict[str, Any] | None:
        """Compare-and-swap the pre-send INPUT_SENT write. Returns None when
        another writer (a second process on the same store) already moved the
        task, so exactly one process ever sends a given dispatch."""
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE direct_tasks SET {assignments} WHERE task_id = ? AND completed_at IS NULL "
                "AND dispatches = ? AND receipt IS ? AND receipt IS NOT 'INPUT_SENT' "
                # pf-fence-v1: a deposed holder's task never claims a send.
                "AND (fence_authority IS NULL OR fence_generation >= COALESCE((SELECT f.generation "
                "FROM direct_task_fences f WHERE f.authority = direct_tasks.fence_authority), 0)) "
                # pf-fence-v2: enough lease left for skew + one bounded send.
                "AND (fence_not_after IS NULL OR (? IS NOT NULL AND fence_not_after > ?))",
                (*fields.values(), task_id, expected_dispatches, expected_receipt, not_after_floor, not_after_floor))
            if cursor.rowcount != 1:
                return None
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def claim_recovery(self, task_id: str, expected_attempts: int, *, not_after_floor: float | None = None,
                       **fields: Any) -> dict[str, Any] | None:
        """Compare-and-swap the Enter-only recovery claim (review F5).

        The fence predicate is evaluated in the SAME statement as the
        recovery_attempts increment, exactly as in claim_dispatch, so a
        takeover between "check" and "claim" cannot let a deposed holder's
        composer text be submitted. None when not claimed."""
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE direct_tasks SET {assignments}, recovery_attempts = ? WHERE task_id = ? "
                "AND completed_at IS NULL AND COALESCE(recovery_attempts, 0) = ? "
                "AND (fence_authority IS NULL OR fence_generation >= COALESCE((SELECT f.generation "
                "FROM direct_task_fences f WHERE f.authority = direct_tasks.fence_authority), 0)) "
                "AND (fence_not_after IS NULL OR (? IS NOT NULL AND fence_not_after > ?))",
                (*fields.values(), expected_attempts + 1, task_id, expected_attempts,
                 not_after_floor, not_after_floor))
            if cursor.rowcount != 1:
                return None
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def set_meta(self, key: str, value: str) -> None:
        with self._connection() as connection:
            connection.execute("INSERT INTO direct_task_meta (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def get_meta(self, key: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute("SELECT value FROM direct_task_meta WHERE key = ?",
                                     (key,)).fetchone()
        return None if row is None else row["value"]


_NEXT_ACTIONS = {
    "DISPATCHING": ("none -- the server is verifying that the agent actually received the "
                    "prompt; check supervise_status(task_id) when asked. Do not resend."),
    "RUNNING": ("none -- execution was observed; the server continues the task until an "
                "explicit TMCP-DONE/TMCP-BLOCKED. Check supervise_status(task_id) when asked."),
    "WAITING_INPUT": ("a human must resolve the session's prompt/dialog (inspect the target; "
                      "never auto-trust a hooks review). If it clears before dispatch, supervision "
                      "stays parked to prevent repeating the prompt; cancel before starting an "
                      "explicitly approved retry."),
    "STUCK_COMPOSER": ("the prompt is sitting unsent in the agent composer; the server tries a "
                       "bounded Enter-only recovery. If it persists, press Enter in the session "
                       "or supervise_cancel. Never resend the text."),
    "DISPATCH_UNCERTAIN": ("no independent evidence the agent received the prompt. Inspect the "
                           "target; if it really was not received, supervise_cancel and "
                           "supervise again with a NEW idempotency_key. Do not resend blindly."),
    "DONE": "none -- explicitly completed",
    "BLOCKED": "read `reason`; a human decision is needed",
    "CANCELLED": "none",
    "FAILED": "read `reason`",
}


_FENCE_AUTHORITY = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_FENCE_HOLDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}")
FENCE_CAPABILITY = "pf-fence-v1"
FENCE_V2_CAPABILITY = "pf-fence-v2"
# pf-fence-v2 defaults (seconds). PF D1 must use takeover_grace >= 2*skew + send_budget.
DEFAULT_FENCE_SKEW_SECONDS = 5.0
DEFAULT_FENCE_SEND_BUDGET_SECONDS = 25.0
DEFAULT_FENCE_MAX_LEASE_SECONDS = 3600.0
PIN_CAPABILITY = "session-pin-v1"
# authority -> SDK-authenticated service ids (DispatchPrincipal.service) allowed
# to present a fence for it. An authority with no service fails closed.
DEFAULT_FENCE_AUTHORITIES: dict[str, frozenset[str]] = {"projectflow-supervisor": frozenset()}


def parse_fence_authorities(raw: str) -> dict[str, frozenset[str]]:
    """``"authority=svc1|svc2,other=svc3"``. A bare ``authority`` binds no service
    (every fenced call for it is refused until a service is configured)."""
    result: dict[str, frozenset[str]] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, _, services = entry.partition("=")
        name = name.strip()
        if not _FENCE_AUTHORITY.fullmatch(name):
            continue
        result[name] = frozenset(svc.strip() for svc in services.split("|") if svc.strip())
    return result


def validate_fence(fence: Any, allowed: Any, *, v2: bool = False) -> dict[str, Any] | None:
    """A pf-fence-v1 fence (or, with ``v2``, a pf-fence-v2 fence that also
    carries a finite epoch ``not_after``), or None when malformed/not allowed.
    Without ``v2`` the v1 shape is exact: ``not_after`` is INVALID_FENCE."""
    keys = {"authority", "generation", "holder"}
    if not isinstance(fence, dict) or set(fence) not in ((keys, keys | {"not_after"}) if v2 else (keys,)):
        return None
    not_after = fence.get("not_after")
    if not_after is not None and (isinstance(not_after, bool) or not isinstance(not_after, (int, float))
                                  or not math.isfinite(not_after) or not_after <= 0):
        return None
    authority, generation, holder = fence["authority"], fence["generation"], fence["holder"]
    if not (isinstance(authority, str) and _FENCE_AUTHORITY.fullmatch(authority) and authority in allowed):
        return None
    if isinstance(generation, bool) or not isinstance(generation, int) or not 0 < generation < 2 ** 63:
        return None
    if not (isinstance(holder, str) and _FENCE_HOLDER.fullmatch(holder)):
        return None
    result = {"authority": authority, "generation": generation, "holder": holder}
    if not_after is not None:
        result["not_after"] = float(not_after)
    return result


class DirectTaskSupervisor:
    """Drives supervised tasks. All I/O goes through injected, guarded callables.

    ``send(target, text, idempotency_key)`` -> dict with ``status``
    (``SUBMIT_CONFIRMED`` on success) and ``evidence.delivery_state``;
    ``status(target)`` -> dict with ``state``/``reason`` or ``error``;
    ``tail(target, lines)`` -> dict with ``output``; optional
    ``activate(target, idempotency_key)`` presses Enter on the composer's own
    content (guarded, never retypes text) for a stuck-composer recovery. In
    production these are CompactTerminalTools' own guarded send/status/tail,
    so authorization is re-checked on every dispatch.

    Issue #52 contract: persist before send; a submit receipt is never
    RUNNING -- only an independent observation (busy footer, an answer after
    the echoed prompt, or the marker) is; an unconfirmed outcome is verified by
    observation, never by a blind resend.
    """

    def __init__(self, store: DirectTaskStore, *, send: Callable[[str, str, str], dict],
                 status: Callable[[str], dict], tail: Callable[[str, int], dict],
                 activate: Callable[[str, str], dict] | None = None,
                 pinned_send: Callable[[str, str, str, str], dict] | None = None,
                 require_instance: bool = False,
                 fence_enabled: bool = False,
                 fence_authorities: Any = None,
                 fence_v2: bool = False,
                 fence_skew_seconds: float = DEFAULT_FENCE_SKEW_SECONDS,
                 fence_send_budget_seconds: float = DEFAULT_FENCE_SEND_BUDGET_SECONDS,
                 fence_max_lease_seconds: float = DEFAULT_FENCE_MAX_LEASE_SECONDS,
                 clock: Callable[[], float] = _now,
                 settle_seconds: float = DEFAULT_SETTLE_SECONDS,
                 accept_wait_seconds: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.store = store
        self._send = send
        self._status = status
        self._tail = tail
        self._activate = activate
        self._pinned_send = pinned_send
        self._require_instance = require_instance
        self._fence_enabled = bool(fence_enabled)
        # pf-fence-v2 needs v1 (it is v1 plus a time bound).
        self._fence_v2 = bool(fence_v2) and self._fence_enabled
        self._fence_skew = float(fence_skew_seconds)
        self._fence_send_budget = float(fence_send_budget_seconds)
        self._fence_max_lease = float(fence_max_lease_seconds)
        authorities = DEFAULT_FENCE_AUTHORITIES if fence_authorities is None else fence_authorities
        if not isinstance(authorities, dict):  # legacy: a set of names binds no service
            authorities = {name: frozenset() for name in authorities}
        self._fence_authorities = {name: frozenset(services) for name, services in authorities.items()}
        self.clock = clock
        self.settle_seconds = float(settle_seconds)
        self.accept_wait_seconds = float(accept_wait_seconds)
        self._sleep = sleep
        self._lock = threading.Lock()

    # -- public API ----------------------------------------------------------

    def start(self, target: str, *, text: str | None = None, steps: list[str] | None = None,
              max_continuations: int | None = None, continue_text: str | None = None,
              mode: str = "auto", idempotency_key: str | None = None,
              title: str | None = None, principal: DispatchPrincipal | None = None,
              fence: Any = None) -> dict[str, Any]:
        if fence is not None:
            # pf-fence-v1: refused before anything is persisted or sent.
            if not self._fence_enabled:
                return {"status": "FAILED", "error": "FENCE_UNSUPPORTED"}
            raw_fence = fence
            fence = validate_fence(fence, self._fence_authorities, v2=self._fence_v2)
            if fence is None:
                return {"status": "FAILED", "error": "INVALID_FENCE"}
            if self._fence_v2 and "not_after" not in fence:
                # v2 receivers fail closed on an untimed fence.
                return {"status": "FAILED", "error": "FENCE_NOT_AFTER_REQUIRED"}
            del raw_fence
            # The authority is bound to an SDK-authenticated service identity
            # (DispatchPrincipal.service, built server-side from the validated
            # token, never from caller arguments). No trusted identity on this
            # transport -> fail closed before the high-water mark is touched.
            service = principal.service if isinstance(principal, DispatchPrincipal) else None
            if not service or principal.channel != "mcp":
                return {"status": "FAILED", "error": "FENCE_PRINCIPAL_REQUIRED"}
            if service not in self._fence_authorities.get(fence["authority"], frozenset()):
                return {"status": "FAILED", "error": "FENCE_PRINCIPAL_NOT_AUTHORIZED"}
            if "not_after" in fence:
                now = self.clock()
                if fence["not_after"] > now + self._fence_max_lease:
                    return {"status": "FAILED", "error": "INVALID_FENCE", "reason": "not_after too far ahead"}
                if now + self._fence_skew + self._fence_send_budget >= fence["not_after"]:
                    # The same floor as every claim (no task that could never be
                    # dispatched). Before the high-water mark: nothing persisted or sent.
                    return {"status": "FAILED", "error": "FENCE_EXPIRED",
                            "fence": {"authority": fence["authority"], "not_after": fence["not_after"]}}
        items = [item for item in ([text] if text else []) + list(steps or [])]
        if not items:
            return {"status": "FAILED", "error": "TEXT_OR_STEPS_REQUIRED"}
        if len(items) > MAX_STEPS or any(
                not isinstance(item, str) or not item.strip() or len(item) > MAX_TEXT_CHARS
                for item in items):
            return {"status": "FAILED", "error": "INVALID_STEPS",
                    "limits": {"max_steps": MAX_STEPS, "max_chars": MAX_TEXT_CHARS}}
        if max_continuations is None:
            max_continuations = DEFAULT_MAX_CONTINUATIONS
        if (isinstance(max_continuations, bool) or not isinstance(max_continuations, int)
                or not 0 <= max_continuations <= MAX_CONTINUATIONS_CAP):
            return {"status": "FAILED", "error": "INVALID_MAX_CONTINUATIONS",
                    "allowed": f"0..{MAX_CONTINUATIONS_CAP}"}
        if continue_text is not None and (not isinstance(continue_text, str)
                                          or not continue_text.strip()
                                          or len(continue_text) > MAX_TEXT_CHARS):
            return {"status": "FAILED", "error": "INVALID_CONTINUE_TEXT"}
        if mode not in {"auto", "agent", "shell"}:
            return {"status": "FAILED", "error": "INVALID_MODE", "allowed": ["auto", "agent", "shell"]}
        if title is not None and (not isinstance(title, str) or not title.strip() or len(title) > 512):
            return {"status": "FAILED", "error": "INVALID_TITLE"}
        principal = principal or DispatchPrincipal("internal")
        request_digest = hashlib.sha256(json.dumps(
            [target, items, title, mode, continue_text, max_continuations,
             principal.channel, principal.service, principal.requester],
            ensure_ascii=True, separators=(",", ":"),
        ).encode()).hexdigest()
        if idempotency_key and fence is None:
            # Idempotency first: a retried supervise (lost response, new
            # client, sidecar timeout) returns the SAME task, whatever state
            # it reached, and never sends anything again. A fenced call skips
            # these unfenced reads: its stale check must come first, inside
            # the insert transaction below.
            existing = self.store.by_idempotency_key(idempotency_key)
            if existing is not None:
                return self._deduplicated(existing, request_digest, target)
        active = self.store.active(target) if fence is None else []
        if active:
            return {"status": "FAILED", "error": "TARGET_HAS_ACTIVE_SUPERVISED_TASK",
                    "task": self._view(active[0]),
                    "next_action": "complete or cancel that task first (supervise_complete / supervise_cancel)"}
        task_id = f"dt_{uuid.uuid4().hex[:16]}"
        # Lets a step reference its own task, e.g. a final shell step
        # `printf 'TMCP-%s:%s\n' DONE {TMCP_TASK_ID}` completes explicitly.
        items = [item.replace(TASK_ID_PLACEHOLDER, task_id) for item in items]
        now = self.clock()
        # PERSIST FIRST: the task and its stable id exist before anything is
        # observed or sent, so a crash, a timeout or a lost response can never
        # lose it, and the caller always gets a task_id back.
        task = self.store.insert({
            "task_id": task_id, "target": target, "mode": mode, "state": "DISPATCHING",
            "receipt": RECEIPT_PERSISTED, "steps": items, "continue_text": continue_text,
            "max_continuations": max_continuations, "idempotency_key": idempotency_key,
            "created_at": now, "updated_at": now, "title": title, "request_digest": request_digest,
            "dispatch_channel": principal.channel, "dispatch_service": principal.service,
            "verified_requester": principal.requester,
        }, exclusive_target=True, fence=fence)
        if task.get("fence_refused"):
            return {"status": "FAILED", "error": task["fence_refused"],
                    "fence": {"authority": fence["authority"], "current": task["current_generation"]}}
        echo = {"fence": {"authority": fence["authority"], "accepted": fence["generation"]}} if fence else {}
        if task.get("conflict"):
            return {"status": "FAILED", "error": "TARGET_HAS_ACTIVE_SUPERVISED_TASK",
                    "task": self._view(task), **echo,
                    "next_action": "complete or cancel that task first (supervise_complete / supervise_cancel)"}
        if task.get("deduplicated"):
            if fence is not None and task.get("request_digest") is None:
                # Review F7: a fenced caller is never handed an unadoptable
                # legacy row as if it were its own (the fence stays unchanged).
                return {"status": "FAILED", "error": "FENCE_ADOPT_UNVERIFIABLE", "task_id": task["task_id"],
                        "next_action": "legacy task without a request digest: cancel it or let it finish"}
            return {**self._deduplicated(task, request_digest, target), **echo}
        with self._lock:
            task = self._tick_task(task)
        task = self._await_acceptance(task)
        status = "BLOCKED" if (task["state"] == "DISPATCH_UNCERTAIN"
                                or task.get("receipt") == RECEIPT_UNCERTAIN) else (
            "OK" if task["state"] in ACTIVE_STATES or task["state"] == "DONE" else "FAILED")
        return {"status": status,
                "task": self._view(task), **echo}

    def capabilities(self) -> list[str]:
        """Read-only receiver capability surface (no task is read or ticked)."""
        caps = []
        if self._require_instance and self._pinned_send is not None:
            caps.append(PIN_CAPABILITY)
        if self._fence_enabled:
            caps.append(FENCE_CAPABILITY)
        if self._fence_v2:
            caps.append(FENCE_V2_CAPABILITY)
        return caps

    def _park_superseded(self, task: dict[str, Any]) -> dict[str, Any]:
        return self.store.update(
            task["task_id"], state="WAITING_INPUT", wait_reason="FENCE_SUPERSEDED",
            reason=("FENCE_SUPERSEDED: the fence authority moved past this task's generation; "
                    "no input is sent until the current holder adopts it (supervise with the "
                    "same idempotency_key and its fence)"))

    def _deduplicated(self, task, request_digest, target):
        prior = task.get("request_digest")
        if task["target"] != target or (prior is not None and prior != request_digest):
            return {"status": "FAILED", "error": "IDEMPOTENCY_CONFLICT"}
        status = "BLOCKED" if (task["state"] == "DISPATCH_UNCERTAIN"
                                or task.get("receipt") == RECEIPT_UNCERTAIN) else "OK"
        return {"status": status, "deduplicated": True, "task": self._view(task)}

    def get(self, task_id: str, *, refresh: bool = True) -> dict[str, Any]:
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            return {"status": "FAILED", "error": "INVALID_TASK_ID"}
        task = self.store.get(task_id)
        if task is None:
            return {"status": "FAILED", "error": "UNKNOWN_TASK_ID"}
        if refresh:
            with self._lock:
                task = (self._tick_task(task) if task["completed_at"] is None
                        else self._late_completion(task))
        return {"status": "OK", "task": self._view(task)}

    def get_by_key(self, idempotency_key: str, *, refresh: bool = True) -> dict[str, Any]:
        """Status for a client that lost the task_id but kept its key."""
        task = self.store.by_idempotency_key(idempotency_key) if idempotency_key else None
        if task is None:
            return {"status": "FAILED", "error": "UNKNOWN_IDEMPOTENCY_KEY"}
        return self.get(task["task_id"], refresh=refresh)

    def complete(self, task_id: str, *, outcome: str = "DONE", reason: str | None = None) -> dict[str, Any]:
        outcome = (outcome or "DONE").upper()
        if outcome not in {"DONE", "BLOCKED"}:
            return {"status": "FAILED", "error": "INVALID_OUTCOME", "allowed": ["DONE", "BLOCKED"]}
        return self._finish(task_id, outcome, reason or f"explicit {outcome} from client")

    def cancel(self, task_id: str, *, reason: str | None = None) -> dict[str, Any]:
        return self._finish(task_id, "CANCELLED", reason or "cancelled by client")

    def active_for(self, target: str) -> list[dict[str, Any]]:
        return [self._view(task) for task in self.store.active(target)]

    def annotation(self, target: str, *, session_instance: str | None = None) -> dict[str, Any] | None:
        """What a caller must know when a pane reads IDLE: the task is not over."""
        active = (self.store.active_instance(session_instance) if session_instance
                  else self.store.active(target))
        if len(active) != 1:
            return None
        task = active[0]
        if (task.get("session_instance") or session_instance) and task.get("session_instance") != session_instance:
            return None
        return {
            "task_id": task["task_id"],
            "instance_verified": bool(session_instance),
            "current_task_verified": bool(session_instance and task.get("receipt") == RECEIPT_EXECUTION_ACCEPTED), "task_state": task["state"],
            "receipt": task.get("receipt"),
            "business_complete": False,
            "note": ("IDLE/composer means the agent turn ended, not that the supervised task is "
                     "done. The server continues it until an explicit DONE/BLOCKED, "
                     "WAITING_INPUT, cancel, or the continuation limit; do not resend."),
        }

    def tick(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        with contextlib.suppress(Exception):
            self.store.set_meta("last_tick_at", repr(self.clock()))
        for task in self.store.active():
            try:
                with self._lock:
                    task = self._tick_task(task)
            except Exception:  # noqa: BLE001 -- one bad task must not stall the rest
                _log.exception("direct task tick failed for %s", task.get("task_id"))
                continue
            counts[task["state"]] = counts.get(task["state"], 0) + 1
        return counts

    def watcher_health(self) -> dict[str, Any]:
        raw = None
        with contextlib.suppress(Exception):
            raw = self.store.get_meta("last_tick_at")
        if raw is None:
            return {"alive": False, "last_tick_age_s": None}
        age = max(0.0, self.clock() - float(raw))
        return {"alive": age <= max(30.0, LOOP_INTERVAL_SECONDS * 10),
                "last_tick_age_s": round(age, 1)}

    # -- internals -------------------------------------------------------------

    def _view(self, task: dict[str, Any]) -> dict[str, Any]:
        state = task["state"]
        next_action = _NEXT_ACTIONS.get(state, "inspect")
        if state == "DONE" and task.get("wait_reason") == "POST_COMPLETION_ADVISORY":
            next_action = ("task is complete; the Codex rate-limit model-switch menu still needs "
                           "owner attention. No model was selected automatically.")
        if state == "STUCK_COMPOSER" and (task.get("recovery_attempts") or 0) >= MAX_RECOVERY_ATTEMPTS:
            next_action = ("bounded Enter-only recovery is exhausted: press Enter in the session "
                           "or supervise_cancel. Never resend the text.")
        fence_view = {}
        if task.get("fence_authority"):
            # Computed live, never stored: a newer generation for the same
            # authority deposes this task's holder (its input is refused).
            fence_view = {"fence": {
                "authority": task["fence_authority"], "generation": task.get("fence_generation"),
                "superseded": self.store.fence_superseded(task["task_id"]),
                **({"not_after": task["fence_not_after"],
                    "expired": self.clock() + self._fence_skew + self._fence_send_budget
                    >= task["fence_not_after"]}
                   if task.get("fence_not_after") is not None else {})}}
        return {
            **fence_view,
            "task_id": task["task_id"], "target": task["target"], "mode": task["mode"],
            "agent": task.get("agent"),
            "state": state, "wait_reason": task.get("wait_reason"),
            "business_complete": state == "DONE",
            "attention_state": ("POST_COMPLETION_ADVISORY"
                                if task.get("wait_reason") == "POST_COMPLETION_ADVISORY"
                                else "NEEDS_INPUT" if state == "WAITING_INPUT" else "NONE"),
            "running_confirmed": task.get("accepted_at") is not None,
            "receipt": task.get("receipt") or ("LEGACY_UNVERIFIED" if task["dispatches"] else None),
            "receipts": {
                "persisted_at": task["created_at"],
                "input_sent_at": task.get("input_sent_at"),
                "submit_confirmed_at": task.get("submit_confirmed_at"),
                "execution_accepted_at": task.get("accepted_at"),
            },
            "submission_id": task.get("submission_id"),
            "turn_state": task.get("last_turn_state"),
            "steps_total": len(task["steps"]), "steps_dispatched": task["next_step"],
            "continuations": task["continuations"],
            "max_continuations": task["max_continuations"],
            "dispatches": task["dispatches"],
            "recovery_attempts": task.get("recovery_attempts") or 0,
            "reason": task.get("reason"),
            "last_error": task.get("last_error"), "last_error_hop": task.get("last_error_hop"),
            "late_completion": bool(task.get("late_completion")),
            "created_at": task["created_at"], "updated_at": task["updated_at"],
            "completed_at": task["completed_at"],
            "next_action": next_action,
            "watcher": self.watcher_health(),
            "marker_format": "TMCP-DONE:<task_id> | TMCP-BLOCKED:<task_id> <reason>",
        }

    def _finish(self, task_id: str, state: str, reason: str) -> dict[str, Any]:
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            return {"status": "FAILED", "error": "INVALID_TASK_ID"}
        with self._lock:
            task = self.store.get(task_id)
            if task is None:
                return {"status": "FAILED", "error": "UNKNOWN_TASK_ID"}
            if task["completed_at"] is not None:
                return {"status": "OK", "already_finished": True, "task": self._view(task)}
            task = self.store.update(task_id, state=state, reason=_clip(reason),
                                     completed_at=self.clock())
        return {"status": "OK", "task": self._view(task)}

    def _await_acceptance(self, task: dict[str, Any]) -> dict[str, Any]:
        """Bounded in-call look for execution evidence, so a fast start can
        honestly say RUNNING. Never resends; the loop carries the rest."""
        if self.accept_wait_seconds <= 0:
            return task
        deadline = self.clock() + self.accept_wait_seconds
        while (task["completed_at"] is None and task["state"] in ("DISPATCHING", "EXECUTION_ACCEPTED")
               and task.get("receipt") == RECEIPT_SUBMIT_CONFIRMED and self.clock() < deadline):
            self._sleep(1.0)
            with self._lock:
                task = self._tick_task(task)
        return task

    def _late_completion(self, task: dict[str, Any]) -> dict[str, Any]:
        """A marker printed after the task was failed by a limit or an
        outage still records the agent's explicit outcome."""
        if (task["state"] != "FAILED" or task.get("late_completion")
                or self.clock() - (task["completed_at"] or 0) > LATE_COMPLETION_WINDOW_SECONDS):
            return task
        tail = self._tail(task.get("dispatch_target") or task["target"], MARKER_TAIL_LINES)
        marker = find_marker(str(tail.get("output") or ""), task["task_id"]) if "error" not in tail else None
        if marker is None or not task.get("accepted_at"):
            return task
        observed = self._status(task.get("dispatch_target") or task["target"])
        if task.get("session_instance") and observed.get("session_instance") != task["session_instance"]:
            return task
        if str(observed.get("state") or "UNKNOWN").upper() != "IDLE":
            return task
        outcome, detail = marker
        return self.store.update(
            task["task_id"], expect_active=False, state=outcome, late_completion=1,
            reason=_clip(f"late completion after {task.get('reason')}: "
                         f"{detail or 'target printed TMCP-' + outcome}"))

    def _needle(self, task: dict[str, Any], text: str, advance: dict[str, Any]) -> str:
        """A string unique to THIS dispatch, for composer/echo checks."""
        task_id = task["task_id"]
        if task["mode"] == "agent" and "continuations" in advance and not task.get("continue_text"):
            return f"{task_id}, continuation {advance['continuations']}/"
        if task["mode"] == "agent" and f"supervised task {task_id}]" in text:
            return f"supervised task {task_id}]"
        return _collapse(text)[:40]

    def _next_text(self, task: dict[str, Any], now: float) -> tuple[str | None, dict[str, Any], dict[str, Any] | None]:
        """(text, counters to apply once typed, or a terminal update)."""
        if task["next_step"] < len(task["steps"]):
            text = task["steps"][task["next_step"]]
            if task["mode"] == "agent" and task["next_step"] == 0 and task["task_id"] not in text:
                # One line: a raw newline can submit an agent composer early.
                text = f"{text} {completion_instruction(task['task_id'])}"
            return text, {"next_step": task["next_step"] + 1}, None
        if task["mode"] == "agent" or task.get("continue_text"):
            if task["continuations"] >= task["max_continuations"]:
                return None, {}, {
                    "state": "FAILED", "completed_at": now,
                    "reason": (f"CONTINUATION_LIMIT_REACHED: {task['continuations']} continuations "
                               "without an explicit DONE/BLOCKED")}
            number = task["continuations"] + 1
            text = (task["continue_text"] or
                    continuation_prompt(task["task_id"], number, task["max_continuations"]))
            return text, {"continuations": number}, None
        # A shell has nothing sensible to "continue"; every step ran and no
        # explicit outcome was seen. Hold for one instead of guessing DONE.
        return None, {}, {
            "state": "WAITING_INPUT", "wait_reason": "AWAITING_EXPLICIT_COMPLETION",
            "reason": ("all steps dispatched; awaiting explicit completion (a TMCP-DONE marker "
                       "line or supervise_complete)")}

    def _dispatch(self, task: dict[str, Any], now: float) -> dict[str, Any]:
        if self._require_instance and not task.get("session_instance"):
            return self.store.update(
                task["task_id"], state="WAITING_INPUT", wait_reason="SESSION_INSTANCE_UNAVAILABLE",
                reason="Managed input requires a receiver-verified session instance",
            )
        """Send the next step or continuation; stop at an explicit limit."""
        task_id = task["task_id"]
        text, advance, terminal = self._next_text(task, now)
        if terminal is not None:
            return self.store.update(task["task_id"], **terminal)
        key = f"direct-task:{task['task_id']}:{task['dispatches'] + 1}:{task['send_failures']}"
        needle = self._needle(task, text, advance)
        # Persist the intent BEFORE the send: after a crash between here and
        # the result, the task is verified by observation, never re-typed.
        task = self.store.claim_dispatch(
            task["task_id"], task["dispatches"], task.get("receipt"),
            receipt=RECEIPT_INPUT_SENT, dispatch_key=key, dispatch_needle=needle,
            pending_advance=json.dumps(advance), input_sent_at=now, submit_confirmed_at=None,
            accepted_at=None,
            recovery_attempts=0, last_recovery_at=None, state="DISPATCHING", wait_reason=None,
            idle_since=None, not_after_floor=self._not_after_floor())
        if task is None:
            # Another process claimed this dispatch first, or (pf-fence-v1)
            # the claim was refused for a deposed holder: never send.
            if self.store.fence_superseded(task_id):
                return self._park_superseded(self.store.get(task_id))
            current = self.store.get(task_id)
            if self._fence_time_expired(current):
                return self._park_expired(current)
            return current
        try:
            sent = self._send_to_instance(task, text, key)
        except Exception as exc:  # noqa: BLE001 -- outcome unknown, verified below
            sent = {"status": "FAILED", "reason": type(exc).__name__, "evidence": {"delivery_state": "UNKNOWN"}}
        return self._record_send(task, sent, now)

    def _not_after_floor(self) -> float:
        """A claim needs the fence valid past skew + one bounded send."""
        return self.clock() + self._fence_skew + self._fence_send_budget

    def _fence_time_expired(self, task: dict[str, Any] | None) -> bool:
        return bool(task and task.get("completed_at") is None and task.get("fence_not_after") is not None
                    and task["fence_not_after"] <= self._not_after_floor())

    def _park_expired(self, task: dict[str, Any]) -> dict[str, Any]:
        if task.get("wait_reason") == "FENCE_EXPIRED":
            return task
        # The execution state is KEPT (RUNNING stays RUNNING): only input is
        # frozen, and a renew resumes exactly where the task was.
        return self.store.update(
            task["task_id"], wait_reason="FENCE_EXPIRED",
            reason=("FENCE_EXPIRED: the holder's lease bound (not_after) leaves no room for a send; "
                    "no input is sent until the holder renews (supervise with the same "
                    "idempotency_key, request and a later not_after) or a successor adopts"))

    def _send_to_instance(self, task, text, key):
        deadline = task.get("fence_not_after")
        if deadline is not None:
            # pf-fence-v2 (F4): the write must happen before not_after - skew,
            # checked here and again right before the first pane write.
            deadline = float(deadline) - self._fence_skew
            if self.clock() >= deadline:
                return {"status": "BLOCKED", "error": "SEND_DEADLINE_PASSED",
                        "evidence": {"delivery_state": "BLOCKED"}}
            if task.get("session_instance") is None or self._pinned_send is None:
                return {"status": "BLOCKED", "error": "SEND_DEADLINE_REQUIRES_PIN",
                        "evidence": {"delivery_state": "BLOCKED"}}
            return self._pinned_send(task.get("dispatch_target") or task["target"], text, key,
                                     task["session_instance"], deadline=deadline)
        instance = task.get("session_instance")
        if instance is None:
            if self._require_instance:
                return {"status": "BLOCKED", "error": "SESSION_INSTANCE_UNAVAILABLE"}
            return self._send(task["target"], text, key)
        if self._pinned_send is None:
            return {"status": "BLOCKED", "error": "PINNED_SEND_UNAVAILABLE"}
        return self._pinned_send(task.get("dispatch_target") or task["target"], text, key, instance)

    def _record_send(self, task: dict[str, Any], sent: dict[str, Any], now: float) -> dict[str, Any]:
        status = sent.get("status")
        evidence = sent.get("evidence") if isinstance(sent.get("evidence"), dict) else {}
        delivery = evidence.get("delivery_state") or evidence.get("submit_status")
        reason = _clip(f"{status}: {sent.get('reason') or sent.get('error') or ''}")
        advance = json.loads(task.get("pending_advance") or "{}")
        common = {**advance, "pending_advance": None,
                  "submission_id": sent.get("submission_id") or task.get("submission_id")}
        if status == "SUBMIT_CONFIRMED":
            # Transport accepted the submission. Keep execution unconfirmed
            # until the independent pane evidence below proves it ran.
            return self.store.update(
                task["task_id"], **common, dispatches=task["dispatches"] + 1, send_failures=0,
                last_dispatch_at=now, receipt=RECEIPT_SUBMIT_CONFIRMED, submit_confirmed_at=now,
                state="EXECUTION_ACCEPTED", last_turn_state="DISPATCHED", reason=None)
        if ((status == "BLOCKED" and sent.get("error"))
                or delivery in _DEFINITELY_NOT_TYPED and sent.get("error")):
            # Refused before anything was typed: safe to retry, bounded.
            failures = task["send_failures"] + 1
            update = {"receipt": RECEIPT_NOT_SENT, "send_failures": failures, "pending_advance": None,
                      "reason": _clip(f"dispatch not confirmed: {reason}"), "idle_since": None}
            if failures >= MAX_SEND_FAILURES:
                return self.store.update(task["task_id"], **update, state="BLOCKED", completed_at=now)
            return self.store.update(task["task_id"], **update)
        # Typed (or maybe typed) but unconfirmed: the step is consumed -- it
        # is in the pane -- and the outcome is settled by observation only.
        return self.store.update(
            task["task_id"], **common, dispatches=task["dispatches"] + 1, last_dispatch_at=now,
            receipt=RECEIPT_UNCERTAIN, last_turn_state="DISPATCHED",
            reason=_clip(f"dispatch outcome unconfirmed ({delivery or status}): verifying by "
                         f"observation, not resending: {reason}"))

    def _observe_failed(self, task: dict[str, Any], observed: dict[str, Any], now: float) -> dict[str, Any]:
        hop = _error_hop(observed)
        failures = task["observe_failures"] + 1
        detail = observed.get("detail") or observed.get("reason") or ""
        error = _clip(f"{observed.get('error') or 'not observable'}: {detail}")
        backoff = min(MAX_OBSERVE_BACKOFF_SECONDS, LOOP_INTERVAL_SECONDS * (2 ** min(failures, 5)))
        fields = {"observe_failures": failures, "last_error": error, "last_error_hop": hop,
                  "reason": _clip(f"target not observable ({hop}): {error}"),
                  "next_observe_at": now + backoff}
        if hop == "session":
            if failures >= MAX_OBSERVE_FAILURES // 4:
                return self.store.update(task["task_id"], **fields, state="FAILED", completed_at=now)
            return self.store.update(task["task_id"], **fields)
        since = task.get("unreachable_since") or now
        fields["unreachable_since"] = since
        if now - since >= NODE_UNREACHABLE_FAIL_SECONDS and failures >= MAX_OBSERVE_FAILURES:
            return self.store.update(task["task_id"], **fields, state="FAILED", completed_at=now)
        return self.store.update(task["task_id"], **fields)

    def _tick_task(self, task: dict[str, Any]) -> dict[str, Any]:
        task = self.store.get(task["task_id"]) or task
        if task["completed_at"] is not None:
            return task
        if task.get("fence_authority") and self.store.fence_superseded(task["task_id"]):
            # pf-fence-v1: a deposed holder's task is frozen (no observation
            # driven transition, no input) until the current holder adopts it.
            # The claim_dispatch CAS below is the atomic guarantee; this keeps
            # the typed reason stable.
            if task.get("wait_reason") == "FENCE_SUPERSEDED":
                return task
            return self._park_superseded(task)
        if self._fence_time_expired(task):
            # pf-fence-v2: past the holder's lease bound the task is frozen in
            # a typed, durable state (no observation-driven transition, no
            # input) until the holder renews or a successor adopts it. The
            # claim CAS is the atomic guarantee; this keeps the reason stable.
            return self._park_expired(task)
        if task.get("wait_reason") == "FENCE_EXPIRED":
            # Renewed or adopted with a later bound: resume where it was.
            task = self.store.update(task["task_id"], wait_reason=None, reason=None)
        now = self.clock()
        if task.get("next_observe_at") and now < task["next_observe_at"]:
            return task
        observed = self._status(task.get("dispatch_target") or task["target"])
        if "error" in observed or observed.get("exists") is False:
            return self._observe_failed(task, observed, now)
        instance = observed.get("session_instance")
        if (instance and task.get("receipt") in (RECEIPT_PERSISTED, RECEIPT_NOT_SENT)
                and not task.get("session_instance") and task["dispatches"] == 0):
            node, session = observed.get("node_id"), observed.get("session")
            route = task["target"]
            if (observed.get("target_type") == "session"
                    and isinstance(node, str) and node and isinstance(session, str) and session):
                route = f"session:{node}/{session}"
            task = self.store.bind_instance(task["task_id"], instance, route)
            if task["completed_at"] is not None:
                return task
        if task.get("session_instance") and instance != task["session_instance"]:
            if not instance:
                return self._observe_failed(task, {"error": "SESSION_INSTANCE_UNAVAILABLE"}, now)
            return self.store.update(task["task_id"], state="BLOCKED", completed_at=now,
                                     reason="SESSION_INSTANCE_CHANGED", wait_reason=None)
        turn_state = str(observed.get("state") or "UNKNOWN").upper()
        base = {"observe_failures": 0, "last_turn_state": turn_state, "unreachable_since": None,
                "next_observe_at": None}
        if task.get("last_error_hop"):
            base.update(last_error=None, last_error_hop=None)
        if task["mode"] == "auto":
            agent = agent_of(observed)
            if agent is None:
                if now - task["created_at"] >= MODE_RESOLVE_TIMEOUT_SECONDS:
                    return self.store.update(
                        task["task_id"], **base, state="FAILED", completed_at=now,
                        reason=("MODE_UNRESOLVED: could not identify the pane's CLI; nothing was "
                                "sent. Retry supervise with args.mode=agent or shell."))
                return self.store.update(task["task_id"], **base,
                                         reason="MODE_UNRESOLVED: waiting to identify the pane's CLI")
            task = self.store.update(task["task_id"], mode="shell" if agent == "shell" else "agent",
                                     agent=None if agent == "shell" else agent)
        elif not task.get("agent") and (agent := agent_of(observed)) in _AGENT_HINTS:
            task = self.store.update(task["task_id"], agent=agent)

        output = None
        if turn_state != "RUNNING" or task.get("receipt") != RECEIPT_EXECUTION_ACCEPTED:
            tail = self._tail(task.get("dispatch_target") or task["target"], MARKER_TAIL_LINES)
            output = str(tail.get("output") or "") if "error" not in tail else None
            marker = find_marker(output or "", task["task_id"])
            if (marker is not None and task.get("accepted_at")
                    and turn_state == "IDLE"):
                outcome, detail = marker
                return self.store.update(
                    task["task_id"], **base, state=outcome, completed_at=now, wait_reason=None,
                    reason=_clip(detail or f"target printed TMCP-{outcome}"))
            if (marker is not None and marker[0] == "DONE"
                    and task.get("receipt") == RECEIPT_EXECUTION_ACCEPTED
                    and task.get("dispatches", 0) > 0 and task.get("accepted_at")
                    and task.get("agent") == "codex" and agent_of(observed) == "codex"
                    and turn_state == "WAITING_INPUT"
                    and codex_rate_limit_model_switch_menu(output or "")
                    and _rate_limit_menu_follows_done_marker(output or "", task["task_id"])
                    and _done_marker_follows_dispatch_echo(
                        output or "", task["task_id"], task.get("dispatch_needle") or "")):
                return self.store.update(
                    task["task_id"], **base, state="DONE", completed_at=now,
                    wait_reason="POST_COMPLETION_ADVISORY",
                    reason="explicit completion marker verified after the current dispatch; "
                           "Codex rate-limit model-switch menu remains for owner attention")

        receipt = task.get("receipt")
        if task["dispatches"] == 0 and receipt in (None, RECEIPT_PERSISTED, RECEIPT_NOT_SENT):
            return self._first_dispatch(task, base, turn_state, observed, output, now)
        if receipt in (RECEIPT_INPUT_SENT, RECEIPT_SUBMIT_CONFIRMED, RECEIPT_UNCERTAIN):
            return self._verify_acceptance(task, base, turn_state, observed, output, now)
        return self._supervise_running(task, base, turn_state, observed, now)

    def _first_dispatch(self, task, base, turn_state, observed, output, now):
        bottom = "\n".join([line for line in (output or "").splitlines()
                             if line.strip()][-DIALOG_TAIL_LINES:])
        if (task.get("wait_reason") == "SESSION_INPUT_BEFORE_DISPATCH"
                and turn_state != "WAITING_INPUT"):
            # A dialog disappearing does not prove that its permission was
            # granted. Keep the durable task parked until an owner explicitly
            # starts a new attempt; otherwise a declined/out-of-root request
            # can be prompted again by the supervisor.
            return self.store.update(task["task_id"], **base, state="WAITING_INPUT",
                                     wait_reason="EXPLICIT_RESUME_REQUIRED", idle_since=None,
                                     reason="Permission/dialog cleared; explicit owner retry required")
        if (turn_state == "WAITING_INPUT" or _BOOT_DIALOG.search(bottom)
                or (task.get("agent") == "codex"
                    and codex_folder_trust_prompt((output or "").splitlines()))):
            # Never type into a dialog -- in particular never let our Enter
            # answer a hooks-review/trust menu. Nothing was sent.
            return self.store.update(task["task_id"], **base, state="WAITING_INPUT",
                                     wait_reason="SESSION_INPUT_BEFORE_DISPATCH", idle_since=None,
                                     reason=_clip(observed.get("reason")))
        if turn_state == "RUNNING":
            # Busy with something else: wait for it rather than queueing
            # text into a working agent.
            return self.store.update(task["task_id"], **base, state="DISPATCHING",
                                     wait_reason="TARGET_BUSY", idle_since=None)
        task = self.store.update(task["task_id"], **base, wait_reason=None)
        return self._dispatch(task, now)

    def _verify_acceptance(self, task, base, turn_state, observed, output, now):
        """Independent evidence that the agent took the dispatched prompt."""
        needle = task.get("dispatch_needle") or ""
        sent_at = task.get("input_sent_at") or task.get("last_dispatch_at") or now
        if task.get("receipt") == RECEIPT_INPUT_SENT:
            if now - sent_at < MAX_SEND_SECONDS:
                # Possibly a send still in flight in another process.
                return self.store.update(task["task_id"], **base)
            # Intent persisted, no result, and far older than any send: a
            # crash hit it. Apply the step (it may be in the pane) and verify.
            advance = json.loads(task.get("pending_advance") or "{}")
            task = self.store.update(task["task_id"], **advance, pending_advance=None,
                                     dispatches=task["dispatches"] + 1, last_dispatch_at=sent_at,
                                     receipt=RECEIPT_UNCERTAIN,
                                     reason="send outcome lost (restart/timeout); verifying by observation")
        holds = output is not None and composer_holds(output, needle)
        # A RUNNING read from the tmux activity-age fallback is a redraw, not
        # execution evidence (a dialog redraw reads the same); only the CLI's
        # own busy footer/adapter signal counts.
        accepted = (turn_state == "RUNNING" and not holds
                    and not (task["mode"] == "agent"
                             and _WEAK_RUNNING.search(str(observed.get("reason") or ""))))
        if not accepted and output is not None and not holds:
            if task["mode"] == "shell":
                accepted = bool(needle) and needle in _collapse(output) and turn_state == "IDLE"
            else:
                accepted = echoed_then_answered(output, needle)
        if accepted:
            return self.store.update(
                task["task_id"], **base, state="RUNNING", receipt=RECEIPT_EXECUTION_ACCEPTED,
                accepted_at=now, wait_reason=None, idle_since=None, reason=None,
                last_dispatch_at=now if turn_state != "RUNNING" else task.get("last_dispatch_at"))
        if turn_state == "WAITING_INPUT":
            return self.store.update(task["task_id"], **base, state="WAITING_INPUT",
                                     wait_reason="SESSION_INPUT", idle_since=None,
                                     reason=_clip(observed.get("reason")))
        if now - sent_at >= DISPATCH_ACK_DEADLINE_SECONDS:
            # Hold ownership: an uncertain dispatch may have executed. A timeout
            # must neither free the target nor authorize a duplicate send/cleanup.
            return self.store.update(
                task["task_id"], **base, state="BLOCKED", completed_at=None,
                wait_reason="DISPATCH_ACK_TIMEOUT",
                reason="Dispatch acknowledgment deadline exceeded; execution remains unknown. "
                       "Target retained; inspect/checkpoint before any retry or cleanup.")
        if holds:
            if now - sent_at < STUCK_GRACE_SECONDS:
                return self.store.update(task["task_id"], **base, state="DISPATCHING")
            return self._recover_stuck(task, base, now)
        since = max(sent_at, task.get("last_recovery_at") or 0)
        if now - since >= ACCEPT_TIMEOUT_SECONDS:
            return self.store.update(
                task["task_id"], **base, state="DISPATCH_UNCERTAIN",
                wait_reason="NO_EXECUTION_EVIDENCE",
                reason=_clip(f"submit not confirmed; {task.get('reason') or 'execution evidence absent'}; no execution evidence "
                             f"{now - sent_at:.0f}s after dispatch "
                             f"(turn {turn_state}, submitted prompt not identifiable in composer); not resending"))
        return self.store.update(task["task_id"], **base,
                                 state=("DISPATCH_UNCERTAIN" if task["state"] == "DISPATCH_UNCERTAIN"
                                        else "EXECUTION_ACCEPTED" if task.get("receipt") == RECEIPT_SUBMIT_CONFIRMED
                                        else "DISPATCHING"))

    def _recover_stuck(self, task, base, now):
        attempts = task.get("recovery_attempts") or 0
        fields = {**base, "state": "STUCK_COMPOSER", "wait_reason": "STUCK_COMPOSER"}
        if self._require_instance and not task.get("session_instance"):
            return self.store.update(task["task_id"], **fields, reason="Pinned recovery is unavailable")
        if (self._activate is None or attempts >= MAX_RECOVERY_ATTEMPTS
                # Recovery only when verified NOT executing: never press Enter
                # into a pane that is busy with a turn.
                or base.get("last_turn_state") == "RUNNING"
                or (task.get("last_recovery_at") and
                    now - task["last_recovery_at"] < RECOVERY_COOLDOWN_SECONDS)):
            reason = ("prompt is still in the composer"
                      + ("; bounded Enter-only recovery exhausted" if attempts >= MAX_RECOVERY_ATTEMPTS
                         else ""))
            return self.store.update(task["task_id"], **fields, reason=reason)
        key = f"direct-task:{task['task_id']}:recover:{task['dispatches']}:{attempts + 1}"
        claimed = self.store.claim_recovery(task["task_id"], attempts, **fields, last_recovery_at=now,
                                            not_after_floor=self._not_after_floor())
        if claimed is None:
            # Not claimed: deposed by a takeover (park, no Enter), the fence's
            # time bound ran out (v2), or another writer already took this
            # attempt. Never press Enter.
            current = self.store.get(task["task_id"]) or task
            if current.get("fence_authority") and self.store.fence_superseded(task["task_id"]):
                return self._park_superseded(current)
            if self._fence_time_expired(current):
                return self._park_expired(current)
            return current
        task = claimed
        try:
            if (task.get("session_instance") or self._require_instance
                    or task.get("fence_not_after") is not None):  # v2: the deadline needs the pinned path
                result = self._send_to_instance(task, "", key)
            else:
                result = self._activate(task["target"], key)
        except Exception as exc:  # noqa: BLE001
            result = {"status": "FAILED", "reason": type(exc).__name__}
        return self.store.update(
            task["task_id"],
            reason=_clip(f"prompt was still in the composer; Enter-only recovery "
                         f"{attempts + 1}/{MAX_RECOVERY_ATTEMPTS}: {result.get('status')}"))

    def _supervise_running(self, task, base, turn_state, observed, now):
        if turn_state == "WAITING_INPUT":
            return self.store.update(task["task_id"], **base, state="WAITING_INPUT",
                                     wait_reason="SESSION_INPUT", idle_since=None,
                                     reason=_clip(observed.get("reason")))
        if (task["state"] == "WAITING_INPUT"
                and task.get("wait_reason") == "SESSION_INPUT_BEFORE_DISPATCH"):
            # A dialog disappearing does not prove that its permission was
            # granted. Keep the durable task parked until an owner explicitly
            # starts a new attempt; otherwise a declined/out-of-root request
            # can be prompted again by the supervisor.
            return self.store.update(task["task_id"], **base, state="WAITING_INPUT",
                                     wait_reason="EXPLICIT_RESUME_REQUIRED", idle_since=None,
                                     reason="Permission/dialog cleared; explicit owner retry required")
        if task["state"] == "WAITING_INPUT" and task.get("wait_reason") == "AWAITING_EXPLICIT_COMPLETION":
            return self.store.update(task["task_id"], **base)
        if task["state"] in ("WAITING_INPUT", "STUCK_COMPOSER", "DISPATCH_UNCERTAIN"):
            # A human answered the prompt; supervision resumes.
            task = self.store.update(task["task_id"], state="EXECUTION_ACCEPTED",
                                     wait_reason=None, reason=None)
        if task["state"] == "EXECUTION_ACCEPTED":
            if turn_state == "RUNNING":
                return self.store.update(task["task_id"], **base, state="RUNNING",
                                         idle_since=None, reason=None)
            if turn_state == "IDLE":
                tail = self._tail(task.get("dispatch_target") or task["target"], MARKER_TAIL_LINES)
                marker = (find_marker(str(tail.get("output") or ""), task["task_id"])
                          if "error" not in tail else None)
                if marker is not None:
                    outcome, detail = marker
                    return self.store.update(
                        task["task_id"], **base, state=outcome, completed_at=now,
                        wait_reason=None,
                        reason=_clip(detail or f"target printed TMCP-{outcome}"),
                    )
                if (task["last_dispatch_at"] is not None
                        and now - task["last_dispatch_at"] >= EXECUTION_START_TIMEOUT_SECONDS):
                    return self.store.update(
                        task["task_id"], **base, state="FAILED", completed_at=now,
                        reason="EXECUTION_ACCEPTANCE_TIMEOUT: no running signal or completion marker within 300 seconds",
                    )
                return self.store.update(task["task_id"], **base, idle_since=None,
                                         reason="awaiting execution evidence")
        if turn_state != "IDLE":
            return self.store.update(task["task_id"], **base, idle_since=None)
        # The turn ended. Only an explicit marker (checked above) ends the task.
        if task["last_dispatch_at"] is not None and now - task["last_dispatch_at"] < self.settle_seconds:
            return self.store.update(task["task_id"], **base, idle_since=None)
        if task["idle_since"] is None:
            return self.store.update(task["task_id"], **base, idle_since=now)
        if now - task["idle_since"] < self.settle_seconds:
            return self.store.update(task["task_id"], **base)
        task = self.store.update(task["task_id"], **base)
        tail = self._tail(task.get("dispatch_target") or task["target"], MARKER_TAIL_LINES)
        notice = (usage_limit_notice(str(tail.get("output") or ""), task.get("dispatch_needle") or "")
                  if task["mode"] == "agent" and "error" not in tail else None)
        if notice:
            # Every further prompt would bounce off the same limit and burn
            # the continuation budget into a misleading FAILED; a human must
            # wait for the reset or switch account/model.
            return self.store.update(
                task["task_id"], state="BLOCKED", completed_at=now, wait_reason=None,
                reason=_clip(f"AGENT_USAGE_LIMIT: {notice}"))
        return self._dispatch(task, now)


class DirectTaskLoop:
    """Daemon ticker; supervision also advances on every status read."""

    def __init__(self, supervisor: DirectTaskSupervisor,
                 interval: float = LOOP_INTERVAL_SECONDS) -> None:
        self.supervisor = supervisor
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="direct-task-loop")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.supervisor.tick()
            except Exception:  # noqa: BLE001 -- keep supervising
                _log.exception("direct task loop tick failed")
