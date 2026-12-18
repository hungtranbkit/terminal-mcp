from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any

from . import __version__
from .redaction import redact_text
from .schema import Migration, apply_migrations

# P1 hardening item #10: version 1 is the baseline -- everything above
# (input_audit/idempotent_sends, including every column the pre-existing
# ad-hoc pattern already added) as of this db's first open under the
# versioned-migration system. A no-op apply: its only job is stamping
# PRAGMA user_version so future schema changes append Migration(2, ...),
# Migration(3, ...) here instead of another bare, untracked ALTER TABLE.
def _add_correlation_id_column(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE input_audit ADD COLUMN correlation_id TEXT")


def _add_loop_protection_columns(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE input_audit ADD COLUMN origin TEXT")
    connection.execute("ALTER TABLE input_audit ADD COLUMN trace_id TEXT")
    connection.execute("ALTER TABLE input_audit ADD COLUMN parent_turn_id TEXT")
    connection.execute("ALTER TABLE input_audit ADD COLUMN depth INTEGER")


def _add_operator_debugging_columns(connection: sqlite3.Connection) -> None:
    """The fields an operator actually needs to debug an incident.

    `actor` matters most and was the real defect: the dashboard had been
    smuggling the acting identity into `reason` (`reason=error or granted_by`),
    so a row could carry EITHER who did it OR why it was denied, never both --
    and a denied action lost the actor entirely, which is exactly the row you
    most want to attribute.
    """
    connection.execute("ALTER TABLE input_audit ADD COLUMN actor TEXT")
    connection.execute("ALTER TABLE input_audit ADD COLUMN node_id TEXT")
    connection.execute("ALTER TABLE input_audit ADD COLUMN latency_ms REAL")
    # Which rule decided, and which generation of it -- so "denied" can be
    # traced to a grant, an input policy or a default rather than guessed at.
    connection.execute("ALTER TABLE input_audit ADD COLUMN policy_source TEXT")
    connection.execute("ALTER TABLE input_audit ADD COLUMN policy_version TEXT")
    for column in ("timestamp", "actor", "action", "session", "result"):
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS idx_input_audit_{column} "
            f"ON input_audit({column})")


def _add_session_task_labels(connection: sqlite3.Connection) -> None:
    """Current task label per session (task_labels.py). One row per
    (node_id, session); replaced in place, so the table stays bounded by the
    number of sessions ever labeled. Summaries are redacted, <= 140 chars."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS session_task_labels (
            node_id TEXT NOT NULL,
            session TEXT NOT NULL,
            summary TEXT NOT NULL,
            source TEXT NOT NULL,
            task_id TEXT,
            request_key TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (node_id, session)
        )
    """)


AUDIT_MIGRATIONS: list[Migration] = [
    Migration(1, "baseline: input_audit + idempotent_sends as of the P1 hardening pass", lambda connection: None),
    # P0 Part A.5: every send attempt (not just idempotency-keyed ones) now
    # carries a correlation_id, ties an audit row to the exact adapter-
    # evidence decision that produced it, and lets a caller reconciling
    # after a lost response look the attempt up by something narrower than
    # session+timestamp.
    Migration(2, "add input_audit.correlation_id for P0 delivery-state reconciliation", _add_correlation_id_column),
    # Prompt-submission reliability upgrade, P11: schema-only prep for
    # future agent-bridge loop protection (e.g. a ChatGPT-Web-adapter turn
    # re-entering a Codex/Claude session) -- all four columns are optional
    # and NULL for every current caller (terminal_send_text/_granted accept
    # them but nothing sets them yet outside tests). See
    # docs/prompt-submission.md.
    Migration(3, "add input_audit.origin/trace_id/parent_turn_id/depth for P11 loop-protection metadata",
               _add_loop_protection_columns),
    # Permission/audit policy audit, 2026-09-12: operators could not debug
    # from this log because it recorded no actor, no node, no latency and no
    # policy provenance -- and had no filters to find anything with. Additive
    # and NULL for every existing row.
    Migration(4, "add input_audit.actor/node_id/latency_ms/policy_source/policy_version "
                 "+ query indexes for operator debugging",
               _add_operator_debugging_columns),
    # Live Session Monitor "TASK HIỆN TẠI": what each session is working on
    # now, set by titled sends / task starts / create_session initial_prompt.
    Migration(5, "add session_task_labels for the per-session current task label",
              _add_session_task_labels),
    # P1 #6: owner token for a bare (result_json IS NULL) idempotency
    # claim, so the claimant can heartbeat-renew it while a slow send is
    # in progress and settle it compare-and-swap style -- a claimant that
    # was reclaimed as stale can neither renew nor overwrite the new
    # owner's receipt. NULL for every pre-existing row and for result
    # rows written through claim_idempotent_record/reclaim (those fence
    # on the stored record itself, #187).
    Migration(6, "add idempotent_sends.claim_owner for owner-checked claim renewal/settle",
              lambda connection: connection.execute(
                  "ALTER TABLE idempotent_sends ADD COLUMN claim_owner TEXT")),
]


def default_audit_path() -> Path:
    override = os.environ.get("TERMINAL_MCP_AUDIT_DB")
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "audit.db"


def text_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sanitized_preview(text: str, limit: int = 240) -> str:
    compact = " ".join(redact_text(text).split())
    return compact[:limit]


class AuditStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_audit_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connection() as connection:
            # P0 audit re-pass: every other store in this project (bindings/
            # grants/lease/supervisor/supervisor2) sets WAL mode; this one
            # was missed. WAL is a property of the database FILE, not the
            # connection, so setting it once here (matching bindings.py/
            # grants.py's exact pattern) is sufficient -- it persists across
            # every future connection/process, never needs repeating per-
            # connect. Matters specifically for this store: audit.record()
            # runs on every terminal_send_text/_keys call, a genuinely hot
            # path, from potentially several processes at once (HTTP,
            # STDIO, dashboard, Supervisor v2) -- the P0 Part B concurrent-
            # access work already covers every other store's readers/
            # writers not blocking each other under that exact load; this
            # store had been left on SQLite's default rollback-journal mode,
            # which blocks readers against writers (and vice versa) far more
            # than WAL does.
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS input_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL, action TEXT NOT NULL,
                    binding TEXT, session TEXT,
                    text_sha256 TEXT, text_preview TEXT, text_length INTEGER,
                    keys TEXT, press_enter INTEGER NOT NULL DEFAULT 0,
                    result TEXT NOT NULL, reason TEXT,
                    source_transport TEXT NOT NULL, server_version TEXT NOT NULL
                )
            """)
            # P0-4: durable idempotency keys for input submissions. A row is
            # first inserted with result_json = NULL to *claim* the key
            # (INSERT OR IGNORE -- only the first caller for a given key
            # ever wins the claim, even across process restarts, since this
            # is on disk), then updated with the real result once the send
            # completes. Never stores raw prompt text -- result_json is
            # exactly the same response dict callers already get back
            # (sent/characters/press_enter/submit_status/error, no text).
            connection.execute("""
                CREATE TABLE IF NOT EXISTS idempotent_sends (
                    idempotency_key TEXT PRIMARY KEY,
                    result_json TEXT,
                    created_at TEXT NOT NULL
                )
            """)
            apply_migrations(connection, AUDIT_MIGRATIONS)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    @contextlib.contextmanager
    def _connection(self):
        """Open a connection, commit/rollback its transaction on exit (the
        same semantics `with self._connect() as connection:` already had —
        sqlite3.Connection's own context manager only manages the
        transaction), and *also* always close the underlying OS handle,
        which that alone never does. Relying on garbage collection to
        eventually close it leaks one real file descriptor per call — fine
        for occasional use, fatal ("Too many open files") for anything
        called on a hot path (e.g. a poll loop)."""
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def record(self, *, action: str, session: str | None, result: str,
               binding: str | None = None, text: str | None = None,
               keys: list[str] | None = None, press_enter: bool = False,
               reason: str | None = None, source_transport: str = "mcp",
               correlation_id: str | None = None, origin: str | None = None,
               trace_id: str | None = None, parent_turn_id: str | None = None,
               depth: int | None = None, actor: str | None = None,
               node_id: str | None = None, latency_ms: float | None = None,
               policy_source: str | None = None,
               policy_version: str | None = None) -> None:
        """`actor` and `reason` are SEPARATE fields and must stay that way.

        They shared one column until 2026-09-12, which meant a denied action
        recorded why it was denied and forgot who attempted it -- the single
        most useful pairing in the whole log, and the one case where losing
        half of it matters most.
        """
        with self._connection() as connection:
            connection.execute(
                """INSERT INTO input_audit
                (timestamp, action, binding, session, text_sha256, text_preview,
                 text_length, keys, press_enter, result, reason, source_transport, server_version,
                 correlation_id, origin, trace_id, parent_turn_id, depth,
                 actor, node_id, latency_ms, policy_source, policy_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (datetime.now(timezone.utc).isoformat(), action, binding, session,
                 text_fingerprint(text) if text is not None else None,
                 sanitized_preview(text) if text is not None else None,
                 len(text) if text is not None else None,
                 json.dumps(keys) if keys is not None else None, int(press_enter),
                 result, reason, source_transport, __version__, correlation_id,
                 origin, trace_id, parent_turn_id, depth,
                 actor, node_id, latency_ms, policy_source, policy_version),
            )

    def last_input_epoch(self, session: str) -> float | None:
        """Epoch of the controller's most recent delivered input to (or
        creation of) `session`. Activity evidence for the agent-session
        lifecycle reconciler: Ink agent CLIs never advance tmux's own
        activity stamp, so a session an operator is actively driving
        through Terminal MCP would otherwise look idle."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT MAX(timestamp) FROM input_audit WHERE session = ? AND "
                "((action IN ('send_text', 'send_keys') AND result IN ('SENT', 'SENT_UNCONFIRMED')) "
                "OR (action = 'create_session' AND result = 'CREATED'))", (session,)).fetchone()
        if not row or not row[0]:
            return None
        try:
            return datetime.fromisoformat(row[0]).timestamp()
        except ValueError:
            return None

    def latest_input_index(self, since: str, *, limit: int = 2000) -> dict[str, dict[str, Any]]:
        """Newest delivered input and creation per session since `since` (ISO).

        ONE bounded read for the Live Session Monitor, which must show a
        direct `send`/`send_wait` session (no durable task row exists for it)
        as soon as the controller delivered input to it. Returns
        `{session: {"last_input_at", "last_input_action", "last_input_preview",
        "created_at"}}`; the preview is the already-redacted 240-char
        `text_preview`, so callers must still role-gate it.
        """
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT session, action, timestamp, text_preview FROM input_audit "
                "WHERE timestamp >= ? AND session IS NOT NULL AND "
                "((action IN ('send_text', 'send_keys') AND result IN ('SENT', 'SENT_UNCONFIRMED')) "
                "OR (action = 'create_session' AND result = 'CREATED')) "
                "ORDER BY id DESC LIMIT ?", (since, max(1, int(limit)))).fetchall()
        index: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = index.setdefault(row["session"], {})
            if row["action"] == "create_session":
                entry.setdefault("created_at", row["timestamp"])
            elif "last_input_at" not in entry:
                entry["last_input_at"] = row["timestamp"]
                entry["last_input_action"] = row["action"]
                entry["last_input_preview"] = row["text_preview"]
        return index

    # -- per-session current task label (task_labels.py) ------------------

    def set_task_label(self, *, node_id: str, session: str, summary: str, source: str,
                       task_id: str | None = None,
                       request_key: str | None = None) -> dict[str, Any]:
        """Replace the current task label of (node_id, session)."""
        row = {"node_id": node_id, "session": session, "summary": summary,
               "source": source, "task_id": task_id, "request_key": request_key,
               "updated_at": datetime.now(timezone.utc).isoformat()}
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO session_task_labels "
                "(node_id, session, summary, source, task_id, request_key, updated_at) "
                "VALUES (:node_id, :session, :summary, :source, :task_id, :request_key, :updated_at) "
                "ON CONFLICT(node_id, session) DO UPDATE SET summary = excluded.summary, "
                "source = excluded.source, task_id = excluded.task_id, "
                "request_key = excluded.request_key, updated_at = excluded.updated_at", row)
        return row

    def get_task_label(self, node_id: str, session: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM session_task_labels WHERE node_id = ? AND session = ?",
                (node_id, session)).fetchone()
        return dict(row) if row else None

    def delete_task_label(self, node_id: str, session: str) -> int:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM session_task_labels WHERE node_id = ? AND session = ?",
                (node_id, session))
        return cursor.rowcount

    def task_label_index(self, *, limit: int = 5000) -> dict[tuple[str, str], dict[str, Any]]:
        """Every label as {(node_id, session): row} -- one read per monitor build."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM session_task_labels ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return {(row["node_id"], row["session"]): dict(row) for row in rows}

    def prune(self, retention: int) -> int:
        """P1 hardening item #9: input_audit has no other retention limit
        -- every terminal_send_text/_keys call ever recorded stays forever
        otherwise. Same "keep the most recent N rows" shape as
        SupervisorStore.prune_events; called periodically (not on this
        hot record() path itself -- see maintenance.py) so a busy send
        volume never pays this DELETE's cost per-call."""
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM input_audit WHERE id NOT IN "
                "(SELECT id FROM input_audit ORDER BY id DESC LIMIT ?)",
                (retention,),
            )
        return cursor.rowcount

    def prune_idempotency_keys(self, older_than_days: int) -> int:
        """Unlike input_audit's "keep the most recent N" shape, this is
        time-based: an idempotency key only needs to outlive a plausible
        retry window (a caller re-sending the exact same key after a
        dropped response), not stay forever -- but it must never be
        pruned so aggressively that a legitimate delayed retry sees a
        fresh, un-deduplicated send instead of its original stored result."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM idempotent_sends WHERE created_at < ?", (cutoff,),
            )
        return cursor.rowcount

    def claim_idempotency_key(self, key: str, *, stale_after_seconds: float = 30.0,
                              owner_id: str | None = None) -> bool:
        """Returns True if this call is the one that gets to actually
        perform the action (first claim of this key, ever -- durable
        across process restart since it's on disk); False if another
        caller (a prior completed call, or a concurrent in-flight one)
        already claimed it first.

        P0 Part A.5/B: a claim whose result_json is still NULL after
        `stale_after_seconds` is reclaimed rather than left blocking
        forever -- a claimant that crashed (process killed, host restart)
        between claiming and storing its result would otherwise leave every
        future retry of that exact key permanently stuck reporting
        DUPLICATE_IN_PROGRESS for an attempt that will never actually
        finish. Reclaim is a plain UPDATE gated on both conditions
        (result_json IS NULL AND created_at < cutoff) so a genuinely
        in-flight concurrent claim (any age under the threshold) is never
        disturbed -- this only ever fires for an abandoned claim, and the
        reclaiming caller becomes the new sole owner exactly as if it had
        won the original INSERT OR IGNORE race.

        P1 #6: `owner_id` (a fresh per-attempt token, e.g. core.py's
        correlation_id) is recorded on the claim so that owner -- and
        only that owner -- can renew it (`renew_idempotency_claim`) while
        its send is still in progress and settle it
        (`store_idempotent_result(..., owner_id=...)`). Without renewal a
        send slower than `stale_after_seconds` (a 30s composer grace is
        config-legal, on top of settle/recovery/tmux stalls) looked
        exactly like a crashed claimant: a same-key retry reclaimed the
        key and dispatched a SECOND time, and the slow first caller's
        unconditional store then overwrote the second caller's receipt.
        A claim taken without an owner_id keeps the legacy NULL owner:
        it cannot be renewed, and only the legacy unconditional store
        settles it."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO idempotent_sends "
                "(idempotency_key, result_json, created_at, claim_owner) VALUES (?, NULL, ?, ?)",
                (key, now, owner_id),
            )
            if cursor.rowcount == 1:
                return True
            cutoff = (datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)).isoformat()
            reclaim = connection.execute(
                "UPDATE idempotent_sends SET created_at = ?, claim_owner = ? "
                "WHERE idempotency_key = ? AND result_json IS NULL AND created_at < ?",
                (now, owner_id, key, cutoff),
            )
        return reclaim.rowcount == 1

    def renew_idempotency_claim(self, key: str, owner_id: str) -> bool:
        """Heartbeat for an in-progress claim: push its staleness clock
        (`created_at`) to now, but ONLY for the recorded owner of a
        still-unsettled claim. False means ownership is gone -- the
        claim was reclaimed as stale by a newer caller, already settled,
        or never this owner's -- and the caller must not treat the key
        as still exclusively theirs. Renewing someone else's claim is
        impossible by construction (owner_id is in the WHERE clause),
        so a stalled-then-resumed ex-owner cannot keep a newer owner's
        claim artificially fresh either."""
        if not owner_id:
            return False
        with self._connection() as connection:
            cursor = connection.execute(
                "UPDATE idempotent_sends SET created_at = ? "
                "WHERE idempotency_key = ? AND result_json IS NULL AND claim_owner = ?",
                (datetime.now(timezone.utc).isoformat(), key, owner_id),
            )
        return cursor.rowcount == 1

    @staticmethod
    def _commit_claim(connection: sqlite3.Connection) -> None:
        connection.execute("COMMIT")

    def claim_idempotent_record(self, key: str,
                                decide: Callable[[str, dict[str, Any] | None, float, float | None],
                                                 dict[str, Any] | None]) -> dict[str, Any]:
        """Atomically claim a key AND write its first complete record.

        One ``BEGIN IMMEDIATE`` transaction reads the row, takes the time only
        after the write lock is held, asks ``decide(state, saved, now, age)``
        what to write, writes it and commits. No other connection can ever
        see the key as a bare NULL claim, and the caller owns the key only
        once this returns: the returned ``committed`` is the exact stored
        record, the ``expected`` value for every later
        ``reclaim_idempotent_result`` compare-and-swap. No lock is held after
        return. ``decide`` must be quick and pure: it runs under the lock.

        ``state`` is ABSENT (no row), NULL (a bare claim from
        ``claim_idempotency_key``, with ``age`` in seconds, None if
        unreadable) or RESULT (``saved`` is the stored record). A NULL claim
        is never taken over here: nothing in it says what its writer did.
        Any database error, including an uncertain COMMIT, raises; the caller
        must then treat ownership as unknown.
        """
        connection = self._connect()
        try:
            connection.isolation_level = None  # explicit transaction below
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT result_json, created_at FROM idempotent_sends WHERE idempotency_key = ?",
                    (key,)).fetchone()
                now = time.time()  # sampled under the write lock
                saved: dict[str, Any] | None = None
                age: float | None = None
                if row is None:
                    state = "ABSENT"
                elif row[0] is None:
                    state = "NULL"
                    try:
                        age = now - datetime.fromisoformat(row[1]).timestamp()
                    except (TypeError, ValueError):
                        age = None
                else:
                    state, saved = "RESULT", json.loads(row[0])
                chosen = decide(state, saved, now, age)
                committed = None
                if chosen is not None:
                    if state == "NULL":
                        raise ValueError("a bare NULL claim is never taken over")
                    text = json.dumps(chosen)
                    created = datetime.fromtimestamp(now, timezone.utc).isoformat()
                    if state == "ABSENT":
                        cursor = connection.execute(
                            "INSERT INTO idempotent_sends "
                            "(idempotency_key, result_json, created_at, claim_owner) "
                            "VALUES (?, ?, ?, NULL)", (key, text, created))
                    else:
                        cursor = connection.execute(
                            "UPDATE idempotent_sends SET result_json = ?, created_at = ?, "
                            "claim_owner = NULL "
                            "WHERE idempotency_key = ? AND result_json = ?",
                            (text, created, key, row[0]))
                    if cursor.rowcount != 1:
                        raise sqlite3.DatabaseError("idempotency claim did not write exactly one row")
                    committed = json.loads(text)
                self._commit_claim(connection)
            except BaseException:
                if connection.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
        return {"state": state, "saved": saved, "committed": committed, "age": age}

    def store_idempotent_result(self, key: str, result: dict[str, Any],
                                owner_id: str | None = None) -> bool:
        """Settle a claim with its final receipt. Returns True iff this
        call wrote the row.

        With `owner_id` this is a compare-and-swap: it writes only while
        the row is still THIS owner's unsettled claim, so a slow caller
        whose claim was reclaimed (or whose receipt was already stored)
        can never clobber the newer owner's receipt -- the P1 #6
        overwrite. False means ownership was lost; the stored row (if
        any) is someone else's and must be left exactly as it is.

        Without `owner_id` the legacy unconditional UPDATE is kept for
        callers/tests that never took an owned claim; every production
        send path now passes its owner token."""
        with self._connection() as connection:
            if owner_id is not None:
                cursor = connection.execute(
                    "UPDATE idempotent_sends SET result_json = ?, claim_owner = NULL "
                    "WHERE idempotency_key = ? AND result_json IS NULL AND claim_owner = ?",
                    (json.dumps(result), key, owner_id),
                )
            else:
                cursor = connection.execute(
                    "UPDATE idempotent_sends SET result_json = ? WHERE idempotency_key = ?",
                    (json.dumps(result), key),
                )
        return cursor.rowcount == 1

    def reclaim_idempotent_result(self, key: str, expected: dict[str, Any],
                                  replacement: dict[str, Any]) -> bool:
        """Compare-and-swap a STORED result: True only for the one caller whose
        `expected` still matches the row, which then owns the key again.

        Used to re-run a request whose saved outcome says nothing was sent
        (e.g. a preflight probe timeout), so a retry with the same key can
        proceed while a concurrent retry cannot also proceed."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT result_json FROM idempotent_sends WHERE idempotency_key = ?", (key,)).fetchone()
            if row is None or row[0] is None or json.loads(row[0]) != expected:
                return False
            cursor = connection.execute(
                "UPDATE idempotent_sends SET result_json = ?, created_at = ?, claim_owner = NULL "
                "WHERE idempotency_key = ? AND result_json = ?",
                (json.dumps(replacement), datetime.now(timezone.utc).isoformat(), key, row[0]))
        return cursor.rowcount == 1

    def get_idempotent_result(self, key: str) -> dict[str, Any] | None:
        """None means either the key was never claimed, or it was claimed
        but the claiming call hasn't stored a result yet (still in flight)
        -- callers distinguish those two cases via claim_idempotency_key's
        own return value, not this method alone."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT result_json FROM idempotent_sends WHERE idempotency_key = ?", (key,),
            ).fetchone()
        if row is None or row["result_json"] is None:
            return None
        return json.loads(row["result_json"])

    def list(self, limit: int = 50, binding: str | None = None,
             session: str | None = None, *, at_or_before: str | None = None) -> list[dict[str, Any]]:
        """The original, unchanged signature -- every existing caller keeps
        working. `search()` below is the one operators should use."""
        return self.search(limit=limit, binding=binding, session=session,
                           until=at_or_before, timestamp_order=at_or_before is not None)["events"]

    def search(self, *, limit: int = 50, offset: int = 0, binding: str | None = None,
               session: str | None = None, actor: str | None = None,
               action: str | None = None, result: str | None = None,
               node_id: str | None = None, since: str | None = None,
               until: str | None = None, query: str | None = None,
               denied_only: bool = False, timestamp_order: bool = False) -> dict[str, Any]:
        """Find the rows that explain an incident.

        Without this the log was a 50-row reverse-chronological list with no
        way to narrow it -- which is not a privacy control, just an
        unusable one. Every filter here is on OPERATIONAL fields (see
        access_policy): who, what, where, when, allowed or denied.

        `query` is a substring match over the OPERATIONAL text fields plus
        the already-redacted preview. It deliberately does not search
        text_sha256: letting a caller confirm a guessed plaintext by its
        hash would turn a fingerprint back into an oracle.
        """
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        clauses: list[str] = []
        params: list[Any] = []

        def eq(column: str, value: Any) -> None:
            if value is not None and value != "":
                clauses.append(f"{column} = ?")
                params.append(value)

        eq("binding", binding)
        eq("session", session)
        eq("actor", actor)
        eq("action", action)
        eq("result", result)
        eq("node_id", node_id)
        if since:
            clauses.append("timestamp >= ?")
            params.append(since)
        if until:
            clauses.append("timestamp <= ?")
            params.append(until)
        if denied_only:
            # What an operator asks first: "what got refused, and why".
            clauses.append("(result LIKE 'DENIED%' OR result LIKE 'BLOCKED%' "
                           "OR result LIKE '%FAILED%' OR reason IS NOT NULL)")
        if query:
            like = f"%{query}%"
            clauses.append("(COALESCE(action,'') LIKE ? OR COALESCE(session,'') LIKE ? "
                           "OR COALESCE(actor,'') LIKE ? OR COALESCE(reason,'') LIKE ? "
                           "OR COALESCE(node_id,'') LIKE ? OR COALESCE(text_preview,'') LIKE ? "
                           "OR COALESCE(correlation_id,'') LIKE ?)")
            params.extend([like] * 7)

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM input_audit" + where, params).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM input_audit" + where +
                (" ORDER BY timestamp DESC, id DESC" if timestamp_order else " ORDER BY id DESC") + " LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
        events = []
        for row in rows:
            item = dict(row)
            item["preview"] = item.pop("text_preview")
            item["keys"] = json.loads(item["keys"]) if item["keys"] else None
            item["press_enter"] = bool(item["press_enter"])
            events.append(item)
        return {"events": events, "total": int(total), "limit": limit, "offset": offset,
                "returned": len(events),
                "has_more": offset + len(events) < int(total)}

    def distinct_values(self, column: str, *, limit: int = 200) -> list[str]:
        """Values to populate a filter dropdown with.

        Column is checked against a fixed allowlist rather than interpolated:
        this string reaches SQL, and the one place a filter helper turns into
        an injection is here.
        """
        allowed = {"actor", "action", "result", "session", "node_id",
                   "source_transport", "policy_source"}
        if column not in allowed:
            return []
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT DISTINCT {column} FROM input_audit "
                f"WHERE {column} IS NOT NULL AND {column} != '' "
                f"ORDER BY {column} LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()
        return [row[0] for row in rows]
