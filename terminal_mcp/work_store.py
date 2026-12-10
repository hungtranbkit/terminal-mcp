"""Durable storage for the nouns Work Runtime adds, and only those.

WHAT THIS DELIBERATELY DOES NOT STORE

Tasks, their queue states, their dependencies, their dispatch bookkeeping and
their verification jobs already have a durable home in `queue_store.py` and
`verify_queue.py`. Copying any of that here would create two records of the
same fact and a race about which one is true. So a work task is a POINTER: a
row that says "queue task T on lane L belongs to work run W", plus the
work-level facts the queue has no opinion about (which are few).

What is genuinely new and therefore lives here:

  work_runs        the missing top-level noun -- a goal, its done criteria,
                   its lifecycle. `outcomes.py` is the closest existing thing
                   and is scoped to a backlog item, not to a user goal with
                   its own plan, approvals and state.
  work_tasks       the pointer above, plus per-work weight for progress.
  work_approvals   a gate with a requester, an approver and a decision. The
                   queue has PAUSED and NEEDS_HUMAN; it has no record of WHO
                   is being asked and no way to stop an agent resolving its
                   own gate.
  work_artifacts   evidence produced by a task, referenced not inlined.
  work_events      append-only. Every meaningful transition, so "why is this
                   run stuck" is answerable after the fact rather than
                   reconstructed from logs.

Same storage discipline as every other store here: SQLite, WAL, additive
migrations tracked by PRAGMA user_version, nothing destructive, and a schema
that an older build can still read.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .redaction import redact_text
from .work_analysis_gate import AnalysisGateError, evaluate as evaluate_analysis_gate
from .schema import Migration, apply_migrations

# -- work run states. The template's vocabulary, unchanged. ------------------
DRAFT = "DRAFT"
PLANNING = "PLANNING"
READY = "READY"
RUNNING = "RUNNING"
VERIFYING = "VERIFYING"
WAITING_APPROVAL = "WAITING_APPROVAL"
BLOCKED = "BLOCKED"
PAUSED = "PAUSED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
COMPLETE = "COMPLETE"

WORK_STATES = (DRAFT, PLANNING, READY, RUNNING, VERIFYING, WAITING_APPROVAL,
               BLOCKED, PAUSED, FAILED, CANCELLED, COMPLETE)
TERMINAL_WORK_STATES = (COMPLETE, CANCELLED)

# Every allowed edge. Anything absent is refused -- centralised for the same
# reason queue_store centralises its own: a transition rule trusted to each
# caller is a rule that is wrong in one of them.
WORK_TRANSITIONS: dict[str, frozenset[str]] = {
    DRAFT: frozenset({PLANNING, READY, CANCELLED}),
    PLANNING: frozenset({READY, BLOCKED, FAILED, CANCELLED, DRAFT}),
    READY: frozenset({RUNNING, PAUSED, BLOCKED, CANCELLED}),
    RUNNING: frozenset({VERIFYING, WAITING_APPROVAL, BLOCKED, PAUSED, FAILED,
                        CANCELLED, COMPLETE, READY}),
    VERIFYING: frozenset({RUNNING, WAITING_APPROVAL, COMPLETE, BLOCKED, FAILED,
                          PAUSED, CANCELLED}),
    WAITING_APPROVAL: frozenset({RUNNING, VERIFYING, BLOCKED, CANCELLED, PAUSED, FAILED}),
    BLOCKED: frozenset({READY, RUNNING, PAUSED, CANCELLED, FAILED}),
    PAUSED: frozenset({READY, RUNNING, CANCELLED}),
    FAILED: frozenset({READY, CANCELLED}),      # retryable on purpose
    CANCELLED: frozenset(),
    COMPLETE: frozenset(),
}

# Approval decisions.
APPROVAL_PENDING = "PENDING"
APPROVAL_APPROVED = "APPROVED"
APPROVAL_REJECTED = "REJECTED"
APPROVAL_EXPIRED = "EXPIRED"

# -- Approval Gate Invariant V1.1 ---------------------------------------------
# A run's gates aggregate to one verdict, FAIL > HOLD > PASS, read from the
# records (never from the order decisions arrived in).
GATE_PASS, GATE_HOLD, GATE_FAIL = "PASS", "HOLD", "FAIL"
_GATE_RANK = {GATE_PASS: 0, GATE_HOLD: 1, GATE_FAIL: 2}
# Entering one of these is a RELEASE: the coordinator may hand the run work.
# It needs the run's gate aggregate to be PASS -- also as a no-op release.
# Stop transitions (PAUSED, BLOCKED, FAILED, CANCELLED, WAITING_APPROVAL) are
# never gated: refusing to stop is worse than refusing to start.
RELEASE_STATES = frozenset({READY, RUNNING, VERIFYING, COMPLETE})
# A pending gate on a run in one of these holds its lane's dispatch, so an
# APPROVED that would lift it needs owner authority (service surfaces).
# DRAFT/PLANNING keep the old decision contract, but such a decision carries
# no owner token and never counts as PASS.
OWNER_RELEASE_STATES = frozenset({READY, RUNNING, VERIFYING, WAITING_APPROVAL,
                                  PAUSED, BLOCKED, FAILED})
# Reserved provenance token of a legacy decision. Written ONLY by
# decide_approval, in the same transaction as the decision, after the
# server-verified identity passed the configured owner policy. A caller note
# follows the token and cannot take its place; nothing is backfilled.
LEGACY_OWNER_TOKEN = "legacy-owner"
# How long a guarded write waits for another writer's lock.
GUARD_BUSY_TIMEOUT_SECONDS = 30.0


class WorkError(ValueError):
    """A refused operation, with a reason a caller can show a human."""


class WorkAnalysisGateError(AnalysisGateError, WorkError):
    """An analysis refusal is also a normal refused WorkStore operation."""


class ApprovalRefused(WorkError):
    """A refused approval operation with a stable machine-readable code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _now() -> str:
    return _utcnow().isoformat()


# -- scope-bound approvals (Owner-Driven Orchestration V1) ------------------
# A scoped approval names exactly what the owner allowed: an action, a target
# and constraints. The digest of their canonical JSON is the binding; a retry
# or recovery that presents the same scope reuses the approval, anything else
# fails closed. Legacy approvals (no scope) keep their original behaviour.
SCOPE_KEYS = ("action", "target", "constraints")
MAX_APPROVAL_TTL_SECONDS = 30 * 24 * 3600


def approval_scope_digest(scope: Any) -> tuple[str, str]:
    """(digest, canonical_json) for a scope, or ApprovalRefused SCOPE_INVALID."""
    if not isinstance(scope, dict) or set(scope) - set(SCOPE_KEYS):
        raise ApprovalRefused("SCOPE_INVALID",
                              f"scope must be an object with only {list(SCOPE_KEYS)}")
    action, target = scope.get("action"), scope.get("target")
    constraints = scope.get("constraints", {})
    if not isinstance(action, str) or not action.strip() \
            or not isinstance(target, str) or not target.strip():
        raise ApprovalRefused("SCOPE_INVALID", "scope.action and scope.target are required")
    if not isinstance(constraints, dict):
        raise ApprovalRefused("SCOPE_INVALID", "scope.constraints must be an object")
    try:
        canonical = json.dumps({"action": action.strip(), "target": target.strip(),
                                "constraints": constraints},
                               sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ApprovalRefused("SCOPE_INVALID", f"scope is not JSON-serialisable: {exc}") from exc
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest(), canonical


def _authorized_owner(verified_identity: str | None,
                      owner_identities: Any) -> str:
    """The verified identity, if and only if it is a configured owner.

    Authentication (who) and authorization (may they) are separate checks:
    a verified Access email of a team member is not the owner."""
    identity = str(verified_identity or "").strip()
    if not identity:
        raise ApprovalRefused("OWNER_IDENTITY_UNVERIFIED",
                              "a scoped approval needs a server-verified owner identity")
    owners = {str(o).strip().lower() for o in (owner_identities or ()) if str(o or "").strip()}
    if not owners:
        raise ApprovalRefused("OWNER_POLICY_UNCONFIGURED",
                              "no approval owner is configured; scoped approvals fail closed")
    if identity.lower() not in owners:
        raise ApprovalRefused("OWNER_NOT_AUTHORIZED",
                              f"{identity!r} is authenticated but is not an approval owner")
    return identity


def _approval_live(row: Any, now: datetime) -> bool:
    if row["decision"] != APPROVAL_APPROVED or row["revoked_at"]:
        return False
    return not row["expires_at"] or datetime.fromisoformat(row["expires_at"]) > now


def _gate_key(row: Any) -> tuple[Any, ...]:
    """GateKey: (work_id, work_task_id, kind, scope_digest); scope_digest is
    NULL for a legacy gate, so a legacy and a scoped gate never share a key."""
    return (row["work_id"], row["work_task_id"] or "", row["kind"], row["scope_digest"])


def _newest(rows: Sequence[Any]) -> tuple[Any, bool]:
    """(newest row, ambiguous) of ONE GateKey's rows -- the single selector
    request_approval, authorize and the run aggregate all use.

    `requested_at` is the only recorded chronology. When it is missing,
    unreadable, or the two newest rows share it, the history cannot be
    ordered and the caller must HOLD rather than guess."""
    if not rows:
        return None, False
    stamped = []
    for row in rows:
        try:
            stamped.append((datetime.fromisoformat(row["requested_at"]), row))
        except (TypeError, ValueError):
            return rows[0], True
    if len({stamp.tzinfo is None for stamp, _row in stamped}) > 1:
        # Timezone-aware and naive stamps cannot be ordered against each
        # other without guessing a zone: the history is ambiguous -> HOLD.
        return rows[0], True
    stamped.sort(key=lambda pair: pair[0], reverse=True)
    if len(stamped) > 1 and stamped[0][0] == stamped[1][0]:
        return stamped[0][1], True
    return stamped[0][1], False


def _add_approval_scope(connection: sqlite3.Connection) -> None:
    existing = {r[1] for r in connection.execute("PRAGMA table_info(work_approvals)")}
    for column in ("scope_digest", "scope_json", "expires_at", "revoked_at",
                   "revoked_by", "revoke_note"):
        if column not in existing:
            connection.execute(f"ALTER TABLE work_approvals ADD COLUMN {column} TEXT")
    # One open gate per (run, task, kind, scope): duplicate concurrent asks
    # collapse onto it instead of stacking gates.
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_work_approvals_scope_pending "
        "ON work_approvals(work_id, kind, COALESCE(work_task_id,''), scope_digest) "
        "WHERE decision = 'PENDING' AND scope_digest IS NOT NULL")
    # Immutable record: identity and scope never change; a decision is final;
    # a revocation is final. Enforced by the database, not by each caller.
    connection.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_work_approvals_immutable
        BEFORE UPDATE ON work_approvals
        WHEN NEW.approval_id IS NOT OLD.approval_id
          OR NEW.work_id IS NOT OLD.work_id
          OR NEW.work_task_id IS NOT OLD.work_task_id
          OR NEW.kind IS NOT OLD.kind
          OR NEW.requested_by IS NOT OLD.requested_by
          OR NEW.requested_at IS NOT OLD.requested_at
          OR NEW.scope_digest IS NOT OLD.scope_digest
          OR NEW.scope_json IS NOT OLD.scope_json
          OR (OLD.decision != 'PENDING' AND (
                NEW.decision IS NOT OLD.decision
             OR NEW.decided_by IS NOT OLD.decided_by
             OR NEW.decided_at IS NOT OLD.decided_at
             OR NEW.decision_note IS NOT OLD.decision_note
             OR NEW.expires_at IS NOT OLD.expires_at))
          OR (OLD.revoked_at IS NOT NULL AND (
                NEW.revoked_at IS NOT OLD.revoked_at
             OR NEW.revoked_by IS NOT OLD.revoked_by
             OR NEW.revoke_note IS NOT OLD.revoke_note))
        BEGIN
            SELECT RAISE(ABORT, 'work_approvals: immutable approval field');
        END""")


def _harden_approvals(connection: sqlite3.Connection) -> None:
    """Approval INTEGRITY in the database (PR #177 review P1-02, P1-03).

    Rows are born PENDING and bound to their own run's task; the only legal
    transitions are PENDING -> APPROVED/REJECTED with a named, non-requester
    decider, and APPROVED (scoped) -> revoked with a named revoker; scope,
    request, final and revocation fields never change; rows are never
    deleted. This is integrity, NOT authentication: a trigger cannot tell who
    is writing, and anyone who can write the file can also drop a trigger.
    Who may decide is enforced by WorkStore.decide_approval/revoke_approval
    (verified identity + owner policy); a shape-valid raw UPDATE that bypasses
    them has no atomic approval_decided event, so authorize() refuses it.
    Existing rows are neither rewritten nor backfilled."""
    connection.execute("DROP TRIGGER IF EXISTS trg_work_approvals_immutable")
    connection.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_work_approvals_insert
        BEFORE INSERT ON work_approvals
        WHEN NEW.decision IS NOT 'PENDING'
          OR NEW.decided_by IS NOT NULL OR NEW.decided_at IS NOT NULL
          OR NEW.decision_note IS NOT NULL OR NEW.expires_at IS NOT NULL
          OR NEW.revoked_at IS NOT NULL OR NEW.revoked_by IS NOT NULL
          OR NEW.revoke_note IS NOT NULL
          OR (NEW.work_task_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM work_tasks t
                WHERE t.work_task_id = NEW.work_task_id AND t.work_id = NEW.work_id))
        BEGIN
            SELECT RAISE(ABORT, 'work_approvals: a new approval is PENDING and bound to its own run');
        END""")
    connection.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_work_approvals_update
        BEFORE UPDATE ON work_approvals
        WHEN NEW.approval_id IS NOT OLD.approval_id
          OR NEW.work_id IS NOT OLD.work_id
          OR NEW.work_task_id IS NOT OLD.work_task_id
          OR NEW.kind IS NOT OLD.kind
          OR NEW.summary IS NOT OLD.summary
          OR NEW.detail IS NOT OLD.detail
          OR NEW.requested_by IS NOT OLD.requested_by
          OR NEW.requested_at IS NOT OLD.requested_at
          OR NEW.scope_digest IS NOT OLD.scope_digest
          OR NEW.scope_json IS NOT OLD.scope_json
          OR NEW.decision NOT IN ('PENDING', 'APPROVED', 'REJECTED')
          OR (OLD.decision != 'PENDING' AND (
                NEW.decision IS NOT OLD.decision
             OR NEW.decided_by IS NOT OLD.decided_by
             OR NEW.decided_at IS NOT OLD.decided_at
             OR NEW.decision_note IS NOT OLD.decision_note
             OR NEW.expires_at IS NOT OLD.expires_at))
          OR (OLD.decision = 'PENDING' AND NEW.decision = 'PENDING' AND (
                NEW.decided_by IS NOT OLD.decided_by
             OR NEW.decided_at IS NOT OLD.decided_at
             OR NEW.decision_note IS NOT OLD.decision_note
             OR NEW.expires_at IS NOT OLD.expires_at))
          OR (OLD.decision = 'PENDING' AND NEW.decision != 'PENDING' AND (
                NEW.decided_by IS NULL OR trim(NEW.decided_by) = ''
             OR NEW.decided_at IS NULL
             OR trim(NEW.decided_by) = trim(OLD.requested_by)
             OR (NEW.expires_at IS NOT NULL
                 AND (OLD.scope_digest IS NULL OR NEW.decision != 'APPROVED'))))
          OR ((NEW.revoked_at IS NOT OLD.revoked_at
               OR NEW.revoked_by IS NOT OLD.revoked_by
               OR NEW.revoke_note IS NOT OLD.revoke_note)
              AND (OLD.revoked_at IS NOT NULL OR OLD.scope_digest IS NULL
                   OR OLD.decision != 'APPROVED' OR NEW.decision != 'APPROVED'
                   OR NEW.revoked_at IS NULL
                   OR NEW.revoked_by IS NULL OR trim(NEW.revoked_by) = ''))
        BEGIN
            SELECT RAISE(ABORT, 'work_approvals: illegal or immutable approval change');
        END""")
    connection.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_work_approvals_no_delete
        BEFORE DELETE ON work_approvals
        BEGIN
            SELECT RAISE(ABORT, 'work_approvals: approval records are never deleted');
        END""")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _create_work_checkpoints(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS work_checkpoints (
            checkpoint_id TEXT PRIMARY KEY,
            idempotency_key TEXT NOT NULL UNIQUE,
            work_id TEXT NOT NULL,
            work_task_id TEXT,
            queue_task_id TEXT,
            kind TEXT NOT NULL CHECK (kind IN ('CHECKPOINT', 'RESULT')),
            state TEXT NOT NULL,
            summary TEXT NOT NULL,
            completed TEXT NOT NULL DEFAULT '[]',
            remaining TEXT NOT NULL DEFAULT '[]',
            blockers TEXT NOT NULL DEFAULT '[]',
            next_hint TEXT,
            commit_sha TEXT,
            changed_files TEXT NOT NULL DEFAULT '[]',
            evidence TEXT NOT NULL DEFAULT '[]',
            actor TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (work_id) REFERENCES work_runs(work_id) ON DELETE CASCADE,
            FOREIGN KEY (work_task_id) REFERENCES work_tasks(work_task_id) ON DELETE CASCADE
        )""")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_checkpoints_work "
        "ON work_checkpoints(work_id, created_at)")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_checkpoints_task_kind "
        "ON work_checkpoints(work_task_id, kind, created_at)")


WORK_MIGRATIONS: list[Migration] = [
    Migration(1, "baseline: work_runs/work_tasks/work_approvals/work_artifacts/work_events",
              lambda connection: None),
    Migration(2, "add durable work checkpoint and result records", _create_work_checkpoints),
    Migration(3, "scope-bound, expiring, revocable, immutable approvals", _add_approval_scope),
    Migration(4, "approval transition integrity, task binding, no delete", _harden_approvals),
]


def default_work_db_path(state_home: str | None = None) -> Path:
    override = os.environ.get("TERMINAL_MCP_WORK_DB")
    if override:
        return Path(override).expanduser()
    base = Path(state_home).expanduser() if state_home else (
        Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")))
    return Path(base) / "terminal-mcp" / "work.db"


@dataclass(frozen=True)
class WorkRun:
    work_id: str
    title: str
    goal: str
    state: str
    project_id: str | None = None
    lane: str | None = None            # the `-work` session this run drives
    done_criteria: tuple[str, ...] = ()
    created_by: str | None = None
    created_at: str = ""
    updated_at: str = ""
    paused_reason: str | None = None
    failure_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"work_id": self.work_id, "title": self.title, "goal": self.goal,
                "state": self.state, "project_id": self.project_id, "lane": self.lane,
                "done_criteria": list(self.done_criteria), "created_by": self.created_by,
                "created_at": self.created_at, "updated_at": self.updated_at,
                "paused_reason": self.paused_reason, "failure_reason": self.failure_reason,
                "metadata": dict(self.metadata)}


class WorkStore:
    def __init__(self, path: str | os.PathLike[str] | None = None, *,
                 require_analysis_gate: bool = False) -> None:
        # Default False keeps every existing deployment behaving exactly as it
        # did: only runs that opt in by carrying an `analysis_gate` block are
        # judged. See docs/work-analysis-gate.md.
        self.require_analysis_gate = bool(require_analysis_gate)
        self.path = Path(path) if path is not None else default_work_db_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._connection = sqlite3.connect(str(self.path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._create()
        apply_migrations(self._connection, WORK_MIGRATIONS)

    def _create(self) -> None:
        with self._connection:
            self._connection.execute("""
                CREATE TABLE IF NOT EXISTS work_runs (
                    work_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    state TEXT NOT NULL,
                    project_id TEXT,
                    lane TEXT,
                    done_criteria TEXT NOT NULL DEFAULT '[]',
                    created_by TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    paused_reason TEXT,
                    failure_reason TEXT,
                    metadata TEXT NOT NULL DEFAULT '{}'
                )""")
            # A POINTER at a queue task, never a copy of it. `queue_task_id`
            # is the single source of truth for that task's state; what lives
            # here is only what the queue has no opinion about.
            self._connection.execute("""
                CREATE TABLE IF NOT EXISTS work_tasks (
                    work_task_id TEXT PRIMARY KEY,
                    work_id TEXT NOT NULL,
                    queue_task_id TEXT,
                    lane TEXT,
                    title TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    required INTEGER NOT NULL DEFAULT 1,
                    position INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (work_id) REFERENCES work_runs(work_id) ON DELETE CASCADE
                )""")
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_tasks_work ON work_tasks(work_id)")
            self._connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_work_tasks_queue "
                "ON work_tasks(queue_task_id) WHERE queue_task_id IS NOT NULL")
            self._connection.execute("""
                CREATE TABLE IF NOT EXISTS work_approvals (
                    approval_id TEXT PRIMARY KEY,
                    work_id TEXT NOT NULL,
                    work_task_id TEXT,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    detail TEXT,
                    requested_by TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    decision TEXT NOT NULL DEFAULT 'PENDING',
                    decided_by TEXT,
                    decided_at TEXT,
                    decision_note TEXT,
                    FOREIGN KEY (work_id) REFERENCES work_runs(work_id) ON DELETE CASCADE
                )""")
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_approvals_work "
                "ON work_approvals(work_id, decision)")
            self._connection.execute("""
                CREATE TABLE IF NOT EXISTS work_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    work_id TEXT NOT NULL,
                    work_task_id TEXT,
                    kind TEXT NOT NULL,
                    reference TEXT NOT NULL,
                    summary TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (work_id) REFERENCES work_runs(work_id) ON DELETE CASCADE
                )""")
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_artifacts_work ON work_artifacts(work_id)")
            # Append-only. Never updated, never deleted outside retention --
            # "why is this run stuck" has to be answerable after the fact
            # rather than reconstructed from process logs.
            self._connection.execute("""
                CREATE TABLE IF NOT EXISTS work_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    work_id TEXT NOT NULL,
                    work_task_id TEXT,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    detail TEXT,
                    actor TEXT,
                    created_at TEXT NOT NULL
                )""")
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_events_work ON work_events(work_id, id)")

    # -- runs ----------------------------------------------------------------

    @contextmanager
    def _guarded(self) -> Iterable[sqlite3.Connection]:
        """One short-lived write transaction on its own connection to the
        same database (F04).

        BEGIN IMMEDIATE takes the write lock first, so every run and gate
        read made inside sees the latest committed state and no other writer
        can commit in between. Helpers called inside get THIS connection and
        never commit; any exception rolls the whole unit back explicitly."""
        conn = sqlite3.connect(str(self.path), timeout=GUARD_BUSY_TIMEOUT_SECONDS,
                               isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    @staticmethod
    def _read_run(conn: sqlite3.Connection, work_id: str) -> WorkRun | None:
        row = conn.execute("SELECT * FROM work_runs WHERE work_id = ?", (work_id,)).fetchone()
        return _row_to_run(row) if row else None

    def active_runs(self, *, lane: str | None = None) -> list[WorkRun]:
        """Every non-terminal run, optionally on one lane. Deliberately NOT
        paged: a safety veto has to see all of them (F06)."""
        sql = (f"SELECT * FROM work_runs WHERE state NOT IN "
               f"({','.join('?' * len(TERMINAL_WORK_STATES))})")
        args: list[Any] = list(TERMINAL_WORK_STATES)
        if lane is not None:
            sql += " AND lane = ?"
            args.append(lane)
        return [_row_to_run(row) for row in
                self._connection.execute(sql + " ORDER BY created_at DESC", args)]

    def lane_veto(self, lane: str, *, exclude_work_id: str | None = None) -> dict[str, Any]:
        """Does any active run on `lane` veto its dispatch? A run vetoes when
        its gate aggregate is not PASS, or while it waits for an approval
        (`exclude_work_id` skips only that state check, for the run being
        resumed). Raises on a read failure: callers fail closed."""
        reasons: list[dict[str, Any]] = []
        for run in self.active_runs(lane=lane):
            aggregate = self.gate_aggregate(run.work_id)
            if aggregate["verdict"] != GATE_PASS:
                reasons.append({"work_id": run.work_id, "verdict": aggregate["verdict"],
                                "code": aggregate["code"]})
            elif run.state == WAITING_APPROVAL and run.work_id != exclude_work_id:
                reasons.append({"work_id": run.work_id, "verdict": GATE_HOLD,
                                "code": "RUN_WAITING_APPROVAL"})
        return {"lane": lane, "vetoed": bool(reasons), "reasons": reasons}

    def create_run(self, *, title: str, goal: str, lane: str | None = None,
                   project_id: str | None = None,
                   done_criteria: Sequence[str] = (), created_by: str | None = None,
                   metadata: dict[str, Any] | None = None,
                   state: str = DRAFT) -> WorkRun:
        if state not in WORK_STATES:
            raise WorkError(f"unknown work state {state!r}")
        now = _now()
        run = WorkRun(work_id=new_id("work"), title=title.strip(), goal=goal.strip(),
                      state=state, project_id=project_id, lane=lane,
                      done_criteria=tuple(done_criteria), created_by=created_by,
                      created_at=now, updated_at=now, metadata=dict(metadata or {}))
        with self._connection:
            self._connection.execute(
                "INSERT INTO work_runs (work_id, title, goal, state, project_id, lane, "
                "done_criteria, created_by, created_at, updated_at, metadata) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (run.work_id, run.title, run.goal, run.state, run.project_id, run.lane,
                 json.dumps(list(run.done_criteria)), run.created_by, now, now,
                 json.dumps(run.metadata)))
        self.record_event(run.work_id, kind="run_created", summary=f"work created: {run.title}",
                          actor=created_by)
        return run

    def get_run(self, work_id: str) -> WorkRun | None:
        row = self._connection.execute(
            "SELECT * FROM work_runs WHERE work_id = ?", (work_id,)).fetchone()
        return _row_to_run(row) if row else None

    def list_runs(self, *, state: str | None = None, project_id: str | None = None,
                  lane: str | None = None, include_terminal: bool = True,
                  limit: int = 100) -> list[WorkRun]:
        sql, args = "SELECT * FROM work_runs WHERE 1=1", []
        if state:
            sql += " AND state = ?"
            args.append(state)
        if project_id:
            sql += " AND project_id = ?"
            args.append(project_id)
        if lane:
            sql += " AND lane = ?"
            args.append(lane)
        if not include_terminal:
            sql += f" AND state NOT IN ({','.join('?' * len(TERMINAL_WORK_STATES))})"
            args.extend(TERMINAL_WORK_STATES)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        return [_row_to_run(row) for row in self._connection.execute(sql, args)]

    def transition_run(self, work_id: str, to_state: str, *, actor: str | None = None,
                       reason: str | None = None) -> WorkRun:
        """Validated centrally. An unlisted edge is refused rather than
        applied, so an impossible state cannot be reached by any caller.

        Entering a RELEASE state (READY/RUNNING/VERIFYING/COMPLETE) -- also a
        no-op "release" into the state the run is already in -- additionally
        needs the run's gate aggregate to be PASS, read under the write lock
        (F05). The state change and its run_state event are one transaction."""
        analysis_refusal = None
        with self._guarded() as conn:
            run = self._read_run(conn, work_id)
            if run is None:
                raise WorkError(f"unknown work run {work_id!r}")
            if to_state not in WORK_STATES:
                raise WorkError(f"unknown work state {to_state!r}")
            if to_state == run.state:
                if to_state in RELEASE_STATES:
                    self._require_gate_pass(conn, run, to_state)
                return run
            self._check_edge(run, to_state)
            # Analysis Gate. AFTER the edge check so an impossible transition still
            # reports the more basic fault, and BEFORE the write so a refusal
            # leaves the run in the state it was already in. Only the edge into
            # READY is gated -- gating a run that is already executing would strand
            # it, which is worse than letting one start. See
            # docs/work-analysis-gate.md.
            if to_state == READY:
                verdict = evaluate_analysis_gate(
                    run.metadata, require_gate=self.require_analysis_gate)
                if not verdict.allowed:
                    analysis_refusal = (run, verdict)
            if analysis_refusal is None:
                self._transition_in(conn, run, to_state, actor=actor, reason=reason)
        if analysis_refusal is not None:
            run, verdict = analysis_refusal
            self.record_event(
                work_id, kind="analysis_gate_refused",
                summary=f"{run.state} -> {to_state} refused: {verdict.reason}",
                detail=verdict.message(), actor=actor)
            raise WorkAnalysisGateError(verdict)
        return self.get_run(work_id)  # type: ignore[return-value]

    @staticmethod
    def _check_edge(run: WorkRun, to_state: str) -> None:
        allowed = WORK_TRANSITIONS.get(run.state, frozenset())
        if to_state not in allowed:
            raise WorkError(
                f"{run.work_id}: {run.state} -> {to_state} is not a valid transition "
                f"(allowed: {sorted(allowed) or 'none -- terminal state'})")

    def _require_gate_pass(self, conn: sqlite3.Connection, run: WorkRun,
                           to_state: str) -> None:
        aggregate = self.gate_aggregate(run.work_id, connection=conn)
        if aggregate["verdict"] != GATE_PASS:
            raise ApprovalRefused(
                f"GATE_{aggregate['verdict']}",
                f"{run.work_id}: {run.state} -> {to_state} refused: the approval gate "
                f"aggregate is {aggregate['verdict']} ({aggregate['code']})")

    def _transition_in(self, conn: sqlite3.Connection, run: WorkRun, to_state: str, *,
                       actor: str | None, reason: str | None) -> WorkRun:
        """Apply one validated edge inside the caller's guarded transaction."""
        self._check_edge(run, to_state)
        if to_state in RELEASE_STATES:
            self._require_gate_pass(conn, run, to_state)
        conn.execute(
            "UPDATE work_runs SET state = ?, updated_at = ?, "
            "paused_reason = ?, failure_reason = ? WHERE work_id = ?",
            (to_state, _now(),
             reason if to_state in (PAUSED, BLOCKED) else None,
             reason if to_state == FAILED else None,
             run.work_id))
        self._insert_event(run.work_id, kind="run_state",
                           summary=f"{run.state} -> {to_state}", detail=reason, actor=actor,
                           connection=conn)
        return self._read_run(conn, run.work_id)  # type: ignore[return-value]

    # -- tasks ---------------------------------------------------------------

    def add_task(self, work_id: str, *, title: str, queue_task_id: str | None = None,
                 lane: str | None = None, weight: float = 1.0, required: bool = True,
                 position: int | None = None) -> dict[str, Any]:
        if self.get_run(work_id) is None:
            raise WorkError(f"unknown work run {work_id!r}")
        now = _now()
        if position is None:
            row = self._connection.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM work_tasks WHERE work_id = ?",
                (work_id,)).fetchone()
            position = int(row[0])
        task_id = new_id("wtask")
        with self._connection:
            self._connection.execute(
                "INSERT INTO work_tasks (work_task_id, work_id, queue_task_id, lane, title, "
                "weight, required, position, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (task_id, work_id, queue_task_id, lane, title, float(weight),
                 1 if required else 0, position, now, now))
        self.record_event(work_id, work_task_id=task_id, kind="task_added", summary=title)
        return self.get_task(task_id)  # type: ignore[return-value]

    def get_task(self, work_task_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM work_tasks WHERE work_task_id = ?", (work_task_id,)).fetchone()
        return dict(row) if row else None

    def tasks_for(self, work_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self._connection.execute(
            "SELECT * FROM work_tasks WHERE work_id = ? ORDER BY position, created_at",
            (work_id,))]

    def bind_queue_task(self, work_task_id: str, queue_task_id: str) -> None:
        """Attach the queue task that will actually run this work task.

        Separate from add_task because a plan is written before anything is
        enqueued, and the binding must be idempotent: re-binding the same
        queue task is a no-op, and binding a DIFFERENT one is refused rather
        than silently orphaning the first.
        """
        current = self.get_task(work_task_id)
        if current is None:
            raise WorkError(f"unknown work task {work_task_id!r}")
        existing = current.get("queue_task_id")
        if existing and existing != queue_task_id:
            raise WorkError(
                f"{work_task_id} is already bound to queue task {existing!r}; "
                f"rebinding would orphan it")
        if existing == queue_task_id:
            return
        with self._connection:
            self._connection.execute(
                "UPDATE work_tasks SET queue_task_id = ?, updated_at = ? WHERE work_task_id = ?",
                (queue_task_id, _now(), work_task_id))

    # -- checkpoints --------------------------------------------------------

    def record_checkpoint(self, work_id: str, *, idempotency_key: str, state: str,
                          summary: str, work_task_id: str | None = None,
                          queue_task_id: str | None = None,
                          completed: Any = (), remaining: Any = (), blockers: Any = (),
                          next_hint: str | None = None, commit_sha: str | None = None,
                          changed_files: Any = (), evidence: Any = (),
                          actor: str | None = None) -> dict[str, Any]:
        return self._record_checkpoint(
            work_id, kind="CHECKPOINT", idempotency_key=idempotency_key, state=state,
            summary=summary, work_task_id=work_task_id, queue_task_id=queue_task_id,
            completed=completed, remaining=remaining, blockers=blockers,
            next_hint=next_hint, commit_sha=commit_sha, changed_files=changed_files,
            evidence=evidence, actor=actor)

    def record_result_manifest(self, work_id: str, *, idempotency_key: str, state: str,
                               summary: str, work_task_id: str | None = None,
                               queue_task_id: str | None = None,
                               completed: Any = (), remaining: Any = (), blockers: Any = (),
                               next_hint: str | None = None, commit_sha: str | None = None,
                               changed_files: Any = (), evidence: Any = (),
                               actor: str | None = None) -> dict[str, Any]:
        return self._record_checkpoint(
            work_id, kind="RESULT", idempotency_key=idempotency_key, state=state,
            summary=summary, work_task_id=work_task_id, queue_task_id=queue_task_id,
            completed=completed, remaining=remaining, blockers=blockers,
            next_hint=next_hint, commit_sha=commit_sha, changed_files=changed_files,
            evidence=evidence, actor=actor)

    def _record_checkpoint(self, work_id: str, *, kind: str, idempotency_key: str,
                           state: str, summary: str, work_task_id: str | None,
                           queue_task_id: str | None, completed: Any, remaining: Any,
                           blockers: Any, next_hint: str | None, commit_sha: str | None,
                           changed_files: Any, evidence: Any,
                           actor: str | None) -> dict[str, Any]:
        # Replays return the first durable result without re-validating or
        # emitting another event. The idempotency key names that original
        # operation, not the arguments of a later retry.
        existing = self._checkpoint_by_idempotency_key(idempotency_key)
        if existing is not None:
            return existing
        if not idempotency_key or not idempotency_key.strip():
            raise WorkError("idempotency_key is required")
        if self.get_run(work_id) is None:
            raise WorkError(f"unknown work run {work_id!r}")

        if work_task_id is not None:
            task = self.get_task(work_task_id)
            if task is None:
                raise WorkError(f"unknown work task {work_task_id!r}")
            if task["work_id"] != work_id:
                raise WorkError(
                    f"work task {work_task_id!r} does not belong to work run {work_id!r}")
            bound_queue_task = task.get("queue_task_id")
            if queue_task_id is not None and bound_queue_task is not None \
                    and queue_task_id != bound_queue_task:
                raise WorkError(
                    f"work task {work_task_id!r} is bound to queue task "
                    f"{bound_queue_task!r}, not {queue_task_id!r}")
            if queue_task_id is None:
                queue_task_id = bound_queue_task

        encoded = [json.dumps(value) for value in
                   (completed, remaining, blockers, changed_files, evidence)]
        checkpoint_id = new_id("wcp")
        created_at = _now()
        with self._connection:
            cursor = self._connection.execute(
                "INSERT INTO work_checkpoints (checkpoint_id, idempotency_key, work_id, "
                "work_task_id, queue_task_id, kind, state, summary, completed, remaining, "
                "blockers, next_hint, commit_sha, changed_files, evidence, actor, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(idempotency_key) DO NOTHING",
                (checkpoint_id, idempotency_key, work_id, work_task_id, queue_task_id,
                 kind, state, summary, encoded[0], encoded[1], encoded[2], next_hint,
                 commit_sha, encoded[3], encoded[4], actor, created_at))
            if cursor.rowcount:
                self._connection.execute(
                    "INSERT INTO work_events (work_id, work_task_id, kind, summary, detail, "
                    "actor, created_at) VALUES (?,?,?,?,?,?,?)",
                    (work_id, work_task_id,
                     "checkpoint_recorded" if kind == "CHECKPOINT" else "result_recorded",
                     summary, checkpoint_id, actor, created_at))
        result = self._checkpoint_by_idempotency_key(idempotency_key)
        assert result is not None
        return result

    def latest_checkpoint(self, work_task_id: str) -> dict[str, Any] | None:
        return self._latest_for_task(work_task_id, "CHECKPOINT")

    def latest_result(self, work_task_id: str) -> dict[str, Any] | None:
        return self._latest_for_task(work_task_id, "RESULT")

    def _latest_for_task(self, work_task_id: str, kind: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM work_checkpoints WHERE work_task_id = ? AND kind = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (work_task_id, kind)).fetchone()
        return _row_to_checkpoint(row) if row else None

    def checkpoints_for(self, work_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        return [_row_to_checkpoint(row) for row in self._connection.execute(
            "SELECT * FROM work_checkpoints WHERE work_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (work_id, max(1, min(int(limit), 1000))))]

    def _checkpoint_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM work_checkpoints WHERE idempotency_key = ?",
            (idempotency_key,)).fetchone()
        return _row_to_checkpoint(row) if row else None

    # -- approvals -----------------------------------------------------------

    def request_approval(self, work_id: str, *, kind: str, summary: str,
                         requested_by: str, work_task_id: str | None = None,
                         detail: str | None = None,
                         scope: dict[str, Any] | None = None,
                         park: bool = False) -> dict[str, Any]:
        """Open a gate. Idempotent per (work, task, kind): asking twice for the
        same thing returns the open request rather than stacking gates a human
        then has to clear one by one.

        With a `scope`, idempotency is per (work, task, kind, scope digest),
        and a live APPROVED approval for the same scope is returned with
        `reused: True` instead of asking again (retry/recovery).

        Only the NEWEST row of the GateKey is ever considered: an older grant
        is never reused past a newer PENDING/REJECTED/REVOKED/EXPIRED row of
        the same key, and an unorderable history is refused (F01). With
        `park`, a new or open PENDING gate parks a RUNNING/VERIFYING run in
        the SAME transaction (F04)."""
        digest = canonical = None
        if scope is not None:
            digest, canonical = approval_scope_digest(scope)
        with self._guarded() as conn:
            run = self._read_run(conn, work_id)
            if run is None:
                raise WorkError(f"unknown work run {work_id!r}")
            self._check_task_binding(work_id, work_task_id, connection=conn)
            rows = conn.execute(
                "SELECT * FROM work_approvals WHERE work_id = ? AND kind = ? "
                "AND COALESCE(work_task_id,'') = COALESCE(?,'') AND scope_digest IS ?",
                (work_id, kind, work_task_id, digest)).fetchall()
            newest, ambiguous = _newest(rows)
            if ambiguous:
                raise ApprovalRefused("APPROVAL_CHRONOLOGY_AMBIGUOUS",
                                      "the history of this gate cannot be ordered; "
                                      "an owner must resolve it")
            if newest is not None and newest["decision"] == APPROVAL_PENDING:
                approval = dict(newest)
            elif newest is not None and digest is not None \
                    and _approval_live(newest, _utcnow()) \
                    and self._decision_audited(newest, connection=conn):
                self._insert_event(work_id, work_task_id=work_task_id, kind="approval_reused",
                                   summary=f"same scope reused: {newest['summary']}",
                                   detail=f"{newest['approval_id']} {digest}",
                                   actor=requested_by, connection=conn)
                return {**dict(newest), "reused": True}
            else:
                approval = self._insert_approval(
                    work_id, kind=kind, summary=summary, requested_by=requested_by,
                    work_task_id=work_task_id, detail=detail, scope_digest=digest,
                    scope_json=redact_text(canonical) if canonical is not None else None,
                    connection=conn)
            if park and approval["decision"] == APPROVAL_PENDING \
                    and run.state in (RUNNING, VERIFYING):
                self._transition_in(conn, run, WAITING_APPROVAL, actor=requested_by,
                                    reason=summary)
            return approval

    def _insert_approval(self, work_id: str, *, kind: str, summary: str, requested_by: str,
                         work_task_id: str | None, detail: str | None,
                         scope_digest: str | None = None,
                         scope_json: str | None = None,
                         connection: sqlite3.Connection | None = None) -> dict[str, Any]:
        if connection is None:
            with self._guarded() as conn:
                return self._insert_approval(
                    work_id, kind=kind, summary=summary, requested_by=requested_by,
                    work_task_id=work_task_id, detail=detail, scope_digest=scope_digest,
                    scope_json=scope_json, connection=conn)
        approval_id = new_id("appr")
        connection.execute(
            "INSERT INTO work_approvals (approval_id, work_id, work_task_id, kind, "
            "summary, detail, requested_by, requested_at, scope_digest, scope_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (approval_id, work_id, work_task_id, kind, summary, detail,
             requested_by, _now(), scope_digest, scope_json))
        # Same transaction: no approval without its audit event, and no
        # event for an approval that was not stored (P2-01).
        self._insert_event(work_id, work_task_id=work_task_id, kind="approval_requested",
                           summary=summary,
                           detail=kind if scope_digest is None else f"{kind} {scope_digest}",
                           actor=requested_by, connection=connection)
        return dict(connection.execute(
            "SELECT * FROM work_approvals WHERE approval_id = ?", (approval_id,)).fetchone())

    def _check_task_binding(self, work_id: str, work_task_id: str | None, *,
                            connection: sqlite3.Connection | None = None) -> None:
        if work_task_id is None:
            return
        row = (connection or self._connection).execute(
            "SELECT * FROM work_tasks WHERE work_task_id = ?", (work_task_id,)).fetchone()
        if row is None:
            raise ApprovalRefused("UNKNOWN_TASK", f"unknown work task {work_task_id!r}")
        if row["work_id"] != work_id:
            raise ApprovalRefused("TASK_NOT_IN_RUN",
                                  f"work task {work_task_id!r} does not belong to {work_id!r}")

    def _decision_audited(self, row: Any, *,
                          connection: sqlite3.Connection | None = None) -> bool:
        """A decision counts only with the approval_decided event that
        decide_approval writes in the same transaction. A raw UPDATE that
        bypassed the application has none (P1-02)."""
        prefix = f"{row['approval_id']} "
        return (connection or self._connection).execute(
            "SELECT 1 FROM work_events WHERE work_id = ? AND kind = 'approval_decided' "
            "AND actor IS ? AND substr(detail, 1, ?) = ? LIMIT 1",
            (row["work_id"], row["decided_by"], len(prefix), prefix)).fetchone() is not None

    def _legacy_owner_audited(self, row: Any, *,
                              connection: sqlite3.Connection | None = None) -> bool:
        """The legacy decision's own approval_decided event carries the
        reserved owner token in the provenance position (F03)."""
        prefix = f"{row['approval_id']} {LEGACY_OWNER_TOKEN}"
        for event in (connection or self._connection).execute(
                "SELECT detail FROM work_events WHERE work_id = ? "
                "AND kind = 'approval_decided' AND actor IS ? AND substr(detail, 1, ?) = ?",
                (row["work_id"], row["decided_by"], len(prefix), prefix)):
            if event[0] == prefix or event[0].startswith(prefix + " "):
                return True
        return False

    def _gate_status(self, conn: sqlite3.Connection, row: Any,
                     now: datetime) -> tuple[str, str | None]:
        """PASS/HOLD/FAIL of one GateKey from its newest row."""
        decision = row["decision"]
        if decision == APPROVAL_PENDING:
            return GATE_HOLD, "APPROVAL_PENDING"
        if decision == APPROVAL_REJECTED:
            return GATE_FAIL, "APPROVAL_REJECTED"
        if decision != APPROVAL_APPROVED:
            return GATE_FAIL, "APPROVAL_EXPIRED"
        if row["scope_digest"] is not None:
            if row["revoked_at"]:
                return GATE_FAIL, "APPROVAL_REVOKED"
            if not _approval_live(row, now):
                return GATE_FAIL, "APPROVAL_EXPIRED"
            if not self._decision_audited(row, connection=conn):
                return GATE_FAIL, "DECISION_UNAUDITED"
            return GATE_PASS, None
        if self._decision_audited(row, connection=conn) \
                and self._legacy_owner_audited(row, connection=conn):
            return GATE_PASS, None
        # Unverified, verified-but-not-owner, or decided before the token
        # existed: not trusted to release anything. Not a FAIL either -- a
        # fresh request of the same gate, decided by the owner, supersedes it.
        return GATE_HOLD, "LEGACY_DECISION_UNTRUSTED"

    def gate_aggregate(self, work_id: str, *,
                       connection: sqlite3.Connection | None = None) -> dict[str, Any]:
        """One verdict for every gate of a run: FAIL > HOLD > PASS (F02).

        Each GateKey is judged by its newest row only, so an older grant never
        outvotes a newer adverse row of the same key, and keys never
        substitute for each other. No gates at all is PASS."""
        conn = connection or self._connection
        now = _utcnow()
        groups: dict[tuple[Any, ...], list[Any]] = {}
        for row in conn.execute("SELECT * FROM work_approvals WHERE work_id = ? "
                                "ORDER BY rowid", (work_id,)):
            groups.setdefault(_gate_key(row), []).append(row)
        verdict, code = GATE_PASS, None
        gates: list[dict[str, Any]] = []
        for members in groups.values():
            newest, ambiguous = _newest(members)
            if ambiguous:
                gate_verdict, gate_code = GATE_HOLD, "APPROVAL_CHRONOLOGY_AMBIGUOUS"
            else:
                gate_verdict, gate_code = self._gate_status(conn, newest, now)
            gates.append({"approval_id": newest["approval_id"], "kind": newest["kind"],
                          "work_task_id": newest["work_task_id"],
                          "scope_digest": newest["scope_digest"],
                          "verdict": gate_verdict, "code": gate_code})
            if _GATE_RANK[gate_verdict] > _GATE_RANK[verdict]:
                verdict, code = gate_verdict, gate_code
        return {"work_id": work_id, "verdict": verdict, "code": code, "gates": gates}

    def _scoped_rows(self, work_id: str, kind: str, work_task_id: str | None,
                     digest: str | None = None) -> list[sqlite3.Row]:
        sql = ("SELECT * FROM work_approvals WHERE work_id = ? AND kind = ? "
               "AND COALESCE(work_task_id,'') = COALESCE(?,'') AND scope_digest IS NOT NULL")
        args: list[Any] = [work_id, kind, work_task_id]
        if digest is not None:
            sql += " AND scope_digest = ?"
            args.append(digest)
        return list(self._connection.execute(sql + " ORDER BY requested_at DESC, rowid DESC",
                                             args))

    def decide_approval(self, approval_id: str, *, decision: str, decided_by: str,
                        note: str | None = None, verified_identity: str | None = None,
                        expires_in_seconds: Any = None,
                        owner_identities: Any = None,
                        release: bool = False) -> dict[str, Any]:
        """Approve or reject. A requester may not decide their own gate.

        That rule is enforced here rather than in a caller because it is the
        entire value of the gate: an agent that can approve what it asked for
        has not been gated at all.

        A SCOPED approval is decided only by `verified_identity`, an identity
        the server itself verified (the dashboard's Cloudflare Access email).
        The caller-supplied `decided_by` is ignored for it, and without a
        verified identity the decision fails closed. The verified identity
        must also be one of `owner_identities` (the server's configured owner
        policy); none configured fails closed too. Every surface calls this
        one function, so no surface can decide what another may not.

        A LEGACY (unscoped) gate keeps its old contract -- the caller names
        the decider -- but grants no authority: authorize() only reads scoped
        approvals. Its audit event carries the provenance: the reserved
        `legacy-owner` token only when the verified identity passed the owner
        policy now, else legacy-verified / legacy-unverified. Only a
        legacy-owner approval counts as PASS for the run (F03).

        With `release` (the service surfaces): an APPROVED legacy decision
        without owner authority is refused while the run is in a state its
        pending gate holds (OWNER_RELEASE_STATES), and a parked run is
        released or blocked by the gate aggregate -- all in the decision's own
        transaction, read under the write lock (F04).
        """
        if decision not in (APPROVAL_APPROVED, APPROVAL_REJECTED):
            raise WorkError(f"decision must be {APPROVAL_APPROVED} or {APPROVAL_REJECTED}")
        identity = str(verified_identity or "").strip() or None
        # Identity against the configured owner policy, at decision time.
        # Pure (no database), so it is checked before taking the lock.
        try:
            owner: str | None = _authorized_owner(verified_identity, owner_identities)
            owner_error: ApprovalRefused | None = None
        except ApprovalRefused as exc:
            owner, owner_error = None, exc
        with self._guarded() as conn:
            row = conn.execute(
                "SELECT * FROM work_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                raise WorkError(f"unknown approval {approval_id!r}")
            if row["decision"] != APPROVAL_PENDING:
                raise ApprovalRefused("APPROVAL_ALREADY_DECIDED",
                                      f"{approval_id} was already {row['decision']}")
            expires_at = None
            if row["scope_digest"] is not None:
                if owner_error is not None:
                    raise owner_error
                decided_by = owner  # type: ignore[assignment]
                if expires_in_seconds not in (None, ""):
                    if isinstance(expires_in_seconds, bool):
                        raise ApprovalRefused("EXPIRY_INVALID",
                                              "expires_in_seconds must be an integer")
                    try:
                        ttl = int(expires_in_seconds)
                    except (TypeError, ValueError) as exc:
                        raise ApprovalRefused("EXPIRY_INVALID",
                                              "expires_in_seconds must be an integer") from exc
                    if ttl <= 0 or ttl > MAX_APPROVAL_TTL_SECONDS:
                        raise ApprovalRefused(
                            "EXPIRY_INVALID",
                            f"expires_in_seconds must be 1..{MAX_APPROVAL_TTL_SECONDS}")
                    expires_at = (_utcnow() + timedelta(seconds=ttl)).isoformat()
            elif identity:
                decided_by = identity
            if not decided_by or not str(decided_by).strip():
                raise WorkError("decided_by is required: an approval must name a decider")
            if str(decided_by).strip() == str(row["requested_by"]).strip():
                raise ApprovalRefused(
                    "SELF_APPROVAL",
                    f"{decided_by!r} requested this approval and may not also decide it")
            run = self._read_run(conn, row["work_id"])
            if row["scope_digest"] is None:
                if identity and owner is not None:
                    provenance = LEGACY_OWNER_TOKEN
                elif identity:
                    provenance = "legacy-verified"
                else:
                    provenance = "legacy-unverified"
                if release and decision == APPROVAL_APPROVED \
                        and provenance != LEGACY_OWNER_TOKEN \
                        and run is not None and run.state in OWNER_RELEASE_STATES:
                    refusal = ApprovalRefused(
                        "OWNER_AUTHORITY_REQUIRED",
                        f"{approval_id} holds dispatch of a {run.state} run; only the "
                        f"verified owner (or a scoped owner approval) may approve it")
                    refusal.owner_code = owner_error.code if owner_error else None  # type: ignore[attr-defined]
                    raise refusal
                detail = f"{approval_id} {provenance}" + (f" {note}" if note else "")
            else:
                detail = f"{approval_id} {row['scope_digest']} expires_at={expires_at}"
            changed = conn.execute(
                "UPDATE work_approvals SET decision = ?, decided_by = ?, decided_at = ?, "
                "decision_note = ?, expires_at = ? WHERE approval_id = ? AND decision = ?",
                (decision, decided_by, _now(), note, expires_at, approval_id,
                 APPROVAL_PENDING)).rowcount
            if changed != 1:  # raised inside: rolled back, no event
                raise ApprovalRefused("APPROVAL_ALREADY_DECIDED",
                                      f"{approval_id} was decided concurrently")
            self._insert_event(row["work_id"], work_task_id=row["work_task_id"],
                               kind="approval_decided",
                               summary=f"{decision}: {row['summary']}",
                               detail=detail, actor=decided_by, connection=conn)
            if release and run is not None and run.state == WAITING_APPROVAL:
                aggregate = self.gate_aggregate(row["work_id"], connection=conn)
                if aggregate["verdict"] == GATE_PASS:
                    self._transition_in(conn, run, RUNNING, actor=decided_by, reason=None)
                elif aggregate["verdict"] == GATE_FAIL:
                    self._transition_in(
                        conn, run, BLOCKED, actor=decided_by,
                        reason="approval rejected" if aggregate["code"] == "APPROVAL_REJECTED"
                        else f"approval gate {aggregate['code']}")
            return dict(conn.execute(
                "SELECT * FROM work_approvals WHERE approval_id = ?", (approval_id,)).fetchone())

    def revoke_approval(self, approval_id: str, *, verified_identity: str | None,
                        note: str | None = None,
                        owner_identities: Any = None) -> dict[str, Any]:
        """Withdraw a scoped APPROVED approval. Owner-only, final, audited.
        Running work is not killed: the next gate check fails closed."""
        actor = _authorized_owner(verified_identity, owner_identities)
        row = self._connection.execute(
            "SELECT * FROM work_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if row is None:
            raise ApprovalRefused("UNKNOWN_APPROVAL", f"unknown approval {approval_id!r}")
        if row["scope_digest"] is None or row["decision"] != APPROVAL_APPROVED:
            raise ApprovalRefused("NOT_REVOCABLE",
                                  "only an APPROVED scoped approval can be revoked")
        with self._connection:
            changed = self._connection.execute(
                "UPDATE work_approvals SET revoked_at = ?, revoked_by = ?, revoke_note = ? "
                "WHERE approval_id = ? AND revoked_at IS NULL",
                (_now(), actor, note, approval_id)).rowcount
            if changed != 1:
                raise ApprovalRefused("ALREADY_REVOKED", f"{approval_id} was already revoked")
            self._insert_event(row["work_id"], work_task_id=row["work_task_id"],
                               kind="approval_revoked", summary=f"REVOKED: {row['summary']}",
                               detail=f"{approval_id} {row['scope_digest']}", actor=actor)
        return dict(self._connection.execute(
            "SELECT * FROM work_approvals WHERE approval_id = ?", (approval_id,)).fetchone())

    def authorize(self, work_id: str, *, kind: str, scope: dict[str, Any],
                  work_task_id: str | None = None, actor: str | None = None) -> dict[str, Any]:
        """The single pre-action gate: PASS / HOLD / FAIL for exactly this scope.

        PASS  the NEWEST row of this GateKey is a live, audited owner approval.
        HOLD  the newest row is waiting for the owner (APPROVAL_PENDING), or
              the key's history cannot be ordered (APPROVAL_CHRONOLOGY_AMBIGUOUS).
        FAIL  APPROVAL_REQUIRED, SCOPE_NOT_APPROVED (scope changed/escalated),
              APPROVAL_EXPIRED, APPROVAL_REVOKED, APPROVAL_REJECTED,
              DECISION_UNAUDITED (approved outside decide_approval),
              UNKNOWN_WORK, UNKNOWN_TASK, TASK_NOT_IN_RUN or SCOPE_INVALID.
              Legacy unscoped approvals are never read here: they grant no
              authority. An older grant never outvotes a newer row of the
              same key (F01). Every check is a work event."""
        try:
            digest, _canonical = approval_scope_digest(scope)
        except ApprovalRefused as exc:
            return {"verdict": "FAIL", "code": exc.code, "detail": str(exc)}
        if self.get_run(work_id) is None:
            return {"verdict": "FAIL", "code": "UNKNOWN_WORK", "work_id": work_id}
        try:
            self._check_task_binding(work_id, work_task_id)
        except ApprovalRefused as exc:
            self.record_event(work_id, kind="approval_checked",
                              summary=f"FAIL:{exc.code} {kind}",
                              detail=f"None {digest} task={work_task_id}", actor=actor)
            return {"verdict": "FAIL", "code": exc.code, "work_id": work_id,
                    "work_task_id": work_task_id}
        verdict, code, chosen = "FAIL", "APPROVAL_REQUIRED", None
        newest, ambiguous = _newest(self._scoped_rows(work_id, kind, work_task_id, digest))
        if newest is not None:
            chosen = newest
            if ambiguous:
                verdict, code = GATE_HOLD, "APPROVAL_CHRONOLOGY_AMBIGUOUS"
            else:
                verdict, code = self._gate_status(self._connection, newest, _utcnow())
        elif self._scoped_rows(work_id, kind, work_task_id):
            code = "SCOPE_NOT_APPROVED"
        result: dict[str, Any] = {"verdict": verdict, "code": code, "work_id": work_id,
                                  "kind": kind, "scope_digest": digest,
                                  "approval_id": chosen["approval_id"] if chosen else None}
        if chosen is not None:
            result.update(decided_by=chosen["decided_by"], expires_at=chosen["expires_at"])
        self.record_event(work_id, work_task_id=work_task_id, kind="approval_checked",
                          summary=f"{verdict}:{code or 'OK'} {kind}",
                          detail=f"{result['approval_id']} {digest}", actor=actor)
        return result

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM work_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return dict(row) if row else None

    def approvals_for(self, work_id: str, *, pending_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM work_approvals WHERE work_id = ?"
        args: list[Any] = [work_id]
        if pending_only:
            sql += " AND decision = ?"
            args.append(APPROVAL_PENDING)
        sql += " ORDER BY requested_at"
        return [dict(row) for row in self._connection.execute(sql, args)]

    def pending_approvals(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [dict(row) for row in self._connection.execute(
            "SELECT * FROM work_approvals WHERE decision = ? ORDER BY requested_at LIMIT ?",
            (APPROVAL_PENDING, max(1, min(int(limit), 500))))]

    # -- artifacts + events --------------------------------------------------

    def add_artifact(self, work_id: str, *, kind: str, reference: str,
                     summary: str | None = None,
                     work_task_id: str | None = None) -> dict[str, Any]:
        """Evidence is REFERENCED, never inlined: a path, a commit, a URL, a
        test-run id. Storing content here would turn the work log into a
        second place secrets could come to rest."""
        artifact_id = new_id("art")
        with self._connection:
            self._connection.execute(
                "INSERT INTO work_artifacts (artifact_id, work_id, work_task_id, kind, "
                "reference, summary, created_at) VALUES (?,?,?,?,?,?,?)",
                (artifact_id, work_id, work_task_id, kind, reference, summary, _now()))
        return dict(self._connection.execute(
            "SELECT * FROM work_artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone())

    def artifacts_for(self, work_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self._connection.execute(
            "SELECT * FROM work_artifacts WHERE work_id = ? ORDER BY created_at", (work_id,))]

    def record_event(self, work_id: str, *, kind: str, summary: str,
                     detail: str | None = None, actor: str | None = None,
                     work_task_id: str | None = None) -> None:
        with self._connection:
            self._insert_event(work_id, kind=kind, summary=summary, detail=detail,
                               actor=actor, work_task_id=work_task_id)

    def _insert_event(self, work_id: str, *, kind: str, summary: str,
                      detail: str | None = None, actor: str | None = None,
                      work_task_id: str | None = None,
                      connection: sqlite3.Connection | None = None) -> None:
        """Write an event inside the CALLER's transaction (no commit)."""
        (connection or self._connection).execute(
            "INSERT INTO work_events (work_id, work_task_id, kind, summary, detail, "
            "actor, created_at) VALUES (?,?,?,?,?,?,?)",
            (work_id, work_task_id, kind, summary, detail, actor, _now()))

    def events_for(self, work_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        return [dict(row) for row in self._connection.execute(
            "SELECT * FROM work_events WHERE work_id = ? ORDER BY id DESC LIMIT ?",
            (work_id, max(1, min(int(limit), 1000))))]

    def close(self) -> None:
        self._connection.close()


def _row_to_run(row: sqlite3.Row) -> WorkRun:
    return WorkRun(
        work_id=row["work_id"], title=row["title"], goal=row["goal"], state=row["state"],
        project_id=row["project_id"], lane=row["lane"],
        done_criteria=tuple(json.loads(row["done_criteria"] or "[]")),
        created_by=row["created_by"], created_at=row["created_at"],
        updated_at=row["updated_at"], paused_reason=row["paused_reason"],
        failure_reason=row["failure_reason"],
        metadata=json.loads(row["metadata"] or "{}"))


def _row_to_checkpoint(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    for field_name in ("completed", "remaining", "blockers", "changed_files", "evidence"):
        result[field_name] = json.loads(result[field_name])
    return result
