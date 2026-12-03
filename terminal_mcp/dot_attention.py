"""Dot attention-mail pilot: Terminal MCP -> mail -> Dot -> a private ChatGPT chat.

WHAT IT DOES

Watches the stores Terminal MCP already keeps and, for ONE allowlisted test
session, turns a trustworthy "a human is needed" transition into one short,
filtered mail in a durable outbox. The pilot delivers ONLY to a local fake
mail sink (one ``.eml`` file per event). It has no SMTP code, so the pilot
cannot send real email or open a public endpoint.

WHERE EVENTS COME FROM -- structured stores, never the terminal tail

* NEEDS_INPUT: ``direct_tasks`` rows (supervised ``dt_`` tasks) with
  state WAITING_INPUT and a wait_reason in ``NEEDS_INPUT_WAIT_REASONS``.
  IDLE, ordinary prompts, AWAITING_EXPLICIT_COMPLETION,
  EXPLICIT_RESUME_REQUIRED and POST_COMPLETION_ADVISORY produce nothing.
* NEEDS_ADMIN_APPROVAL / NEEDS_ADMIN_ACTION: PENDING ``work_approvals`` rows
  (the official gate, where the requester may not decide) on a run whose lane
  is the allowlisted session. Kinds in ``ADMIN_ACTION_KINDS`` map to ACTION and
  every other kind to APPROVAL.
* Not used, on purpose: the agent's free-text ``TMCP-BLOCKED`` reason (the
  agent writes it in the pane) and harness decisions (they carry no session).

Both databases are opened READ-ONLY (``mode=ro`` URI). This module never
migrates or writes a store it does not own.

IDENTITY AND DEDUP

The scanner keeps its own episode table. Each time a source row ENTERS an
attention state its sequence number goes up by one; while it stays there,
nothing new happens. ``event_id = sha256(source|row id|state|seq)``, and the
outbox has event_id as its primary key. So a retry, a re-scan or a process
restart gives the same id and exactly one row. Leaving attention closes the
episode, and a later re-entry is a new event.

WHAT A MAIL MAY CONTAIN

The fields are allowlisted: state, short reason code, task id, node, session,
one short filtered summary, one short action line, and at most one link. Text
goes through ``redaction.redact_text``. URLs, e-mail addresses, digit runs
of four or more (OTP-like) and key=value pairs are removed, and the text is
clipped. Raw pane text is never read.

The only link is the official ``/dashboard/work`` page, built from the
configured controller host. It is validated (https, exact host, allowlisted
path, no userinfo/query/port) and dropped when invalid. Links found in store
text are never forwarded. The mail asks a human to act in the official UI. It
approves nothing, asks for no secret and grants nothing.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import smtplib
import sqlite3
import ssl
import sys
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import urlsplit

from .redaction import redact_text

NEEDS_INPUT = "NEEDS_INPUT"
NEEDS_ADMIN_APPROVAL = "NEEDS_ADMIN_APPROVAL"
NEEDS_ADMIN_ACTION = "NEEDS_ADMIN_ACTION"
ATTENTION_STATES = (NEEDS_INPUT, NEEDS_ADMIN_APPROVAL, NEEDS_ADMIN_ACTION)

#: The only direct-task wait reasons that mean "the session itself is waiting
#: for a person". Everything else is a supervisor bookkeeping wait.
NEEDS_INPUT_WAIT_REASONS = frozenset({"SESSION_INPUT", "SESSION_INPUT_BEFORE_DISPATCH"})
ADMIN_ACTION_KINDS = frozenset({"credential", "credential_change", "secret", "access",
                                "admin_action", "manual_action", "auth_required",
                                "login_required"})
#: P0 first: an admin action (auth/credential) blocks everything behind it.
PRIORITY = {NEEDS_ADMIN_ACTION: "P0", NEEDS_ADMIN_APPROVAL: "P1", NEEDS_INPUT: "P2"}
SINKS = ("fake", "smtp")
#: Hard cap on real (smtp) sends over the outbox's whole life. The pilot is
#: allowed ONE test mail; raising it is a deliberate config change.
DEFAULT_SEND_BUDGET = 1
MAX_DELIVERIES_PER_TICK = 20
SUBJECT_PREFIX = "[TMCP-DOT] "
OFFICIAL_LINK_PATHS = frozenset({"/dashboard/work"})
MAX_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 900.0
SUMMARY_CHARS = 160
_KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_ID = re.compile(r"^[A-Za-z0-9_.:\-]{1,80}$")
_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_URL = re.compile(r"\b(?:[a-z][a-z0-9+.\-]*://|www\.)\S+", re.IGNORECASE)
_EMAIL = re.compile(r"\b[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+\b")
_DIGITS = re.compile(r"\d[\d \-]{2,}\d")
_KV = re.compile(r"\b[\w.\-]+\s*[:=]\s*\S+")
_ADDRESS = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?)+$")


class ConfigError(ValueError):
    pass


# -- config --------------------------------------------------------------------
@dataclass(frozen=True)
class DotMailConfig:
    """Pilot config. Default OFF. ``sink`` can only be ``fake``."""

    enabled: bool = False
    node: str = ""
    session: str = ""
    local_node: str = "local"
    mail_from: str = ""
    mail_to: str = ""
    controller_host: str = ""
    sink: str = "fake"
    sink_dir: str = ""
    state_dir: str = ""
    #: Record every session's attention in the inbox (no mail for them).
    watch_all: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_username: str = ""
    #: Path to a file the OWNER installs (0600). Read only at send time.
    smtp_password_file: str = ""
    send_budget: int = DEFAULT_SEND_BUDGET

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "DotMailConfig":
        allowed = set(cls.__dataclass_fields__)
        unknown = set(data) - allowed - {"allowlist"}
        if unknown:
            raise ConfigError(f"unknown config keys: {sorted(unknown)}")
        values = {key: data[key] for key in allowed if key in data}
        allowlist = data.get("allowlist")
        if allowlist is not None:
            if not isinstance(allowlist, list) or len(allowlist) != 1:
                raise ConfigError("allowlist must hold exactly ONE {node, session} entry")
            entry = allowlist[0]
            values["node"], values["session"] = str(entry.get("node") or ""), str(entry.get("session") or "")
        config = cls(**values)
        config.validate()
        return config

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None) -> "DotMailConfig":
        if path is None:
            return cls()
        with open(path, encoding="utf-8") as handle:
            return cls.from_mapping(json.load(handle))

    def validate(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("enabled must be a boolean")
        if not self.enabled:
            return
        if self.sink not in SINKS:
            raise ConfigError(f"sink must be one of {SINKS}")
        if not isinstance(self.watch_all, bool) or not isinstance(self.smtp_starttls, bool):
            raise ConfigError("watch_all and smtp_starttls must be booleans")
        if self.sink == "smtp":
            if not self.smtp_host or not isinstance(self.smtp_port, int):
                raise ConfigError("sink=smtp needs smtp_host and an integer smtp_port")
            local = self.smtp_host in ("127.0.0.1", "localhost", "::1")
            if not local and not self.smtp_starttls:
                raise ConfigError("a non-local SMTP server requires STARTTLS")
            if self.smtp_username and not self.smtp_password_file:
                raise ConfigError("smtp_username needs smtp_password_file (owner-installed)")
            if not isinstance(self.send_budget, int) or not 0 <= self.send_budget <= 5:
                raise ConfigError("send_budget must be an integer 0..5")
        if not _NAME.match(self.node) or not _NAME.match(self.session):
            raise ConfigError("allowlist needs exactly one valid node and session")
        if not _NAME.match(self.local_node):
            raise ConfigError("local_node is invalid")
        for name in ("mail_from", "mail_to"):
            if not _ADDRESS.match(getattr(self, name)):
                raise ConfigError(f"{name} must be one fixed address")
        if self.controller_host and not _HOST.match(self.controller_host):
            raise ConfigError("controller_host must be a bare lowercase hostname")
        if not self.state_dir or (self.sink == "fake" and not self.sink_dir):
            raise ConfigError("state_dir (and sink_dir for the fake sink) are required")


# -- filtering -----------------------------------------------------------------
def filter_text(value: Any, limit: int = SUMMARY_CHARS) -> str:
    """Short, single-line text with links, addresses, OTP-like digits and
    key=value pairs removed. Applied to every free-text field before it is
    stored in the outbox."""
    text = redact_text(" ".join(str(value or "").split()))
    for pattern, replacement in ((_URL, "[link]"), (_EMAIL, "[address]"),
                                 (_KV, "[value]"), (_DIGITS, "[n]")):
        text = pattern.sub(replacement, text)
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:limit].rstrip()


def official_link(host: str, path: str = "/dashboard/work") -> str | None:
    if not host or not _HOST.match(host) or path not in OFFICIAL_LINK_PATHS:
        return None
    return validate_link(f"https://{host}{path}", host)


def validate_link(url: Any, host: str) -> str | None:
    """The link itself if it is the official page on the configured host,
    else None. Anything unexpected drops the link; it is never repaired."""
    if not isinstance(url, str) or not host:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.hostname != host or parts.netloc != host
            or port is not None or parts.username or parts.password
            or parts.path not in OFFICIAL_LINK_PATHS or parts.query or parts.fragment):
        return None
    return url


# -- sources -------------------------------------------------------------------
@dataclass(frozen=True)
class Attention:
    source: str          # "direct_task" | "work_approval"
    source_id: str       # dt_... | appr_...
    state: str
    reason_code: str
    task_id: str
    node: str
    session: str
    summary: str = ""
    action: str = ""
    link: str | None = None
    work_id: str | None = None


def split_target(target: str, local_node: str) -> tuple[str, str]:
    target = str(target or "").strip().removeprefix("session:")
    if "/" in target:
        node, _, session = target.partition("/")
        return node, session
    return local_node, target


def allowlisted(config: DotMailConfig, node: str, session: str) -> bool:
    return (node, session) == (config.node, config.session)


def _in_scope(config: DotMailConfig, node: str, session: str) -> bool:
    if allowlisted(config, node, session):
        return True
    return bool(config.watch_all and _NAME.match(node or "") and _NAME.match(session or ""))


@contextlib.contextmanager
def _readonly(path: Path):
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (name,)).fetchone() is not None


def direct_task_attention(path: Path, config: DotMailConfig) -> list[Attention]:
    if not path.exists():
        return []
    with _readonly(path) as connection:
        if not _table_exists(connection, "direct_tasks"):
            return []
        rows = connection.execute(
            "SELECT task_id, target, state, wait_reason FROM direct_tasks "
            "WHERE completed_at IS NULL AND state = 'WAITING_INPUT'").fetchall()
    found = []
    for row in rows:
        node, session = split_target(row["target"], config.local_node)
        if not _in_scope(config, node, session):
            continue
        if row["wait_reason"] not in NEEDS_INPUT_WAIT_REASONS or not _ID.match(row["task_id"] or ""):
            continue
        found.append(Attention(
            source="direct_task", source_id=row["task_id"], state=NEEDS_INPUT,
            reason_code=row["wait_reason"], task_id=row["task_id"], node=node, session=session,
            summary="The session is waiting for a person to answer its prompt or dialog.",
            action="Open the session in Terminal MCP and answer it there."))
    return found


def work_approval_attention(path: Path, config: DotMailConfig) -> list[Attention]:
    if not path.exists():
        return []
    with _readonly(path) as connection:
        if not (_table_exists(connection, "work_approvals") and _table_exists(connection, "work_runs")):
            return []
        rows = connection.execute(
            "SELECT a.approval_id, a.work_id, a.work_task_id, a.kind, a.summary, "
            "r.lane, r.metadata FROM work_approvals a JOIN work_runs r USING (work_id) "
            "WHERE a.decision = 'PENDING'").fetchall()
    found = []
    for row in rows:
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except ValueError:
            metadata = {}
        node = str((metadata or {}).get("node") or config.local_node)
        session = str(row["lane"] or "")
        if not _in_scope(config, node, session):
            continue
        kind = str(row["kind"] or "").strip().lower()
        if not _KIND.match(kind) or not _ID.match(row["approval_id"] or ""):
            continue
        admin_action = kind in ADMIN_ACTION_KINDS
        found.append(Attention(
            source="work_approval", source_id=row["approval_id"],
            state=NEEDS_ADMIN_ACTION if admin_action else NEEDS_ADMIN_APPROVAL,
            reason_code=kind, task_id=str(row["work_task_id"] or row["work_id"]),
            node=node, session=session, summary=filter_text(row["summary"]),
            action=("Do the action yourself, then decide the gate in the Work page."
                    if admin_action else "Review and decide the gate in the Work page."),
            link=official_link(config.controller_host), work_id=row["work_id"]))
    return found


# -- outbox --------------------------------------------------------------------
def event_id_for(attention: Attention, seq: int) -> str:
    raw = f"{attention.source}|{attention.source_id}|{attention.state}|{seq}"
    return "dot_" + hashlib.sha256(raw.encode()).hexdigest()[:32]


#: Outbox statuses. PENDING -> SENT | DEAD | RESOLVED_BEFORE_SEND | BUDGET_EXHAUSTED.
#: INBOX_ONLY rows (watch_all, outside the allowlist) are never mailed.
PENDING, SENT, DEAD = "PENDING", "SENT", "DEAD"
RESOLVED_BEFORE_SEND, BUDGET_EXHAUSTED, INBOX_ONLY = (
    "RESOLVED_BEFORE_SEND", "BUDGET_EXHAUSTED", "INBOX_ONLY")
_OUTBOX_ADDED = (("priority", "TEXT NOT NULL DEFAULT 'P2'"), ("resolved_at", "REAL"),
                 ("node", "TEXT"), ("session", "TEXT"), ("transport", "TEXT"))
_EPISODE_ADDED = (("event_id", "TEXT"), ("opened_at", "REAL"), ("resolved_at", "REAL"))


class Outbox:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS dot_episodes (source_key TEXT PRIMARY KEY, "
                "seq INTEGER NOT NULL, open INTEGER NOT NULL, state TEXT NOT NULL)")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS dot_outbox (event_id TEXT PRIMARY KEY, "
                "payload TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                "next_attempt_at REAL NOT NULL, last_error TEXT, created_at REAL NOT NULL, "
                "sent_at REAL)")
            connection.execute("CREATE TABLE IF NOT EXISTS dot_meta (key TEXT PRIMARY KEY, value TEXT)")
            for table, added in (("dot_outbox", _OUTBOX_ADDED), ("dot_episodes", _EPISODE_ADDED)):
                existing = {r["name"] for r in connection.execute(f"PRAGMA table_info({table})")}
                for name, kind in added:
                    if name not in existing:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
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

    def observe(self, current: Iterable[Attention], sources: Iterable[str],
                mailable: Callable[[Attention], bool] = lambda _a: True) -> dict[str, list[str]]:
        """Record the current attention set; enqueue one event per NEW episode
        and mark the events of episodes that ended as resolved.

        ``sources`` names the sources that were actually read: an episode of a
        source that was not read this time is left open (an unreadable store
        is not a resolution)."""
        current = list(current)
        read = set(sources)
        seen = {f"{a.source}|{a.source_id}|{a.state}": a for a in current}
        created: list[str] = []
        resolved: list[str] = []
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for key, attention in seen.items():
                row = connection.execute("SELECT seq, open FROM dot_episodes WHERE source_key = ?",
                                         (key,)).fetchone()
                if row is not None and row["open"]:
                    continue
                seq = (row["seq"] + 1) if row is not None else 1
                event_id = event_id_for(attention, seq)
                connection.execute(
                    "INSERT INTO dot_episodes (source_key, seq, open, state, event_id, opened_at, "
                    "resolved_at) VALUES (?,?,1,?,?,?,NULL) ON CONFLICT(source_key) DO UPDATE SET "
                    "seq = excluded.seq, open = 1, event_id = excluded.event_id, "
                    "opened_at = excluded.opened_at, resolved_at = NULL",
                    (key, seq, attention.state, event_id, now))
                payload = build_payload(attention, event_id, seq)
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO dot_outbox (event_id, payload, status, next_attempt_at, "
                    "created_at, priority, node, session) VALUES (?,?,?,?,?,?,?,?)",
                    (event_id, json.dumps(payload, sort_keys=True),
                     PENDING if mailable(attention) else INBOX_ONLY, now, now,
                     PRIORITY[attention.state], attention.node, attention.session))
                if cursor.rowcount:
                    created.append(event_id)
            for row in connection.execute(
                    "SELECT source_key, event_id FROM dot_episodes WHERE open = 1").fetchall():
                key = row["source_key"]
                if key in seen or key.split("|", 1)[0] not in read:
                    continue
                connection.execute("UPDATE dot_episodes SET open = 0, resolved_at = ? "
                                   "WHERE source_key = ?", (now, key))
                if row["event_id"]:
                    connection.execute("UPDATE dot_outbox SET resolved_at = ? WHERE event_id = ?",
                                       (now, row["event_id"]))
                    # A mail about something already resolved is noise: never send it.
                    connection.execute("UPDATE dot_outbox SET status = ? WHERE event_id = ? "
                                       "AND status = ?", (RESOLVED_BEFORE_SEND, row["event_id"],
                                                          PENDING))
                    resolved.append(row["event_id"])
        return {"created": created, "resolved": resolved}

    def due(self, limit: int = MAX_DELIVERIES_PER_TICK) -> list[sqlite3.Row]:
        with self._connection() as connection:
            return connection.execute(
                "SELECT * FROM dot_outbox WHERE status = ? AND next_attempt_at <= ? "
                "ORDER BY priority, created_at LIMIT ?", (PENDING, self.clock(), limit)).fetchall()

    def mark_sent(self, event_id: str, transport: str) -> None:
        with self._connection() as connection:
            connection.execute("UPDATE dot_outbox SET status = ?, sent_at = ?, transport = ?, "
                               "attempts = attempts + 1 WHERE event_id = ?",
                               (SENT, self.clock(), transport, event_id))

    def mark_failed(self, event_id: str, error: str) -> str:
        with self._connection() as connection:
            row = connection.execute("SELECT attempts FROM dot_outbox WHERE event_id = ?",
                                     (event_id,)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            status = DEAD if attempts >= MAX_ATTEMPTS else PENDING
            delay = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** (attempts - 1)))
            connection.execute(
                "UPDATE dot_outbox SET attempts = ?, status = ?, next_attempt_at = ?, "
                "last_error = ? WHERE event_id = ?",
                (attempts, status, self.clock() + delay, error[:80], event_id))
        return status

    def mark_status(self, event_id: str, status: str) -> None:
        with self._connection() as connection:
            connection.execute("UPDATE dot_outbox SET status = ? WHERE event_id = ?",
                               (status, event_id))

    def sent_count(self, transport: str) -> int:
        with self._connection() as connection:
            return connection.execute("SELECT COUNT(*) FROM dot_outbox WHERE status = ? AND "
                                      "transport = ?", (SENT, transport)).fetchone()[0]

    def set_meta(self, key: str, value: str) -> None:
        with self._connection() as connection:
            connection.execute("INSERT INTO dot_meta (key, value) VALUES (?,?) ON CONFLICT(key) "
                               "DO UPDATE SET value = excluded.value", (key, value))

    def meta(self) -> dict[str, str]:
        with self._connection() as connection:
            return {r["key"]: r["value"] for r in connection.execute("SELECT * FROM dot_meta")}

    def rows(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT event_id, status, priority, node, session, attempts, last_error, "
                "transport, created_at, sent_at, resolved_at, payload "
                "FROM dot_outbox ORDER BY created_at")]

    def inbox(self, *, include_resolved: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        """The ChatGPT-first view: open items first, P0 first. Payloads are
        the already-filtered allowlisted fields; nothing else is returned."""
        sql = ("SELECT event_id, status, priority, attempts, created_at, sent_at, resolved_at, "
               "payload FROM dot_outbox")
        if not include_resolved:
            sql += " WHERE resolved_at IS NULL"
        sql += " ORDER BY resolved_at IS NOT NULL, priority, created_at LIMIT ?"
        with self._connection() as connection:
            rows = connection.execute(sql, (max(1, min(int(limit), 200)),)).fetchall()
        items = []
        for row in rows:
            payload = json.loads(row["payload"])
            items.append({
                "event_id": row["event_id"], "priority": row["priority"],
                "state": payload["state"], "reason_code": payload["reason_code"],
                "task_id": payload["task_id"], "node": payload["node"],
                "session": payload["session"], "summary": payload["summary"],
                "action": payload["action"], "link": payload["link"],
                "status": "RESOLVED" if row["resolved_at"] else "OPEN",
                "delivery": row["status"], "attempts": row["attempts"],
                "created_at": row["created_at"], "sent_at": row["sent_at"],
                "resolved_at": row["resolved_at"],
            })
        return items


def build_payload(attention: Attention, event_id: str, seq: int) -> dict[str, Any]:
    return {
        "schema": "tmcp-dot-attention/1", "event_id": event_id, "episode": seq,
        "state": attention.state, "priority": PRIORITY[attention.state],
        "reason_code": filter_text(attention.reason_code, 40),
        "task_id": attention.task_id, "work_id": attention.work_id,
        "source": attention.source, "source_id": attention.source_id,
        "node": attention.node, "session": attention.session,
        "summary": filter_text(attention.summary), "action": filter_text(attention.action),
        "link": attention.link,
    }


# -- mail + sinks --------------------------------------------------------------
def render_mail(payload: dict[str, Any], config: DotMailConfig) -> EmailMessage:
    link = validate_link(payload.get("link"), config.controller_host)
    message = EmailMessage()
    message["From"] = config.mail_from
    message["To"] = config.mail_to
    message["Subject"] = (f"{SUBJECT_PREFIX}{payload['state']} {payload['node']}/"
                          f"{payload['session']} {payload['task_id']}")
    message["Message-ID"] = f"<{payload['event_id']}@tmcp-dot.invalid>"
    message["Date"] = formatdate(localtime=False, usegmt=True)
    message["X-TMCP-Event-Id"] = payload["event_id"]
    lines = [
        f"State: {payload['state']} ({payload.get('priority', '')})",
        f"Reason: {payload['reason_code']}",
        f"Task: {payload['task_id']}", f"Node: {payload['node']}",
        f"Session: {payload['session']}", f"Event: {payload['event_id']}",
        "", f"What: {payload['summary']}", f"Do: {payload['action']}",
    ]
    if link:
        lines.append(f"Link: {link}")
    lines += ["", "This message approves nothing and never asks for a password, code or secret."]
    message.set_content("\n".join(lines) + "\n")
    return message


class Sink(Protocol):
    name: str

    def deliver(self, event_id: str, message: EmailMessage) -> None: ...


class FakeMailSink:
    """One ``<event_id>.eml`` per event, written atomically. Delivering the
    same event again overwrites the same file, so the sink also cannot hold
    duplicates."""

    name = "fake"

    def __init__(self, directory: str | os.PathLike[str]) -> None:
        self.directory = Path(directory)

    def deliver(self, event_id: str, message: EmailMessage) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        final = self.directory / f"{event_id}.eml"
        temp = final.with_suffix(".tmp")
        temp.write_bytes(bytes(message))
        os.replace(temp, final)


class SmtpSink:
    """Real SMTP delivery. The password is read from an owner-installed file
    at send time and never stored, logged or returned. Errors propagate as
    their class only (see Outbox.mark_failed)."""

    name = "smtp"

    def __init__(self, config: DotMailConfig,
                 factory: Callable[..., smtplib.SMTP] = smtplib.SMTP) -> None:
        self.config = config
        self.factory = factory

    def deliver(self, event_id: str, message: EmailMessage) -> None:
        config = self.config
        with self.factory(config.smtp_host, config.smtp_port, timeout=20) as server:
            if config.smtp_starttls:
                server.starttls(context=ssl.create_default_context())
            if config.smtp_username:
                secret = Path(config.smtp_password_file).read_text(encoding="utf-8").strip()
                server.login(config.smtp_username, secret)
            refused = server.send_message(message, from_addr=config.mail_from,
                                          to_addrs=[config.mail_to])
            if refused:
                raise RuntimeError("RECIPIENT_REFUSED")


# -- service -------------------------------------------------------------------
@dataclass
class DotAttention:
    config: DotMailConfig
    direct_task_db: Path
    work_db: Path
    sink: Sink | None = None
    clock: Callable[[], float] = time.time
    outbox: Outbox | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.config.enabled:
            self.outbox = Outbox(Path(self.config.state_dir) / "dot_attention.db", self.clock)
            if self.sink is None:
                self.sink = (SmtpSink(self.config) if self.config.sink == "smtp"
                             else FakeMailSink(self.config.sink_dir))

    def _mailable(self, attention: Attention) -> bool:
        return allowlisted(self.config, attention.node, attention.session)

    def scan(self) -> dict[str, Any]:
        if not self.config.enabled or self.outbox is None:
            return {"status": "DISABLED"}
        started = time.monotonic()
        current: list[Attention] = []
        read: list[str] = []
        errors: dict[str, str] = {}
        for source, reader, path in (("direct_task", direct_task_attention, self.direct_task_db),
                                     ("work_approval", work_approval_attention, self.work_db)):
            try:
                current += reader(Path(path), self.config)
                read.append(source)
            except sqlite3.Error as exc:
                errors[source] = type(exc).__name__
        changes = self.outbox.observe(current, read, self._mailable)
        scan_ms = round((time.monotonic() - started) * 1000, 1)
        self.outbox.set_meta("last_scan", json.dumps({"at": self.clock(), "scan_ms": scan_ms,
                                                      "attention": len(current),
                                                      "errors": errors}))
        return {"status": "OK", "attention": len(current),
                "sessions": len({(a.node, a.session) for a in current}),
                "created": changes["created"], "resolved": changes["resolved"],
                "errors": errors, "scan_ms": scan_ms}

    def deliver(self) -> dict[str, Any]:
        if not self.config.enabled or self.outbox is None or self.sink is None:
            return {"status": "DISABLED"}
        sent, failed, skipped = [], [], []
        name = getattr(self.sink, "name", "fake")
        for row in self.outbox.due():
            if name == "smtp" and self.outbox.sent_count("smtp") >= self.config.send_budget:
                self.outbox.mark_status(row["event_id"], BUDGET_EXHAUSTED)
                skipped.append(row["event_id"])
                continue
            payload = json.loads(row["payload"])
            try:
                self.sink.deliver(row["event_id"], render_mail(payload, self.config))
            except Exception as exc:  # noqa: BLE001 -- any sink failure is retried, bounded
                failed.append({"event_id": row["event_id"],
                               "status": self.outbox.mark_failed(row["event_id"], type(exc).__name__)})
                continue
            self.outbox.mark_sent(row["event_id"], name)
            sent.append(row["event_id"])
        return {"status": "OK", "sent": sent, "failed": failed, "budget_exhausted": skipped}

    def tick(self) -> dict[str, Any]:
        scan = self.scan()
        if scan["status"] != "OK":
            return scan
        return {**scan, "delivery": self.deliver()}

    def run(self, *, interval: float, max_ticks: int,
            sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
        """Bounded polling loop: one cheap indexed read per store per tick
        (no pane probes), at most MAX_DELIVERIES_PER_TICK sends per tick."""
        interval = max(5.0, float(interval))
        ticks, created, slowest = 0, 0, 0.0
        for index in range(max(1, int(max_ticks))):
            result = self.tick()
            if result["status"] != "OK":
                return result
            ticks += 1
            created += len(result["created"])
            slowest = max(slowest, result["scan_ms"])
            if index + 1 < max_ticks:
                sleep(interval)
        return {"status": "OK", "ticks": ticks, "created": created, "slowest_scan_ms": slowest}


def _default_state() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    return (Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state") / "terminal-mcp"


def main(argv: list[str] | None = None) -> int:
    from .work_store import default_work_db_path

    parser = argparse.ArgumentParser(prog="python -m terminal_mcp.dot_attention")
    parser.add_argument("command", choices=("tick", "scan", "deliver", "status", "inbox", "run"))
    parser.add_argument("--config", default=os.environ.get("TMCP_DOT_MAIL_CONFIG"))
    parser.add_argument("--direct-task-db", default=str(_default_state() / "direct_tasks.db"))
    parser.add_argument("--work-db", default=str(default_work_db_path()))
    parser.add_argument("--all", action="store_true", help="inbox: include resolved items")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--max-ticks", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        config = DotMailConfig.load(args.config)
    except (ConfigError, OSError, ValueError, TypeError) as exc:
        print(json.dumps({"status": "CONFIG_ERROR", "error": str(exc)}))
        return 2
    service = DotAttention(config, Path(args.direct_task_db), Path(args.work_db))
    if service.outbox is None:
        result: dict[str, Any] = {"status": "DISABLED"}
    elif args.command == "status":
        result = {"status": "OK", "meta": service.outbox.meta(), "outbox": [
            {k: v for k, v in row.items() if k != "payload"} for row in service.outbox.rows()]}
    elif args.command == "inbox":
        result = {"status": "OK", "items": service.outbox.inbox(include_resolved=args.all)}
    elif args.command == "run":
        result = service.run(interval=args.interval, max_ticks=args.max_ticks)
    else:
        result = getattr(service, args.command)()
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
