"""Scoped, expiring, single-use confirmation for deleting one session.

Why this exists (dt_ac359a071f6e4b99, 2026-12-03): `confirm=true` used to be a
bare boolean. It said "yes, delete" without saying WHAT the caller saw. A
caller that looked at a session, waited, and then confirmed could kill a
different tmux instance that had since been recreated under the same name,
or one that had started a tool command in the meantime.

A confirmation is now a token the OWNING node issues on the request step,
after every lifecycle check has passed, and that only that node redeems. It is
bound to:

* node_id  -- issued and redeemed by the same node's TerminalService, so a
  token from one node is unknown on every other;
* session  -- the bare tmux session name;
* identity -- `session_id@created_epoch` (session_registry.instance_identity),
  the exact tmux instance; a recreated session is a new identity;
* actor    -- who asked (MCP, a dashboard identity);
* expiry   -- TTL_SECONDS after issue.

Redeeming consumes the token whether or not the delete then succeeds: any
refusal on the confirm step requires a fresh request, so a token can never be
kept around and replayed once a blocker clears. Tokens live in process
memory: a restart forgets them, which is a refusal (CONFIRMATION_INVALID),
never an unscoped delete. Only a SHA-256 fingerprint is ever written to audit
or receipts.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

TTL_SECONDS = 300.0
MAX_OUTSTANDING = 256
TOKEN_PREFIX = "dcf_"

SHELL_NAMES = frozenset({"bash", "sh", "zsh", "dash", "fish", "ksh", "mksh", "tcsh", "csh",
                         "pwsh", "powershell", "nu", "elvish", "xonsh"})


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@dataclass(frozen=True)
class _Pending:
    node_id: str
    session: str
    identity: str | None
    actor: str | None
    issued_at: float
    expires_at: float


class DeleteConfirmationStore:
    """In-memory, thread-safe. One per TerminalService (= per node)."""

    def __init__(self, *, ttl_seconds: float = TTL_SECONDS, clock=time.time) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    def _purge(self, now: float) -> None:
        for key in [k for k, p in self._pending.items() if p.expires_at <= now]:
            del self._pending[key]

    def issue(self, *, node_id: str, session: str, identity: str | None,
              actor: str | None) -> dict[str, Any]:
        now = self._clock()
        token = TOKEN_PREFIX + secrets.token_urlsafe(24)
        pending = _Pending(node_id, session, identity, actor, now, now + self._ttl)
        with self._lock:
            self._purge(now)
            # A caller re-requesting the same scope replaces its older token:
            # only the latest challenge for (node, session, actor) is live.
            for key in [k for k, p in self._pending.items()
                        if (p.node_id, p.session, p.actor) == (node_id, session, actor)]:
                del self._pending[key]
            if len(self._pending) >= MAX_OUTSTANDING:
                oldest = min(self._pending, key=lambda k: self._pending[k].issued_at)
                del self._pending[oldest]
            self._pending[token] = pending
        return {"confirm_token": token, "fingerprint": fingerprint(token), "node_id": node_id,
                "session": session, "identity": identity, "issued_at": _iso(now),
                "expires_at": _iso(pending.expires_at), "ttl_seconds": int(self._ttl),
                "single_use": True}

    def redeem(self, token: Any, *, node_id: str, session: str, actor: str | None) -> tuple[str | None, dict[str, Any]]:
        """Consume `token`. Returns (error_code_or_None, scope). The caller
        must still compare scope["identity"] with the live instance."""
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            return "CONFIRMATION_INVALID", {}
        now = self._clock()
        with self._lock:
            pending = self._pending.pop(token, None)
            self._purge(now)
        scope = {"fingerprint": fingerprint(token)}
        if pending is None:
            return "CONFIRMATION_INVALID", scope
        scope.update(node_id=pending.node_id, session=pending.session, identity=pending.identity,
                     issued_at=_iso(pending.issued_at), expires_at=_iso(pending.expires_at),
                     redeemed_at=_iso(now))
        if pending.expires_at <= now:
            return "CONFIRMATION_EXPIRED", scope
        if pending.node_id != node_id:
            return "CONFIRMATION_NODE_MISMATCH", scope
        if pending.session != session:
            return "CONFIRMATION_SESSION_MISMATCH", scope
        if pending.actor != actor:
            return "CONFIRMATION_ACTOR_MISMATCH", scope
        return None, scope


def _process_table() -> list[tuple[int, int, str, str]] | None:
    """(pid, ppid, stat, command basename) for every process, or None when
    the table cannot be read. `ps -A -o` is POSIX: Linux and macOS alike."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "stat=", "-o", "comm="],
                             capture_output=True, text=True, timeout=5, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        name = os.path.basename(parts[3].strip()).lstrip("-").lower()
        rows.append((pid, ppid, parts[2], name))
    return rows


def active_child_processes(pane_pid: int, pane_command: str | None, *,
                           table: list[tuple[int, int, str, str]] | None = None) -> list[dict[str, Any]] | None:
    """Descendants of the pane process that mean work is still running.

    * Pane runs a shell: ANY live descendant is a foreground or background
      job of that shell.
    * Pane runs an agent (codex, claude, ...): its own helpers (MCP servers,
      codex-code-mode-host) are fine; a shell under it, and anything under
      that shell, is a tool command or a background terminal job.

    Returns None when the process table cannot be read: callers treat that
    as a refusal, never as "no children".
    """
    if not pane_pid:
        return None
    rows = table if table is not None else _process_table()
    if rows is None:
        return None
    children: dict[int, list[tuple[int, str, str]]] = {}
    own_name = None
    for pid, ppid, stat, name in rows:
        children.setdefault(ppid, []).append((pid, stat, name))
        if pid == pane_pid:
            own_name = name
    # The pane process's OWN name decides, not tmux's pane_current_command:
    # that is the FOREGROUND process (`sleep` while bash waits on it), which
    # would make a busy shell pane look like an agent pane.
    if own_name is None:
        own_name = os.path.basename(pane_command or "").lstrip("-").lower()
    pane_is_shell = own_name in SHELL_NAMES
    found: list[dict[str, Any]] = []
    stack = [(child, pane_is_shell) for child in children.get(pane_pid, [])]
    seen = {pane_pid}
    while stack:
        (pid, stat, name), under_shell = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        is_shell = name in SHELL_NAMES
        live = not stat.startswith("Z")
        if live and (under_shell or is_shell):
            found.append({"pid": pid, "command": name})
        for child in children.get(pid, []):
            stack.append((child, under_shell or is_shell))
    return found
