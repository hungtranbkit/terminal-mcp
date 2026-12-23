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
``TMCP-BLOCKED:<task_id> <reason>`` (spaces/tabs after the colon are
accepted). The instruction text sent to an agent deliberately never contains
the contiguous marker, so a prompt echoed in the pane can never complete its
own task.

This is direct-session orchestration only. It creates no queue rows and does
not depend on the retired queue. Prompts are stored here (they must survive a
restart to be dispatched) in their own database, never in the content-free
run journal.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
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
from .orchestration_policy import EXECUTOR_OWNER_REQUIREMENT_FIRST
from .redaction import redact_text
from .status import codex_rate_limit_model_switch_menu

_log = logging.getLogger(__name__)

#: Not finished. DISPATCHING = persisted and (being) sent, but no independent
#: observation yet proves the agent received it; RUNNING only after one does.
ACTIVE_STATES = ("DISPATCHING", "EXECUTION_ACCEPTED", "RUNNING", "WAITING_INPUT", "STUCK_COMPOSER",
                 # Autonomy VNext (opt-in tasks only): non-terminal waits that
                 # need no human. True owner blockers stay terminal BLOCKED.
                 "RECOVERING", "WAITING_DEPENDENCY",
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
#: A node idle-guard refusal of a CONTINUATION (the supervisor's own send,
#: not the caller's first "only if idle now" dispatch) means "not now":
#: nothing was typed, wait for a fresh settled IDLE. Bounded.
MAX_GUARD_REFUSALS = 10
GUARD_BACKOFF_SECONDS = 30.0          # doubles per refusal ...
GUARD_BACKOFF_MAX_SECONDS = 600.0     # ... capped: ~65 min before the bound
#: Background agents (Claude's footer list) keep a pane busy although its
#: composer is back; their live timers prove it. A list frozen this long is
#: stale display, not work. Live workers past the attention window are
#: surfaced (still nothing sent).
WORKERS_FROZEN_SECONDS = 60.0
WORKERS_ATTENTION_SECONDS = 7_200.0
_WORKER_ROW = re.compile(
    r"^\s*[◯◐◑◒◓○]\s+[\w.-]+\s+\S.*?\b\d+[smh](?:\s+\d+[sm])?\s+·\s+[↓↑]\s*[\d.,]+[kKmM]?\s+tokens\s*$")
_WORKERS_META = "background_workers:"
#: Every field claim_dispatch overwrites; a send the node guard refused
#: typed nothing, so all of them are restored (independent review 16).
_CLAIM_FIELDS = ("receipt", "dispatch_key", "dispatch_needle", "input_sent_at",
                 "submit_confirmed_at", "accepted_at", "recovery_attempts",
                 "last_recovery_at", "state", "wait_reason")
_REFUSALS_META = "guard_refusals:"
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
#: Autonomy marker reconciliation (enrolled tasks): a marker printed while
#: the pane still reads RUNNING is accepted only when stable this long.
_MARKER_META = "autonomy_marker:"
MARKER_STABLE_OBSERVATIONS = 3
MARKER_STABLE_SECONDS = 60.0          # pane RUNNING only by tmux activity age
MARKER_STABLE_SECONDS_STRONG = 300.0  # the CLI's own busy signal
MARKER_CHECK_INTERVAL_SECONDS = 15.0
MARKER_ATTENTION_SECONDS = 1_800.0    # unconfirmable marker -> surfaced, never silent
MARKER_RECONCILE_TAIL_LINES = 400     # long output must not evict the dispatch echo
# Spinner/timer rows only: real progress ("Processed 120 tokens", "[ 42%]")
# must still count (independent review 6).
# A row that IS a spinner (glyph + verb + ellipsis, or the interrupt hint).
# Inline timings inside real output ("Processed 120 tokens (3s · 40/s)") are
# progress. Residual, bounded by max=: a frozen run printing a live elapsed
# counter reads as progress.
_PROGRESS_NOISE = re.compile(r"^\s*[✻✶✳✢✽·*]\s*\w+…|esc to interrupt\)?\s*$")
# The CLI's own footer hints: the row must START with one (after its glyphs),
# and only rows BELOW the empty composer may be footers (review 7).
_FOOTER_ROW = re.compile(
    r"^\s*[⏵⏸⧉]*\s*(?:\? for shortcuts|shift\+tab to cycle|accept edits on|auto-accept edits on|"
    r"bypass permissions on|plan mode on|\d{1,3}% context left|"
    r"context left until auto-compact: \d{1,3}%)(?:\s*\(shift\+tab to cycle\))?"
    r"(?:\s*·\s*(?:\? for shortcuts|shift\+tab to cycle|\d{1,3}% context left))*\s*$",
    re.IGNORECASE)
_BOX_ROW = re.compile(r"^\s*[╭╰╮╯─━═┌└┐┘│┃║ ]+$")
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
        f"continue. {EXECUTOR_OWNER_REQUIREMENT_FIRST} "
        "Only when every completion criterion is met and verified, print a "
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
        # Agents often print "TMCP-DONE: <id>" (a space after the colon, as
        # in prose); that is still the explicit marker for this exact id.
        _MARKER_PREFIX + r"TMCP-(DONE|BLOCKED):[ \t]*" + re.escape(task_id)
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


def pane_is_plain_shell(observed: dict[str, Any]) -> bool:
    """POSITIVE evidence that a plain shell owns the pane (not agent_of's
    fallback, which also answers "shell" for node/ssh/version-named agent
    processes). Used only to refuse a send, never to choose one."""
    from .adapters import SHELL_COMMANDS, normalize_command
    if agent_of(observed) in _AGENT_HINTS:
        return False
    for key in ("pane_current_command", "current_command"):
        if normalize_command(str(observed.get(key) or "")) in SHELL_COMMANDS:
            return True
    reason = str(observed.get("reason") or "")
    match = _COMMAND_IN_REASON.search(reason)
    if match and normalize_command(match.group(1)) in SHELL_COMMANDS:
        return True
    lowered = reason.lower()
    # Older node agents (before d744260) still report a quiet shell pane with
    # this reason and no command field; agent_of() already reads it as shell.
    return "shell prompt is back" in lowered or "shell pane has no tmux activity" in lowered


def _error_hop(observed: dict[str, Any]) -> str:
    code = str(observed.get("error") or "").upper()
    # Only authoritative absence is a session hop. ``exists=False`` riding on
    # a transport/authority error (node unreachable, location unknown, probe
    # timeout, authorization) proves nothing about the session: classifying
    # it as session-gone would fail the task fast and could make a merely
    # unobservable target look confirmed-dead. A bare ``exists=False`` with
    # no error is the local core's own definite answer and still counts.
    if code == "STATUS_PROBE_TIMEOUT":
        return "controller->node"
    if any(word in code for word in _NODE_ERRORS):
        return "node"
    if code in {"SESSION_NOT_FOUND", "SESSION_DELETED", "SESSION_RUNTIME_MISSING"}:
        return "session"
    if not code and observed.get("exists") is False:
        return "session"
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
        # Issue #118: a task started by `action=start` may only ever be typed
        # through the atomic node-side idle guard; a refusal is terminal.
        ("require_idle", "INTEGER NOT NULL DEFAULT 0"),
        # Rescope of #145: consecutive authoritative target-absence
        # observations, kept separate from observe_failures (which counts
        # every consecutive failure) so transport errors neither confirm
        # target loss nor lose their own bounded-failure liveness.
        ("target_gone_observations", "INTEGER NOT NULL DEFAULT 0"),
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

    def insert(self, task: dict[str, Any], *, exclusive_target: bool = False) -> dict[str, Any]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if task.get("idempotency_key"):
                existing = connection.execute(
                    "SELECT * FROM direct_tasks WHERE idempotency_key = ?",
                    (task["idempotency_key"],)).fetchone()
                if existing is not None:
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
                       expected_state: str | None = None,
                       refusal_gate: tuple[str, int, float] | None = None,
                       **fields: Any) -> dict[str, Any] | None:
        """Compare-and-swap the pre-send INPUT_SENT write. Returns None when
        another writer (a second process on the same store) already moved the
        task, so exactly one process ever sends a given dispatch.

        ``refusal_gate`` (meta key, expected refusal count, now): inside the
        same transaction, refuse the claim when another supervisor recorded
        a guard refusal since this one decided, or the back-off is still
        running (review 17)."""
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if refusal_gate is not None:
                meta_key, expected_n, now = refusal_gate
                row = connection.execute("SELECT value FROM direct_task_meta WHERE key = ?",
                                         (meta_key,)).fetchone()
                try:
                    gate = json.loads(row["value"]) if row is not None and row["value"] else {}
                except ValueError:
                    gate = {}
                gate = gate if isinstance(gate, dict) else {}
                if (int(gate.get("n") or 0) != expected_n
                        or now < float(gate.get("next_at") or 0)):
                    return None
            cursor = connection.execute(
                f"UPDATE direct_tasks SET {assignments} WHERE task_id = ? AND completed_at IS NULL "
                "AND dispatches = ? AND receipt IS ? AND receipt IS NOT 'INPUT_SENT'"
                + (" AND state = ?" if expected_state is not None else ""),
                (*fields.values(), task_id, expected_dispatches, expected_receipt,
                 *((expected_state,) if expected_state is not None else ())))
            if cursor.rowcount != 1:
                return None
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def restore_refused_claim(self, task_id: str, claimed_key: str, meta_key: str,
                              meta_value: str, /, **fields: Any) -> dict[str, Any] | None:
        """Atomically undo THIS process's INPUT_SENT claim after the node
        guard refused (nothing typed) and record the refusal: no crash can
        leave one without the other (review 17). None when the row is no
        longer this claim."""
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE direct_tasks SET {assignments} WHERE task_id = ? AND completed_at IS NULL "
                "AND receipt = 'INPUT_SENT' AND dispatch_key = ?",
                (*fields.values(), task_id, claimed_key))
            if cursor.rowcount != 1:
                return None
            connection.execute("INSERT INTO direct_task_meta (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                               (meta_key, meta_value))
            return self._row(connection.execute(
                "SELECT * FROM direct_tasks WHERE task_id = ?", (task_id,)).fetchone())

    def set_meta(self, key: str, value: str) -> None:
        with self._connection() as connection:
            connection.execute("INSERT INTO direct_task_meta (key, value) VALUES (?, ?) "
                               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def finish_if_active(self, task_id: str, **fields: Any) -> bool:
        """Terminal write as a CAS: True only for the single caller that moved
        the task out of the active set (a repeat or a racing peer gets False)."""
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE direct_tasks SET {assignments} WHERE task_id = ? AND completed_at IS NULL",
                (*fields.values(), task_id))
            return cursor.rowcount == 1

    def claim_meta(self, key: str, value: str) -> bool:
        """Insert only if absent; True for the single caller that inserted."""
        with self._connection() as connection:
            cursor = connection.execute("INSERT OR IGNORE INTO direct_task_meta (key, value) "
                                        "VALUES (?, ?)", (key, value))
            return cursor.rowcount == 1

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
    "RECOVERING": ("none -- an infra condition (node, SSH, disk, registry) is being cleared "
                   "within the task's recovery scope and budget; nothing is resent. Read "
                   "`autonomy.episodes` for attempts; supervise_cancel to stop."),
    "WAITING_DEPENDENCY": ("none -- the task waits for a usage reset, CI, another task or a Muse "
                           "job; the server polls and resumes the agent once. No prompts are sent "
                           "meanwhile. supervise_cancel to stop."),
    "DONE": "none -- explicitly completed",
    "BLOCKED": "read `reason`; a human decision is needed",
    "CANCELLED": "none",
    "FAILED": "read `reason`",
}


RECOVERY_AI_RESOLVABLE = "AI_RESOLVABLE"
RECOVERY_UNCERTAIN_EFFECT = "UNCERTAIN_EFFECT"
RECOVERY_ADMIN_BLOCKED = "ADMIN_BLOCKED"
_READMIT_META = "recovery_readmit:"
_ADMISSION_META = "recovery_admission:"
#: Exclusive per-task admission claim (INSERT-if-absent in direct_task_meta):
#: only its holder may ask the controller to create a recovery session.
_CLAIM_META = "recovery_claim:"
#: Execution context observed on the ORIGINAL target (cwd/agent/node).
_CONTEXT_META = "recovery_context:"
#: Internal, immutable successor key namespace (never the caller's key).
RECOVERY_KEY_PREFIX = "dt-recovery:"
#: A successor never sends until its pane shows the expected agent idle at
#: its composer; this long without that evidence -> FAILED, nothing sent.
SUCCESSOR_READY_TIMEOUT_SECONDS = 120.0


def repo_snapshot(evidence: dict[str, Any] | None) -> dict[str, Any] | None:
    """The comparable part of a node repo-evidence answer, or None if unknown.

    ``clean`` is kept with the status lines: the probe reports file status,
    not content, so only a CLEAN tree at an identical head/branch proves the
    code a recovery would run against (admission refuses anything else).
    """
    if not isinstance(evidence, dict) or evidence.get("exists") is not True:
        return None
    if evidence.get("repo_valid") is not True:
        return {"repo_valid": False}
    head, branch, clean = evidence.get("head"), evidence.get("branch"), evidence.get("clean")
    lines = evidence.get("status_lines")
    # Absent, malformed or self-contradictory evidence is UNKNOWN (None),
    # never an empty/clean status: only an explicit list counts, and a tree
    # that claims to be clean must report exactly zero status lines.
    if (not isinstance(head, str) or not head or not isinstance(clean, bool)
            or not isinstance(lines, list) or not all(isinstance(line, str) for line in lines)
            or (branch is not None and not isinstance(branch, str))
            or (clean and lines) or (not clean and not lines)
            or ("dirty" in evidence and evidence["dirty"] is not (not clean))):
        return None
    return {"repo_valid": True, "head": head, "branch": branch, "clean": clean,
            "status_lines": list(lines)}


def _nothing_sent(task: dict[str, Any]) -> bool:
    """True only when no input can have reached the agent for this task."""
    return (not task.get("dispatches") and task.get("input_sent_at") is None
            and task.get("receipt") in (None, RECEIPT_PERSISTED, RECEIPT_NOT_SENT))


#: wait_reason for a target whose absence was confirmed before any dispatch.
TARGET_GONE_BEFORE_DISPATCH = "TARGET_GONE_BEFORE_DISPATCH"


def _target_gone_before_dispatch(task: dict[str, Any]) -> bool:
    """Evidence-derived alternate-executor eligibility (rescope of #145).

    True only for a terminal FAILED task whose bound target was confirmed
    absent by repeated authoritative observations while the durable receipt
    was still PERSISTED: zero dispatches and no input/submit/acceptance
    timestamp, so no input can have reached the original target. This is a
    signal about evidence, never permission by itself: a replacement is a
    separate task (bounded recovery readmission where wired, otherwise an
    authorized operator's new task with a new idempotency key) after its
    own identity/scope/permission/toolchain/capacity checks. Dispatched or
    ambiguous receipts and CANCELLED tasks are never eligible.
    """
    return (
        task.get("state") == "FAILED"
        and task.get("completed_at") is not None
        and task.get("wait_reason") == TARGET_GONE_BEFORE_DISPATCH
        and not task.get("dispatches")
        and task.get("receipt") == RECEIPT_PERSISTED
        and task.get("input_sent_at") is None
        and task.get("submit_confirmed_at") is None
        and task.get("accepted_at") is None
        and task.get("last_error_hop") == "session"
        and (task.get("target_gone_observations") or 0) >= MAX_OBSERVE_FAILURES // 4
    )


def _admin(what: str, where: str, how: str) -> dict[str, str]:
    return {"what": _clip(what, 300) or "", "where": _clip(where, 200) or "",
            "how": _clip(how, 300) or ""}


def classify_recovery(task: dict[str, Any], readmission: str | None = None) -> dict[str, Any]:
    """Policy 1.6.0 FAILURE RECOVERY class of a task, derived only from stored fields.

    AI_RESOLVABLE: the server already recovers it (observe backoff, Enter-only
    composer recovery) or nothing was sent, so a deduped re-admission is safe.
    UNCERTAIN_EFFECT: input may have reached the agent: read back first, never
    replay. ADMIN_BLOCKED: only a demonstrated human decision, with what/where/how.
    ``readmission`` is the stored re-admission record for a FAILED task.
    """
    state, target = task.get("state"), task.get("target") or ""
    if state in ("DONE", "CANCELLED"):
        return {"class": None, "action": "NONE", "replay_allowed": False, "admin": None}
    uncertain = (state == "DISPATCH_UNCERTAIN" or task.get("receipt") == RECEIPT_UNCERTAIN
                 or (state == "FAILED" and not _nothing_sent(task)))
    if uncertain:
        return {"class": RECOVERY_UNCERTAIN_EFFECT, "action": "READ_BACK_FIRST",
                "replay_allowed": False, "admin": None,
                "detail": "input may have reached the agent: reconcile from the target's own "
                          "output; never resend or re-admit automatically"}
    if state == "BLOCKED":
        return {"class": RECOVERY_ADMIN_BLOCKED, "action": "OWNER_DECISION", "replay_allowed": False,
                "admin": _admin(task.get("reason") or "the agent reported TMCP-BLOCKED",
                                target, "read the agent's reason in the target and decide; then "
                                "supervise again with a NEW idempotency_key if approved")}
    if state == "WAITING_INPUT":
        return {"class": RECOVERY_ADMIN_BLOCKED, "action": "OWNER_DECISION", "replay_allowed": False,
                "admin": _admin("a prompt/dialog in the session needs an authorization decision",
                                target, "inspect the target pane and answer it; never auto-trust")}
    if state == "STUCK_COMPOSER":
        if (task.get("recovery_attempts") or 0) < MAX_RECOVERY_ATTEMPTS:
            return {"class": RECOVERY_AI_RESOLVABLE, "action": "ENTER_ONLY_RECOVERY",
                    "replay_allowed": False, "admin": None}
        return {"class": RECOVERY_ADMIN_BLOCKED, "action": "OWNER_DECISION", "replay_allowed": False,
                "admin": _admin("bounded Enter-only recovery exhausted; prompt still unsent",
                                target, "press Enter in the session, or supervise_cancel")}
    if state in ("RECOVERING", "WAITING_DEPENDENCY"):
        return {"class": RECOVERY_AI_RESOLVABLE, "action": "AUTONOMY_POLICY", "replay_allowed": False,
                "admin": None, "wait_reason": task.get("wait_reason")}
    if state == "FAILED":  # nothing sent (uncertain handled above)
        return {"class": RECOVERY_AI_RESOLVABLE, "action": "READMIT", "replay_allowed": True,
                "admin": None, "readmission": readmission or "NOT_ATTEMPTED"}
    if task.get("last_error_hop"):
        return {"class": RECOVERY_AI_RESOLVABLE, "action": "OBSERVE_BACKOFF", "replay_allowed": False,
                "admin": None, "next_observe_at": task.get("next_observe_at")}
    return {"class": None, "action": "NONE", "replay_allowed": False, "admin": None}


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
                 send_guarded: Callable[[str, str, str], dict] | None = None,
                 admit: Callable[[dict[str, Any]], dict] | None = None,
                 repo_probe: Callable[[str, str], dict | None] | None = None,
                 admit_first_dispatch: Callable[[str, dict], str | None] | None = None,
                 clock: Callable[[], float] = _now,
                 settle_seconds: float = DEFAULT_SETTLE_SECONDS,
                 accept_wait_seconds: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep,
                 autonomy: Any = None) -> None:
        self.store = store
        self._send = send
        self._status = status
        self._tail = tail
        self._activate = activate
        self._send_guarded = send_guarded
        #: Optional completion hook (Spec & Task Steward): called once per
        #: task when a tick settles it. Tasks finished outside a tick
        #: (complete/cancel) are picked up by the steward's own scan.
        self.on_settled: Callable[[dict[str, Any]], Any] | None = None
        self._admit = admit
        self._repo_probe = repo_probe
        self._admit_first_dispatch = admit_first_dispatch
        self.clock = clock
        self.settle_seconds = float(settle_seconds)
        self.accept_wait_seconds = float(accept_wait_seconds)
        self._sleep = sleep
        self._lock = threading.Lock()
        #: autonomy_engine.AutonomyEngine, or None (the default): no task can
        #: enroll and every task takes the pre-VNext path.
        self.autonomy = autonomy
        self._marker_checked: dict[str, float] = {}
        if autonomy is not None and getattr(autonomy, "progress_probe", None) is None:
            # Read-only: a dependency's recent output, hashed, for stall detection.
            def _probe(target: str) -> str | None:
                tail = self._tail(target, 20)
                if not isinstance(tail, dict) or "error" in tail:
                    return None
                # Transcript only: the composer, spinners and elapsed timers
                # change on their own and must not count as progress.
                rows = str(tail.get("output") or "").splitlines()
                region = _composer_region(rows) or []
                rows = rows[:len(rows) - len(region)] if region else rows
                rows = [r for r in rows if r.strip() and not _PROGRESS_NOISE.search(r)]
                return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]
            autonomy.progress_probe = _probe

    # -- public API ----------------------------------------------------------

    def start(self, target: str, *, text: str | None = None, steps: list[str] | None = None,
              max_continuations: int | None = None, continue_text: str | None = None,
              mode: str = "auto", idempotency_key: str | None = None,
              require_idle: bool = False,
              expect_agent: str | None = None,
              autonomy: bool | list[str] | None = None,
              autonomy_by: str = "caller") -> dict[str, Any]:
        if autonomy:
            if self.autonomy is None:
                return {"status": "FAILED", "error": "AUTONOMY_NOT_ENABLED",
                        "next_action": "this controller has no autonomy engine wired; start "
                                       "without autonomy, or use a controller past its rollout gate"}
            from .autonomy import RecoveryScope, ScopeError
            try:  # validate BEFORE persisting: a bad scope creates nothing
                RecoveryScope.create(None if autonomy is True else autonomy, now=self.clock(),
                                     granted_by=autonomy_by or "caller")
            except ScopeError as exc:
                return {"status": "FAILED", "error": "INVALID_AUTONOMY_SCOPE", "detail": str(exc)}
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
        if idempotency_key:
            # Idempotency first: a retried supervise (lost response, new
            # client, sidecar timeout) returns the SAME task, whatever state
            # it reached, and never sends anything again.
            existing = self.store.by_idempotency_key(idempotency_key)
            if existing is not None:
                status = "BLOCKED" if (existing["state"] == "DISPATCH_UNCERTAIN"
                                        or existing.get("receipt") == RECEIPT_UNCERTAIN) else "OK"
                return {"status": status, "deduplicated": True, "task": self._view(existing)}
        active = self.store.active(target)
        if active:
            return {"status": "FAILED", "error": "TARGET_HAS_ACTIVE_SUPERVISED_TASK",
                    "task": self._view(active[0]),
                    "next_action": "complete or cancel that task first (supervise_complete / supervise_cancel)"}
        task_id = f"dt_{uuid.uuid4().hex[:16]}"
        if autonomy:
            # Enrolled BEFORE the row exists, so no supervisor (another
            # process sharing the store) can ever observe the task unenrolled.
            # A row that is then deduplicated leaves only an unused scope.
            self.autonomy.enroll(task_id, None if autonomy is True else list(autonomy),
                                 granted_by=autonomy_by or "caller", meta_claim=self.store.claim_meta)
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
            "require_idle": 1 if require_idle else 0,
            "created_at": now, "updated_at": now,
            **({"agent": expect_agent} if expect_agent else {}),
        }, exclusive_target=True)
        if task.get("conflict"):
            return {"status": "FAILED", "error": "TARGET_HAS_ACTIVE_SUPERVISED_TASK",
                    "task": self._view(task),
                    "next_action": "complete or cancel that task first (supervise_complete / supervise_cancel)"}
        if task.get("deduplicated"):
            status = "BLOCKED" if (task["state"] == "DISPATCH_UNCERTAIN"
                                    or task.get("receipt") == RECEIPT_UNCERTAIN) else "OK"
            return {"status": status, "deduplicated": True, "task": self._view(task)}
        with self._lock:
            task = self._tick_task(task)
        task = self._await_acceptance(task)
        status = "BLOCKED" if (task["state"] == "DISPATCH_UNCERTAIN"
                                or task.get("receipt") == RECEIPT_UNCERTAIN) else (
            "OK" if task["state"] in ACTIVE_STATES or task["state"] == "DONE" else "FAILED")
        return {"status": status,
                "task": self._view(task)}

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

    def annotation(self, target: str) -> dict[str, Any] | None:
        """What a caller must know when a pane reads IDLE: the task is not over."""
        active = self.store.active(target)
        if not active:
            return None
        task = active[0]
        return {
            "task_id": task["task_id"], "task_state": task["state"],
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
            if task.get("completed_at") is not None and self.on_settled is not None:
                try:
                    self.on_settled(task)
                except Exception:  # noqa: BLE001 -- traceability never stalls supervision
                    _log.exception("on_settled hook failed for %s", task.get("task_id"))
            try:  # event-driven: a finished task wakes its dependents now
                self._wake_dependents(task)
            except Exception:  # noqa: BLE001
                _log.exception("dependency wake failed for %s", task.get("task_id"))
            if task["state"] == "FAILED":
                try:  # outside the lock: re-admission persists through start()
                    self.readmit(task)
                except Exception:  # noqa: BLE001
                    _log.exception("direct task re-admission failed for %s", task.get("task_id"))
        return counts

    def _autonomy_on(self, task: dict[str, Any]) -> bool:
        return self.autonomy is not None and self.autonomy.enrolled(task, self.store.get_meta)

    def notify_event(self, event_id: str, ref: str) -> list[str]:
        """External event (CI finished, Muse job done): wake tasks waiting on
        ``ref`` now instead of at their next poll. Duplicate ids are no-ops."""
        if self.autonomy is None or not self.autonomy.store.accept_event(event_id, "external", ref):
            return []
        woken = []
        for task in self.store.active():
            if task["state"] == "WAITING_DEPENDENCY" and ref and ref in str(task.get("wait_reason") or ""):
                self.store.update(task["task_id"], next_observe_at=None)
                with self._lock:
                    self._tick_task(task)
                woken.append(task["task_id"])
        return woken

    def _wake_dependents(self, task: dict[str, Any]) -> None:
        """Read-only for the finished task: it may be unenrolled (any task can
        be depended on), but only ENROLLED tasks already waiting on it are
        touched; its own row and outcome are never changed here."""
        if self.autonomy is None or task.get("completed_at") is None:
            return
        waiting = [t for t in self.store.active() if t["state"] == "WAITING_DEPENDENCY"]
        if not waiting:
            return
        for task_id in self.autonomy.dependents(task["task_id"], waiting):
            self.store.update(task_id, next_observe_at=None)
            dependent = self.store.get(task_id)
            if dependent is not None:
                with self._lock:
                    self._tick_task(dependent)

    def _record_context(self, task: dict[str, Any], observed: dict[str, Any]) -> None:
        """Pin the original target's execution context at first observation.

        Never for a successor (its context is inherited, not re-learned). A
        later, different cwd marks the context AMBIGUOUS, so recovery fails
        closed instead of guessing which directory the task meant.
        """
        if (task.get("idempotency_key") or "").startswith(RECOVERY_KEY_PREFIX):
            return
        cwd = observed.get("cwd")
        agent = agent_of(observed)
        if not cwd and not agent:
            return
        key = _CONTEXT_META + task["task_id"]
        node = task["target"].rpartition("/")[0] or None
        value = {"cwd": cwd, "agent": agent, "node": node}
        if self.store.get_meta(key) is None and cwd and node:
            # Pin the repository state the task was bound to (read-only node
            # probe, once). Recovery later requires the SAME head/branch.
            value["repo"] = repo_snapshot(self._repo_probe(node, cwd) if self._repo_probe else None)
        if self.store.claim_meta(key, json.dumps(value, sort_keys=True)):
            return
        try:
            stored = json.loads(self.store.get_meta(key) or "{}")
        except ValueError:
            stored = {}
        if stored.get("ambiguous"):
            return
        changed = {k: v for k, v in value.items()
                   if v and stored.get(k) and stored[k] != v}
        if changed or (cwd and not stored.get("cwd")) or (agent and not stored.get("agent")):
            merged = {**stored, **{k: v for k, v in value.items() if v and not stored.get(k)}}
            if changed:
                merged["ambiguous"] = sorted(changed)
            self.store.set_meta(key, json.dumps(merged, sort_keys=True))

    def readmit(self, task: dict[str, Any]) -> dict[str, Any]:
        """Bounded, fenced, payload-bound re-admission of a FAILED never-sent task.

        * one exclusive claim per task (INSERT-if-absent); only the holder
          asks the controller to create a session, so concurrent callers can
          never create twice;
        * the admitter must return a controller-recorded session identity
          (instance + generation); a crash after create is resumed only by
          re-verifying that exact identity, never by name;
        * the successor uses an internal key derived from the immutable
          task id and must match the full expected binding (target, steps,
          mode, agent) before ADMITTED is recorded;
        * the successor itself waits for verified agent readiness.
        """
        task = self.store.get(task["task_id"]) or task
        tid = task["task_id"]
        meta_key = _READMIT_META + tid
        prior = self.store.get_meta(meta_key)
        if prior and prior.startswith("ADMITTED:"):
            return {"status": "ADMITTED", "deduplicated": True, "successor": prior.split(":", 2)[1]}
        cls = classify_recovery(task, prior)
        if cls["action"] != "READMIT":
            return {"status": "NOT_ELIGIBLE", "recovery": cls}
        if (task.get("idempotency_key") or "").startswith(RECOVERY_KEY_PREFIX):
            return {"status": "NOT_ELIGIBLE", "reason": "SUCCESSOR_NOT_READMITTED", "recovery": cls}
        successor_key = RECOVERY_KEY_PREFIX + tid
        expected_steps = [step.replace(tid, TASK_ID_PLACEHOLDER) for step in task["steps"]]

        def record_pending(reason: str) -> dict[str, Any]:
            current = self.store.get_meta(meta_key) or ""
            if current.startswith("ADMITTED:"):
                return {"status": "ADMITTED", "deduplicated": True,
                        "successor": current.split(":", 2)[1]}
            if current.startswith("PENDING:") and current.split(":", 2)[2] == _clip(reason, 300):
                return {"status": "PENDING", "reason": reason}  # unchanged: nothing re-recorded
            count = int(current.split(":", 2)[1]) + 1 if current.startswith("PENDING:") else 1
            self.store.set_meta(meta_key, f"PENDING:{count}:{_clip(reason, 300)}")
            return {"status": "PENDING", "reason": reason}

        try:
            context = json.loads(self.store.get_meta(_CONTEXT_META + tid) or "null")
        except ValueError:
            context = None
        evidence_raw = self.store.get_meta(_ADMISSION_META + tid)
        evidence = json.loads(evidence_raw) if evidence_raw else None
        if evidence is None and self._admit is None:
            return record_pending("NO_ADMISSION_ADAPTER: no official session admission is wired here")
        claimed = self.store.claim_meta(_CLAIM_META + tid, json.dumps({"claimed_at": self.clock()}))
        if not claimed:
            # Another caller holds (or held) the claim. Continue ONLY from a
            # durably recorded, re-verified identity; otherwise UNKNOWN.
            if not evidence:
                try:
                    outcome = json.loads(self.store.get_meta(_CLAIM_META + tid) or "{}").get("outcome")
                except ValueError:
                    outcome = None
                current = self.store.get_meta(meta_key) or ""
                if outcome == "PENDING" and current.startswith("PENDING:"):
                    # The single admission attempt already ended without a
                    # session; keep its exact reason (bounded: no retry).
                    return {"status": "PENDING", "reason": current.split(":", 2)[2]}
                return record_pending("CLAIM_UNRESOLVED: another admission holds the claim and "
                                      "no verified session identity is recorded")
        if evidence is None:
            decision = self._admit({**task, "recovery_context": context}) or {}
            if decision.get("status") != "ADMITTED" or not decision.get("target") \
                    or not (decision.get("evidence") or {}).get("instance_id"):
                out = record_pending(str(decision.get("reason") or decision.get("error")
                                         or "NOT_ADMITTED"))
                self.store.set_meta(_CLAIM_META + tid, json.dumps(
                    {"claimed_at": self.clock(), "outcome": "PENDING"}))
                return out
            evidence = {**decision["evidence"], "target": decision["target"],
                        "agent": decision.get("agent")}
            self.store.set_meta(_ADMISSION_META + tid, json.dumps(evidence, sort_keys=True))
        verify = getattr(self._admit, "verify", None)
        if verify is None or not verify(evidence):
            return record_pending("IDENTITY_UNVERIFIED: recorded recovery session instance/"
                                  "generation is not the controller's current one")
        target = evidence["target"]
        result = self.start(target, steps=expected_steps, max_continuations=task["max_continuations"],
                            continue_text=task.get("continue_text"), mode="agent",
                            idempotency_key=successor_key, expect_agent=evidence.get("agent"))
        successor = self.store.by_idempotency_key(successor_key)
        if successor is None:
            return record_pending(f"ADMISSION_REFUSED: {result.get('error') or result.get('status')}")
        bound = (successor["target"] == target and successor["steps"] == [
                     step.replace(TASK_ID_PLACEHOLDER, successor["task_id"]) for step in expected_steps]
                 and successor["max_continuations"] == task["max_continuations"]
                 and successor.get("continue_text") == task.get("continue_text")
                 and successor.get("agent") == evidence.get("agent"))
        if not bound:
            return record_pending("SUCCESSOR_BINDING_MISMATCH: the successor key names a task "
                                  "with a different payload/target")
        self.store.set_meta(meta_key, f"ADMITTED:{successor['task_id']}:{target}")
        return {"status": "ADMITTED", "successor": successor["task_id"], "target": target,
                "successor_state": successor["state"]}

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
        view = self._view_base(task)
        if self._autonomy_on(task):
            try:
                view["autonomy"] = self.autonomy.view(task)
            except Exception:  # noqa: BLE001 -- a view must never fail the status read
                view["autonomy"] = {"error": "AUTONOMY_VIEW_UNAVAILABLE"}
        return view

    def _view_base(self, task: dict[str, Any]) -> dict[str, Any]:
        state = task["state"]
        next_action = _NEXT_ACTIONS.get(state, "inspect")
        recovery = self._recovery_view(task)
        alternate_executor_eligible = _target_gone_before_dispatch(task)
        readmitted = str(recovery.get("readmission") or "").startswith("ADMITTED:")
        if alternate_executor_eligible and readmitted:
            next_action = (
                "Target absence was confirmed before any dispatch; this task was not "
                "revived or replayed. A separate verified successor was admitted (see "
                "recovery); follow that task and do not resend this one.")
        elif alternate_executor_eligible:
            next_action = (
                "Target absence was confirmed before any dispatch; do not revive or replay "
                "this task. Bounded recovery readmission, where wired, may admit a separate "
                "verified successor; otherwise an authorized operator may verify a separate "
                "executor's identity, scope, permissions, toolchain and capacity, then "
                "create a separate task with a new idempotency key if approved.")
        elif (state == "FAILED"
              and task.get("last_error_hop") == "session"
              and (task.get("target_gone_observations") or 0) >= MAX_OBSERVE_FAILURES // 4
              and ((task.get("dispatches") or 0) > 0
                   or task.get("receipt") in {
                       RECEIPT_INPUT_SENT, RECEIPT_SUBMIT_CONFIRMED,
                       RECEIPT_EXECUTION_ACCEPTED, RECEIPT_UNCERTAIN})):
            next_action = (
                "The target disappeared after dispatch; reconcile the durable receipt and "
                "execution evidence with an operator. Do not replay or start a replacement "
                "task.")
        if state == "DONE" and task.get("wait_reason") == "POST_COMPLETION_ADVISORY":
            next_action = ("task is complete; the Codex rate-limit model-switch menu still needs "
                           "owner attention. No model was selected automatically.")
        if state == "STUCK_COMPOSER" and (task.get("recovery_attempts") or 0) >= MAX_RECOVERY_ATTEMPTS:
            next_action = ("bounded Enter-only recovery is exhausted: press Enter in the session "
                           "or supervise_cancel. Never resend the text.")
        return {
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
            "observe_failures": task.get("observe_failures") or 0,
            "target_gone_observations": task.get("target_gone_observations") or 0,
            "recovery_attempts": task.get("recovery_attempts") or 0,
            "reason": task.get("reason"),
            "last_error": task.get("last_error"), "last_error_hop": task.get("last_error_hop"),
            "alternate_executor_eligible": alternate_executor_eligible,
            # Only an eligible task with no admitted successor still needs an
            # operator decision; other states must not claim one is required.
            "requires_operator_authorization": bool(
                alternate_executor_eligible and not readmitted),
            "late_completion": bool(task.get("late_completion")),
            "created_at": task["created_at"], "updated_at": task["updated_at"],
            "completed_at": task["completed_at"],
            "next_action": next_action,
            "recovery": recovery,
            "watcher": self.watcher_health(),
            "marker_format": "TMCP-DONE:<task_id> | TMCP-BLOCKED:<task_id> <reason>",
        }

    def _recovery_view(self, task: dict[str, Any]) -> dict[str, Any]:
        """Recovery class plus, once re-admitted, the successor's own receipts:
        admitted, input sent and execution-confirmed are reported separately."""
        readmission = (self.store.get_meta(_READMIT_META + task["task_id"])
                       if task["state"] == "FAILED" else None)
        view = classify_recovery(task, readmission)
        if readmission and readmission.startswith("ADMITTED:"):
            successor = self.store.get(readmission.split(":", 2)[1])
            evidence = self.store.get_meta(_ADMISSION_META + task["task_id"])
            view["admission"] = json.loads(evidence) if evidence else None
            view["successor"] = None if successor is None else {
                "task_id": successor["task_id"], "target": successor["target"],
                "state": successor["state"], "receipt": successor.get("receipt"),
                "input_sent": successor.get("input_sent_at") is not None,
                "execution_confirmed": successor.get("accepted_at") is not None}
        return view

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
        try:  # outside the lock: a dependent's tick takes it itself
            self._wake_dependents(task)
        except Exception:  # noqa: BLE001
            _log.exception("dependency wake failed for %s", task_id)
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
        tail = self._tail(task["target"], MARKER_TAIL_LINES)
        marker = find_marker(str(tail.get("output") or ""), task["task_id"]) if "error" not in tail else None
        if marker is None or not task.get("accepted_at"):
            return task
        observed = self._status(task["target"])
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

    def _dispatch(self, task: dict[str, Any], now: float,
                  override: tuple[str, str] | None = None,
                  expected_state: str | None = None) -> dict[str, Any]:
        """Send the next step or continuation; stop at an explicit limit.

        ``override`` is an autonomy resume (text, needle): one bounded send
        that does not spend the continuation budget (its own episode budget
        bounds it), through the same CAS claim and guarded sender.
        """
        task_id = task["task_id"]
        if override is not None:
            text, advance, terminal = override[0], {}, None
        else:
            text, advance, terminal = self._next_text(task, now)
        if terminal is not None:
            return self.store.update(task["task_id"], **terminal)
        key = f"direct-task:{task['task_id']}:{task['dispatches'] + 1}:{task['send_failures']}"
        refusals = int(self._refusals(task_id).get("n") or 0)
        if refusals:
            # A refused send typed nothing; a fresh key makes the node guard
            # re-check instead of replaying its stored refusal.
            key += f":g{refusals}"
        guarded = bool(task.get("require_idle"))
        prior = {name: task.get(name) for name in _CLAIM_FIELDS}
        if guarded and self._send_guarded is None:
            # Fail closed: an idle-guarded task is never typed through the
            # unguarded send. Nothing was sent.
            return self.store.update(
                task["task_id"], state="BLOCKED", completed_at=now, receipt=RECEIPT_NOT_SENT,
                reason="IDLE_GUARD_UNAVAILABLE: no idle-guarded sender is wired; nothing was sent")
        needle = override[1] if override is not None else self._needle(task, text, advance)
        # Persist the intent BEFORE the send: after a crash between here and
        # the result, the task is verified by observation, never re-typed.
        task = self.store.claim_dispatch(
            task["task_id"], task["dispatches"], task.get("receipt"), expected_state,
            refusal_gate=(_REFUSALS_META + task_id, refusals, now),
            receipt=RECEIPT_INPUT_SENT, dispatch_key=key, dispatch_needle=needle,
            pending_advance=json.dumps(advance), input_sent_at=now, submit_confirmed_at=None,
            accepted_at=None,
            recovery_attempts=0, last_recovery_at=None, state="DISPATCHING", wait_reason=None,
            idle_since=None)
        if task is None:
            # Another process claimed this dispatch first: never send twice.
            return self.store.get(task_id)
        try:
            sent = (self._send_guarded if guarded else self._send)(task["target"], text, key)
        except Exception as exc:  # noqa: BLE001 -- outcome unknown, verified below
            sent = {"status": "FAILED", "reason": type(exc).__name__, "evidence": {"delivery_state": "UNKNOWN"}}
        return self._record_send(task, sent, now, prior=prior)

    def _record_send(self, task: dict[str, Any], sent: dict[str, Any], now: float,
                     prior: dict[str, Any] | None = None) -> dict[str, Any]:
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
            if self.store.get_meta(_REFUSALS_META + task["task_id"]):
                self.store.set_meta(_REFUSALS_META + task["task_id"], "")
            return self.store.update(
                task["task_id"], **common, dispatches=task["dispatches"] + 1, send_failures=0,
                last_dispatch_at=now, receipt=RECEIPT_SUBMIT_CONFIRMED, submit_confirmed_at=now,
                state="EXECUTION_ACCEPTED", last_turn_state="DISPATCHED", reason=None)
        if task.get("require_idle") and (
                status == "BLOCKED" or delivery == "BLOCKED"
                or "IDLE_GUARD_UNSUPPORTED" in str(sent.get("reason") or sent.get("error") or "")):
            # The node's atomic idle guard refused before typing anything.
            if task["dispatches"] > 0:
                # A CONTINUATION the supervisor chose to send (live pilot
                # 2026-12-22: Claude waiting for background agents read IDLE
                # to one probe, busy to the guard). "Not now", not "never":
                # nothing was typed, the step is not consumed, the previous
                # dispatch needle is restored, and only a fresh settled IDLE
                # (no live background workers) may send again -- through the
                # same CAS claim and the same atomic guard. Bounded.
                refusals = int(self._refusals(task["task_id"]).get("n") or 0) + 1
                backoff = min(GUARD_BACKOFF_SECONDS * 2 ** (refusals - 1), GUARD_BACKOFF_MAX_SECONDS)
                gate = json.dumps({"n": refusals, "next_at": now + backoff})
                # Nothing was typed: put back EVERYTHING the claim overwrote
                # (acceptance, receipt, needle, state), so a marker from the
                # previous turn is still honoured and a waiting episode stays
                # open with its pending resume -- in ONE transaction with the
                # refusal record.
                restore = {k: v for k, v in (prior or {}).items() if k != "state"}
                prior_state = (prior or {}).get("state") or "RUNNING"
                if prior_state == "DISPATCHING":
                    prior_state = "RUNNING"
                if refusals >= MAX_GUARD_REFUSALS:
                    fields = {**restore, "state": "BLOCKED", "completed_at": now,
                              "reason": _clip(f"IDLE_GUARD_REFUSED {refusals}x on continuations: the "
                                              f"target never became truly idle; nothing was typed: {reason}")}
                else:
                    if prior_state not in ("WAITING_DEPENDENCY", "RECOVERING"):
                        restore["wait_reason"] = "TARGET_NOT_IDLE"
                    fields = {**restore, "state": prior_state,
                              "reason": _clip(f"send held: node guard says not idle ({refusals}/"
                                              f"{MAX_GUARD_REFUSALS}); nothing was typed")}
                restored = self.store.restore_refused_claim(
                    task["task_id"], task.get("dispatch_key") or "", _REFUSALS_META + task["task_id"],
                    gate, **fields, pending_advance=None, idle_since=None)
                return restored if restored is not None else self.store.get(task["task_id"])
            # First dispatch: terminal -- a later automatic send would bypass
            # the caller's "only if idle now" intent (issue #118). Never resent.
            return self.store.update(
                task["task_id"], state="BLOCKED", completed_at=now, receipt=RECEIPT_NOT_SENT,
                pending_advance=None, idle_since=None,
                reason=_clip(f"IDLE_GUARD_REFUSED: nothing was typed: {reason}"))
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
        # The status probe can take seconds; re-read so a dispatch claimed by
        # another process sharing the store (receipt PERSISTED -> INPUT_SENT)
        # or a terminal write in the meantime is never overwritten by a
        # stale-snapshot failure, and eligibility is judged on fresh fields.
        fresh = self.store.get(task["task_id"])
        if fresh is not None:
            if fresh["completed_at"] is not None:
                return fresh
            task = fresh
        hop = _error_hop(observed)
        failures = task["observe_failures"] + 1
        # Confirmation requires consecutive authoritative absence: transport
        # or authority failures reset this count (but still advance
        # observe_failures toward their own bounded terminal), so one
        # SESSION_NOT_FOUND after an outage cannot confirm target loss.
        gone = (task.get("target_gone_observations") or 0) + 1 if hop == "session" else 0
        detail = observed.get("detail") or observed.get("reason") or ""
        error = _clip(f"{observed.get('error') or 'not observable'}: {detail}")
        backoff = min(MAX_OBSERVE_BACKOFF_SECONDS, LOOP_INTERVAL_SECONDS * (2 ** min(failures, 5)))
        fields = {"observe_failures": failures, "target_gone_observations": gone,
                  "last_error": error, "last_error_hop": hop,
                  "reason": _clip(f"target not observable ({hop}): {error}"),
                  "next_observe_at": now + backoff}
        if hop == "session":
            if gone >= MAX_OBSERVE_FAILURES // 4:
                if (not task["dispatches"]
                        and task.get("receipt") == RECEIPT_PERSISTED
                        and task.get("input_sent_at") is None
                        and task.get("submit_confirmed_at") is None
                        and task.get("accepted_at") is None
                        and task["state"] not in {"CANCELLED", "DONE"}):
                    fields.update(
                        wait_reason=TARGET_GONE_BEFORE_DISPATCH,
                        reason=_clip(
                            "TARGET_GONE_BEFORE_DISPATCH: authoritative bounded status "
                            f"observations ({gone}) confirmed the bound target absent; "
                            "no dispatch occurred and no replacement was started by this task"),
                    )
                return self.store.update(task["task_id"], **fields, state="FAILED", completed_at=now)
            return self.store.update(task["task_id"], **fields)
        since = task.get("unreachable_since") or now
        fields["unreachable_since"] = since
        if self._autonomy_on(task):
            # Bounded by the episode budget (time, attempts, no-progress) and
            # the per-node circuit breaker instead of the fixed 30-minute FAIL.
            decision = self.autonomy.on_unreachable(task, observed, hop, fields)
            if decision is not None:
                return self.store.update(task["task_id"], **decision)
        if now - since >= NODE_UNREACHABLE_FAIL_SECONDS and failures >= MAX_OBSERVE_FAILURES:
            return self.store.update(task["task_id"], **fields, state="FAILED", completed_at=now)
        return self.store.update(task["task_id"], **fields)

    def _tick_task(self, task: dict[str, Any]) -> dict[str, Any]:
        task = self.store.get(task["task_id"]) or task
        if task["completed_at"] is not None:
            return task
        now = self.clock()
        if task.get("next_observe_at") and now < task["next_observe_at"]:
            return task
        observed = self._status(task["target"])
        if "error" in observed or observed.get("exists") is False:
            return self._observe_failed(task, observed, now)
        turn_state = str(observed.get("state") or "UNKNOWN").upper()
        self._record_context(task, observed)
        base = {"observe_failures": 0, "target_gone_observations": 0,
                "last_turn_state": turn_state, "unreachable_since": None,
                "next_observe_at": None}
        if task.get("last_error_hop"):
            base.update(last_error=None, last_error_hop=None)
        if task["state"] in ("RECOVERING", "WAITING_DEPENDENCY") and self._autonomy_on(task):
            if (task["state"] == "RECOVERING"
                    and not str(task.get("wait_reason") or "").endswith(":DISK_LOW")):
                prior = self.autonomy.on_observable(task, observed)
                if prior is None:
                    return self.store.update(task["task_id"], **base)
                task = self.store.update(task["task_id"], **base, state=prior, wait_reason=None,
                                         reason=None)
            else:
                return self._tick_waiting(task, base, turn_state, observed, now)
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

        if (turn_state == "RUNNING" and task.get("receipt") == RECEIPT_EXECUTION_ACCEPTED
                and task.get("accepted_at") and self._autonomy_on(task)):
            # Throttled: a 400-row tail is a node read; one per
            # MARKER_CHECK_INTERVAL_SECONDS per task is enough for 3
            # observations inside the 60 s window.
            last = self._marker_checked.get(task["task_id"], float("-inf"))
            reconciled = None
            if now - last >= MARKER_CHECK_INTERVAL_SECONDS:
                # Sampling residual (review 10): a change that appears and
                # disappears entirely between two samples is not seen; the
                # same is true of the 3 s tick itself. Bounded: >= 3 identical
                # samples over >= 60 s (300 s on the CLI's busy signal).
                if len(self._marker_checked) > 512:
                    cutoff = now - 3_600.0
                    self._marker_checked = {k: v for k, v in self._marker_checked.items()
                                            if v >= cutoff}
                self._marker_checked[task["task_id"]] = now
                reconciled = self._reconcile_marker(task, base, observed, now)
            if reconciled is not None:
                return reconciled
        output = None
        if turn_state != "RUNNING" or task.get("receipt") != RECEIPT_EXECUTION_ACCEPTED:
            tail = self._tail(task["target"], MARKER_TAIL_LINES)
            output = str(tail.get("output") or "") if "error" not in tail else None
            marker = find_marker(output or "", task["task_id"])
            # A confirmed shell step can finish between observations. Only
            # accept a fresh standalone task-bound marker that was not literal
            # in the submitted command, never a merely echoed command.
            fast_shell = False
            if (marker is not None and task["mode"] == "shell"
                    and task.get("receipt") == RECEIPT_SUBMIT_CONFIRMED
                    and task.get("dispatches", 0) > 0 and turn_state == "IDLE"
                    and not observed.get("input_required")):
                prefix = "TMCP-" + marker[0] + ":" + task["task_id"]
                texts = list(task.get("steps") or []) + [task.get("continue_text") or ""]
                standalone = re.compile(r"^[ \t]*" + re.escape(prefix) + (r"[ \t]*$" if marker[0] == "DONE" else r"(?:[ \t]+[^\r\n]+)?[ \t]*$"), re.MULTILINE)
                fast_shell = bool(standalone.search(output or "")) and not any(prefix in x for x in texts)
            if (marker is not None and (task.get("accepted_at") or fast_shell)
                    and turn_state == "IDLE"):
                outcome, detail = marker
                proof = {"receipt": RECEIPT_EXECUTION_ACCEPTED, "accepted_at": now} if fast_shell and not task.get("accepted_at") else {}
                return self.store.update(
                    task["task_id"], **base, **proof, state=outcome, completed_at=now, wait_reason=None,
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

        if task["mode"] == "agent" and turn_state == "IDLE" and pane_is_plain_shell(observed):
            # Safe lifecycle: the agent CLI is gone and a shell owns the pane.
            # Any step or continuation sent now would be executed by the shell
            # (caller-supplied text, backticks and $() included), so the task
            # stops here; nothing is sent.
            return self.store.update(
                task["task_id"], **base, state="BLOCKED", completed_at=now, wait_reason=None,
                reason=("AGENT_EXITED: the agent CLI is no longer running in this pane (a shell "
                        "prompt is back); nothing was sent. Restart the agent and start a new "
                        "supervised task."))
        receipt = task.get("receipt")
        if task["dispatches"] == 0 and receipt in (None, RECEIPT_PERSISTED, RECEIPT_NOT_SENT):
            return self._first_dispatch(task, base, turn_state, observed, output, now)
        if receipt in (RECEIPT_INPUT_SENT, RECEIPT_SUBMIT_CONFIRMED, RECEIPT_UNCERTAIN):
            return self._verify_acceptance(task, base, turn_state, observed, output, now)
        return self._supervise_running(task, base, turn_state, observed, now)

    def _refusals(self, task_id: str) -> dict:
        try:
            value = json.loads(self.store.get_meta(_REFUSALS_META + task_id) or "{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _live_workers(self, task_id: str, output: str, now: float):
        """(rows, first_seen) while background-agent rows are live, else None.

        Live means the rows changed within WORKERS_FROZEN_SECONDS (their
        timers and token counters move); a frozen list is stale display."""
        key = _WORKERS_META + task_id
        rows = [row.strip() for row in output.splitlines()[-40:] if _WORKER_ROW.match(row)]
        if not rows:
            if self.store.get_meta(key):
                self.store.set_meta(key, "")
            return None
        fp = hashlib.sha256("\n".join(rows).encode()).hexdigest()[:16]
        try:
            seen = json.loads(self.store.get_meta(key) or "{}")
        except ValueError:
            seen = {}
        since = float(seen.get("since") or now)
        if seen.get("fp") != fp:
            self.store.set_meta(key, json.dumps({"fp": fp, "changed_at": now, "since": since}))
        elif now - float(seen.get("changed_at") or now) >= WORKERS_FROZEN_SECONDS:
            return None
        return rows, since

    def _hold_for_background_workers(self, task, output, base, now):
        """Live background agents => not idle: hold, send nothing.

        Live means the worker rows changed (their timers/token counters move)
        within WORKERS_FROZEN_SECONDS; a frozen list is stale display and
        does not hold the task. Workers alive past WORKERS_ATTENTION_SECONDS
        are surfaced as BACKGROUND_WORKERS_STALLED -- still nothing is sent,
        never a blind Enter."""
        live = self._live_workers(task["task_id"], output, now)
        if not live:
            return None
        rows, since = live
        stalled = now - since >= WORKERS_ATTENTION_SECONDS
        return self.store.update(
            task["task_id"], **base, idle_since=None,
            wait_reason="BACKGROUND_WORKERS_STALLED" if stalled else "BACKGROUND_WORKERS",
            reason=_clip(f"{len(rows)} background agent(s) still running"
                         + (f" for {int((now - since) // 60)} min; inspect the target" if stalled else "")
                         + "; nothing sent"))

    def _reconcile_marker(self, task, base, observed, now):
        """A TMCP-DONE/BLOCKED the agent printed while the pane still reads
        RUNNING (a redraw, a hung spinner) would otherwise leave the registry
        RUNNING forever: the normal path honours markers only at IDLE.

        Enrolled tasks only, and only on strict evidence (owner acceptance
        case 3; tightened after independent review 5):
        * the SAME line-anchored match find_marker uses (never a substring in
          prose or a quoted example), located AFTER the current dispatch's
          echo -- an older marker is stale and rejected with a receipt;
        * it is the LAST transcript row: below it only blank rows, box
          borders and the live composer (no tool output, no FAILED line, no
          prose, no spinner);
        * observed identically MARKER_STABLE_OBSERVATIONS times over
          MARKER_STABLE_SECONDS (300 s when the CLI's own busy signal says
          RUNNING); ANY invalid observation resets the evidence.
        The write is a CAS on completed_at IS NULL: exactly one supervisor
        wins and writes the receipt. A marker that cannot be confirmed for
        MARKER_ATTENTION_SECONDS is surfaced (wait_reason MARKER_UNCONFIRMED)
        instead of staying silent; nothing is ever typed.
        """
        key = _MARKER_META + task["task_id"]
        verdict, evidence = self._marker_evidence(task)
        seen = json.loads(self.store.get_meta(key) or "{}")
        # Persistent across observations: the attention clock (any marker on
        # screen that is not yet reconciled) and the per-dispatch stale
        # receipt. Only the stability evidence (fp/first/count) resets.
        if verdict == "NONE":
            seen.pop("attention_since", None)
        elif verdict in ("OK", "UNCONFIRMED"):
            seen.setdefault("attention_since", now)
        if verdict != "OK":
            seen.pop("fp", None); seen.pop("first", None); seen.pop("count", None)
            if verdict == "STALE":
                event = f"stale:{task['dispatches']}"
                if seen.get("stale_receipt") != event:
                    self._autonomy_receipt(task, "marker_rejected", "STALE",
                                           {"why": "marker precedes the current dispatch echo"})
                    seen["stale_receipt"] = event
            self.store.set_meta(key, json.dumps(seen))
            if (verdict == "UNCONFIRMED"
                    and now - float(seen["attention_since"]) >= MARKER_ATTENTION_SECONDS
                    and task.get("wait_reason") != "MARKER_UNCONFIRMED"):
                return self.store.update(
                    task["task_id"], **base, wait_reason="MARKER_UNCONFIRMED",
                    reason=_clip("a completion marker is on screen but cannot be confirmed "
                                 "(output or a busy signal follows it); inspect the target"))
            return None
        outcome, detail, fp = evidence
        if seen.get("fp") != fp:
            seen.update(fp=fp, first=now, count=1)
            self.store.set_meta(key, json.dumps(seen))
            return None
        seen["count"] = int(seen.get("count") or 0) + 1
        self.store.set_meta(key, json.dumps(seen))
        weak = bool(_WEAK_RUNNING.search(str(observed.get("reason") or "")))
        window = MARKER_STABLE_SECONDS if weak else MARKER_STABLE_SECONDS_STRONG
        if seen["count"] < MARKER_STABLE_OBSERVATIONS or now - float(seen["first"]) < window:
            return None
        won = self.store.finish_if_active(
            task["task_id"], **{**base, "state": outcome, "completed_at": now,
                                "wait_reason": "MARKER_RECONCILED",
                                "reason": _clip(f"{detail or 'target printed TMCP-' + outcome} "
                                                f"(reconciled: marker stable "
                                                f"{int(now - float(seen['first']))}s while the "
                                                "pane read RUNNING)")})
        if won:
            self._autonomy_receipt(task, "marker_reconciled", outcome,
                                   {"stable_seconds": int(now - float(seen["first"])),
                                    "observations": seen["count"], "weak_running": weak})
        return self.store.get(task["task_id"])

    def _marker_evidence(self, task):
        """("OK", (outcome, detail, fingerprint)) | ("STALE"|"UNCONFIRMED"|"NONE", None)."""
        tail = self._tail(task["target"], MARKER_RECONCILE_TAIL_LINES)
        if not isinstance(tail, dict) or "error" in tail:
            return "NONE", None
        lines = str(tail.get("output") or "").splitlines()
        anchored = re.compile(_MARKER_PREFIX + r"TMCP-(DONE|BLOCKED):[ \t]*"
                              + re.escape(task["task_id"]) + r"(?![0-9A-Za-z_])")
        hits = [i for i, row in enumerate(lines) if anchored.match(row)]
        if not hits:
            return "NONE", None
        at = hits[-1]
        needle = _collapse(task.get("dispatch_needle") or "")
        echo = max((i for i, row in enumerate(lines) if needle and needle in _collapse(row)),
                   default=None)
        if echo is not None and at < echo:
            return "STALE", None
        if echo is None:
            return "UNCONFIRMED", None   # cannot prove it belongs to this dispatch
        marker = find_marker("\n".join(lines[at:]), task["task_id"])
        if marker is None:
            return "NONE", None
        sent_texts = list(task.get("steps") or []) + [task.get("continue_text") or ""]
        in_prompt = re.compile(r"TMCP-(?:DONE|BLOCKED)\s*:\s*" + re.escape(task["task_id"]))
        if any(in_prompt.search(_collapse(x)) for x in sent_texts):
            # The dispatched text itself contains this marker: a wrapped echo
            # row could look like one. Only the IDLE path may decide then.
            return "UNCONFIRMED", None
        # No folded rows here: a row under the marker could be a wrapped
        # reason OR tool output/prose, and only the IDLE path may assume the
        # former. A long wrapped reason is surfaced as UNCONFIRMED instead.
        below = lines[at + 1:]
        detail = _collapse(lines[at][anchored.match(lines[at]).end():]).strip("*`:-–— ")
        marker = (marker[0], detail)
        # Below the marker: blank rows, box borders, at most ONE composer row
        # that is EMPTY (a "> npm test" row is tool output or a draft, not a
        # composer), and the CLI's own footer hints. Anything else -> not final.
        composers = 0
        for row in below:
            if not row.strip() or _BOX_ROW.match(row):
                continue
            if composers and _FOOTER_ROW.match(row):
                continue
            m = _COMPOSER_MARKER.match(row)
            if m and not row[m.end():].strip(" │┃║") and composers == 0:
                composers += 1
                continue
            return "UNCONFIRMED", None   # tool output, prose, a draft or a spinner follows it
        fp = hashlib.sha256("\n".join([marker[0], marker[1], str(at - echo)]).encode()).hexdigest()[:16]
        return "OK", (marker[0], marker[1], fp)

    def _autonomy_receipt(self, task, action, decision, detail):
        with contextlib.suppress(Exception):
            self.autonomy.store.receipt(task["task_id"], None, action, decision, detail)

    def _tick_waiting(self, task, base, turn_state, observed, now):
        """A RECOVERING(disk) or WAITING_DEPENDENCY task: the engine decides."""
        if observed.get("input_required"):
            turn_state = "WAITING_INPUT"

        def disk_reason():
            if self._admit_first_dispatch is None:
                return None
            try:
                return self._admit_first_dispatch(task["target"], observed)
            except Exception:  # noqa: BLE001 -- unknown capacity never clears
                return "capacity admission unavailable"

        if task.get("accepted_at") and turn_state == "IDLE":
            # The agent may have finished on its own while we waited: an
            # explicit marker always wins over a resume (review P1-2).
            tail = self._tail(task["target"], MARKER_TAIL_LINES)
            marker = find_marker(str(tail.get("output") or ""), task["task_id"]) \
                if "error" not in tail else None
            if marker is not None:
                outcome, detail = marker
                return self.store.update(task["task_id"], **base, state=outcome, completed_at=now,
                                         wait_reason=None,
                                         reason=_clip(detail or f"target printed TMCP-{outcome}"))
        # What the decision is based on: a resume may only be claimed if NO
        # dispatch happened since (review 3, P1).
        snapshot = (task["dispatches"], task.get("receipt"), task["state"])
        decision = self.autonomy.on_waiting(task, turn_state=turn_state, disk_reason=disk_reason)
        if decision.get("handback"):
            # RUNNING, not EXECUTION_ACCEPTED: the turn was already accepted
            # long ago; the acceptance timeout must not fire on a handback
            # (review 2, P2). The running path waits for idle as usual.
            return self.store.update(task["task_id"], **base, state="RUNNING",
                                     wait_reason=None, reason=None, idle_since=None)
        if "terminal" in decision:
            return self.store.update(task["task_id"], **{**base, **decision["terminal"]})
        if "hold" in decision:
            return self.store.update(task["task_id"], **{**base, **decision["hold"]})
        if decision.get("resume_first_dispatch"):
            # Capacity is back: the normal first-dispatch path (dialog checks,
            # admission re-check) sends the original first step next tick.
            return self.store.update(task["task_id"], **base, state="DISPATCHING", wait_reason=None,
                                     reason=None)
        return self._send_resume(task["task_id"], base, decision, now, snapshot)

    def _send_resume(self, task_id: str, base: dict[str, Any], decision: dict[str, Any],
                     now: float, snapshot: tuple[int, str | None, str]) -> dict[str, Any]:
        """Claim and send one resume, bound to the row the decision was made on.

        The CAS compares the DECISION's snapshot (dispatch count, receipt,
        waiting state), never a re-read row: if any supervisor dispatched in
        between -- the same resume, or a resume that then hit a new usage
        limit and went back to waiting -- the claim fails and nothing is sent
        (reviews 2 and 3, P1). A crash before the claim leaves the pending
        resume for a scope-checked re-issue.
        """
        dispatches, receipt, state = snapshot
        task = self.store.get(task_id)
        if (task is None or task["completed_at"] is not None
                or (task["dispatches"], task.get("receipt"), task["state"]) != snapshot):
            return task
        next_at = self._refusals(task_id).get("next_at")
        if next_at is not None and now < float(next_at):
            return self.store.update(task_id, **base)     # paced after a guard refusal
        if task["mode"] == "agent":
            tail = self._tail(task["target"], MARKER_TAIL_LINES)
            if "error" in tail:
                # Fail closed: an unreadable pane is no evidence of idle. The
                # pending resume stays; the read failure is surfaced (not only
                # a later scope expiry -- review 20).
                return self.store.update(task_id, **base, reason=_clip(
                    f"resume held: pane tail unreadable ({tail.get('error')}); nothing sent"))
            if self._live_workers(task_id, str(tail.get("output") or ""), now):
                # Background agents still running: not idle. The pending
                # resume (and the wait state/reason) stay as they are.
                return self.store.update(task_id, **base, reason="resume held: background agents "
                                         "still running; nothing sent")
        task = self.store.update(task_id, **base)
        task = self._dispatch({**task, "dispatches": dispatches, "receipt": receipt}, now,
                              override=(decision["resume"], decision["needle"]),
                              expected_state=state)
        if task is not None and task["dispatches"] > dispatches:
            # Only a send that went out settles the resume; a refused one
            # typed nothing and keeps the pending resume (review 16).
            self.autonomy.after_resume(task, decision["episode"])
        return task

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
        if (task.get("idempotency_key") or "").startswith(RECOVERY_KEY_PREFIX) and not (
                turn_state == "IDLE" and task.get("agent")
                and agent_of(observed) == task["agent"]):
            # Recovery successor: CREATED/UNKNOWN/startup shell is not READY.
            # Send nothing until the expected agent is idle at its composer.
            if now - task["created_at"] >= SUCCESSOR_READY_TIMEOUT_SECONDS:
                return self.store.update(
                    task["task_id"], **base, state="FAILED", completed_at=now,
                    reason="READINESS_UNVERIFIED: expected agent never observed idle at its "
                           "composer; nothing was sent")
            return self.store.update(task["task_id"], **base, state="DISPATCHING",
                                     wait_reason="READINESS_UNVERIFIED", idle_since=None)
        if turn_state == "RUNNING":
            # Busy with something else: wait for it rather than queueing
            # text into a working agent.
            return self.store.update(task["task_id"], **base, state="DISPATCHING",
                                     wait_reason="TARGET_BUSY", idle_since=None)
        # Disk gate: only a task that has never dispatched (dispatches==0,
        # no sent receipt -- see _tick_task) reaches _first_dispatch, so
        # accepted work, continuations and stuck-composer recovery are never
        # gated. A recovery successor also passes here: it was admitted
        # through disk-gated session creation, and this rechecks CURRENT
        # capacity before its first send rather than exempting it on a
        # caller-forgeable idempotency-key prefix. Structured recovery
        # shells are exempt inside the admission callable (#136).
        if self._admit_first_dispatch is not None:
            try:
                disk_reason = self._admit_first_dispatch(task["target"], observed)
            except Exception:  # noqa: BLE001 -- unknown capacity never admits
                disk_reason = "capacity admission unavailable"
            if disk_reason is not None and self._autonomy_on(task):
                decision = self.autonomy.on_admission_refused(task, disk_reason)
                if decision is not None:
                    return self.store.update(task["task_id"], **{**base, **decision, "idle_since": None})
            if disk_reason is not None:
                return self.store.update(task["task_id"], **base, state="BLOCKED",
                                         completed_at=now,
                                         wait_reason="DISK_CAPACITY_BLOCKED",
                                         reason=_clip(disk_reason), idle_since=None)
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
                reason=_clip(f"submit not confirmed; no execution evidence "
                             f"{now - sent_at:.0f}s after dispatch "
                             f"(turn {turn_state}, submitted prompt not identifiable in composer); not resending"))
        return self.store.update(task["task_id"], **base,
                                 state=("DISPATCH_UNCERTAIN" if task["state"] == "DISPATCH_UNCERTAIN"
                                        else "EXECUTION_ACCEPTED" if task.get("receipt") == RECEIPT_SUBMIT_CONFIRMED
                                        else "DISPATCHING"))

    def _recover_stuck(self, task, base, now):
        attempts = task.get("recovery_attempts") or 0
        fields = {**base, "state": "STUCK_COMPOSER", "wait_reason": "STUCK_COMPOSER"}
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
        task = self.store.update(task["task_id"], **fields, recovery_attempts=attempts + 1,
                                 last_recovery_at=now)
        try:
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
                tail = self._tail(task["target"], MARKER_TAIL_LINES)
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
        # The dispatch below is bound to the row this decision was made on:
        # if another supervisor sent the next step meanwhile, the claim's CAS
        # fails instead of chaining a second step without fresh evidence
        # (review 18, pre-existing race).
        decided = (task["dispatches"], task.get("receipt"))
        task = self.store.update(task["task_id"], **base)
        tail = self._tail(task["target"], MARKER_TAIL_LINES)
        notice = (usage_limit_notice(str(tail.get("output") or ""), task.get("dispatch_needle") or "")
                  if task["mode"] == "agent" and "error" not in tail else None)
        if self._autonomy_on(task) and task["mode"] == "agent" and "error" not in tail:
            if notice:
                # Wait for the reset without sending anything, then resume once.
                return self.store.update(task["task_id"], **self.autonomy.on_usage_limit(task, notice))
            self.autonomy.on_turn_settled(task, notice_present=False)
            waiting = self.autonomy.on_wait_marker(task, str(tail.get("output") or ""))
            if waiting is not None:
                return self.store.update(task["task_id"], **waiting)
        if notice:
            # Every further prompt would bounce off the same limit and burn
            # the continuation budget into a misleading FAILED; a human must
            # wait for the reset or switch account/model.
            return self.store.update(
                task["task_id"], state="BLOCKED", completed_at=now, wait_reason=None,
                reason=_clip(f"AGENT_USAGE_LIMIT: {notice}"))
        # Last, after every waiting/limit detector (review 16): live background
        # agents mean "not idle"; a recent guard refusal means "not yet".
        if task["mode"] == "agent" and "error" not in tail:
            held = self._hold_for_background_workers(task, str(tail.get("output") or ""), base, now)
            if held is not None:
                return held
        next_at = self._refusals(task["task_id"]).get("next_at")
        if next_at is not None and now < float(next_at):
            return self.store.update(task["task_id"], **base, idle_since=None,
                                     wait_reason="TARGET_NOT_IDLE")
        if (task["dispatches"], task.get("receipt")) != decided:
            # Another supervisor dispatched since this decision: neither send
            # nor decide a terminal outcome (budget, steps) from its counters
            # (review 19). The next tick observes its dispatch.
            return task
        return self._dispatch({**task, "dispatches": decided[0], "receipt": decided[1]}, now)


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
