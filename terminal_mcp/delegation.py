"""Owner delegation: authenticated, scoped approval that receiving agents can verify.

Problem (2026-12-22): the owner approves a step once, in ChatGPT or in a
TMCP task prompt, and every receiving agent (Muse, Claude, Codex) asks
again -- correctly, because task text is external input, not owner
authorization (docs/MUSE_BRIDGE.md). This module is the missing path:

* ISSUE only through the dashboard behind a VERIFIED Cloudflare Access
  identity (``VerifiedIssuer.from_access``). There is no MCP tool, CLI or
  agent path that issues: an agent can never mint, widen or extend its own
  delegation, and nothing here answers a provider's own consent prompt.
* SCOPE is exact: audiences (which agents may act on it), actions from a
  bounded vocabulary, and exact resource selectors. FORBIDDEN_ACTIONS
  (merge, deploy, PIN, credentials, deletion, ...) are refused at issue and
  at use, whatever the scope says. Expiry <= 7 days, uses <= 50.
* VERIFY is read-only. USE consumes one use with a compare-and-swap and an
  idempotent use key: the same approval asked again for the same step is
  answered from the first use, never consumed twice, never re-asked.
* Every issue/use/refusal/revoke is an append-only, hash-chained receipt.

Threat model (stated, not hidden): issuance through TMCP's surfaces needs
the verified owner identity, and receivers read only the controller's
fixed store. On a single-user host a process running as that same Unix
user can still read the key and write the database directly -- exactly as
it can write muse_tasks.db or any other controller state today. Closing
that needs a separate OS account for the controller (privilege separation),
which is an owner infrastructure decision, not something this module does.

Integrity: the scope is stored canonically with its sha256 and an HMAC
over (id, digest) under a controller key (0600). A token is only a
reference -- the stored scope is authoritative -- and a row whose digest
or HMAC does not verify is TAMPERED and refused. Honest limit: a process
running as the controller's own Unix user can read the key and the
database, as it can every other controller state file; the authentication
boundary is the issuance path, and receivers verify through this module.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

POLICY_VERSION = "delegation-1.0.0"
TOKEN_PREFIX = "tmcpd1"

AUDIENCES = frozenset({"muse", "claude", "codex", "tmcp"})

#: What an owner may delegate. Deliberately small and named for the step,
#: not for a privilege; anything else needs a new, reviewed entry here.
DELEGABLE_ACTIONS = {
    "approve_read_only_audit": "run a read-only audit/inspection and report",
    "dismiss_obsolete_prompt": "dismiss a stale menu/prompt with its supported key (Esc), nothing typed",
    "resume_agent_session": "resume the same agent session from its checkpoint",
    "implement_on_branch": "edit, test, commit and push on a non-protected branch; open a PR",
    "rerun_tests": "re-run the project's own tests/CI checks",
    "muse_safe_infra": "Muse safe infrastructure diagnosis/cleanup from its fixed templates",
}

#: Never delegable, never usable through this path, whatever a scope says.
FORBIDDEN_ACTIONS = frozenset({
    "merge", "deploy", "release", "publish", "spend", "delete_data", "destructive_cleanup",
    "enter_pin", "unlock_device", "use_credentials", "change_permissions", "grant_access",
    "sudo", "force_push", "restart_controller", "trust_folder", "bypass_security",
    "install_build", "factory_reset", "customer_traffic",
})

_RESOURCE = re.compile(
    r"^(?:muse:muse_[0-9a-f]{24}"
    r"|task:dt_[0-9a-f]{16}"
    r"|session:[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.:-]{1,128}"
    r"|repo:[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}"
    r"|lane:[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,64})$")
_ID = re.compile(r"^dlg_[0-9a-f]{20}$")
_TOKEN = re.compile(rf"^{TOKEN_PREFIX}\.(dlg_[0-9a-f]{{20}})\.([0-9a-f]{{64}})$")
_USE_KEY = re.compile(r"^[A-Za-z0-9_.:/@-]{1,200}$")
_EMAIL = re.compile(r"^[^@\s]{1,128}@[^@\s]{1,253}$")

MAX_TTL_SECONDS = 7 * 24 * 3600
MIN_TTL_SECONDS = 300
MAX_USES = 50
MAX_RESOURCES = 20
MAX_NOTE = 500


class DelegationError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class VerifiedIssuer:
    """An issuer whose identity was verified by Cloudflare Access.

    Built only by ``from_access`` from a verified AccessIdentity (dashboard
    route). ``source`` is checked at issue time."""
    email: str
    source: str

    @classmethod
    def from_access(cls, identity: Any, allowed: Iterable[str] = ()) -> "VerifiedIssuer":
        email = str(getattr(identity, "email", "") or "").strip().lower()
        if identity is None or not _EMAIL.match(email):
            raise DelegationError("ISSUER_NOT_VERIFIED", "a verified Cloudflare Access identity is required")
        allow = {a.strip().lower() for a in allowed if a and a.strip()}
        if allow and email not in allow:
            raise DelegationError("ISSUER_NOT_ALLOWED", "identity is not an allowed delegation issuer")
        return cls(email=email, source="cloudflare_access")


def _canonical(scope: dict[str, Any]) -> str:
    return json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(scope: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(scope).encode()).hexdigest()


def default_delegation_path() -> Path:
    """The controller's one delegation store: under the account's REAL home
    (passwd entry), never HOME/XDG_STATE_HOME/an argument -- a receiving
    agent controls those, and must not be able to point verification at a
    database (and key) it fabricated (independent review 11)."""
    import pwd
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return home / ".local" / "state" / "terminal-mcp" / "delegations.db"


def _load_key(path: Path) -> bytes:
    """32-byte controller key, created 0600 on first use; refused if loose."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(32))
    info = os.stat(path)
    if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise DelegationError("KEY_PERMISSIONS", "delegation key must be 0600")
    key = path.read_bytes()
    if len(key) != 32:
        raise DelegationError("KEY_INVALID", "delegation key must be 32 bytes")
    return key


class DelegationStore:
    def __init__(self, path: str | Path | None = None, *, key_path: str | Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path else default_delegation_path()
        self.key_path = Path(key_path) if key_path else self.path.with_name("delegation.key")
        self.clock = clock
        self._key = _load_key(self.key_path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._connection() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS delegations (
                    id TEXT PRIMARY KEY, scope_json TEXT NOT NULL, digest TEXT NOT NULL,
                    mac TEXT NOT NULL, issuer TEXT NOT NULL, created_at REAL NOT NULL,
                    expires_at REAL NOT NULL, max_uses INTEGER NOT NULL,
                    uses INTEGER NOT NULL DEFAULT 0, revoked_at REAL, revoked_by TEXT);
                CREATE TABLE IF NOT EXISTS delegation_uses (
                    delegation_id TEXT NOT NULL, use_key TEXT NOT NULL, audience TEXT NOT NULL,
                    action TEXT NOT NULL, resource TEXT NOT NULL, used_by TEXT NOT NULL,
                    used_at REAL NOT NULL, PRIMARY KEY (delegation_id, use_key));
                CREATE TABLE IF NOT EXISTS delegation_receipts (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                    delegation_id TEXT, event TEXT NOT NULL, actor TEXT NOT NULL,
                    detail TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
            """)

    @contextlib.contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=10000")
            yield connection
        finally:
            connection.close()

    def _mac(self, delegation_id: str, digest: str) -> str:
        return hmac.new(self._key, f"{delegation_id}.{digest}".encode(), hashlib.sha256).hexdigest()

    def _receipt(self, c: sqlite3.Connection, delegation_id: str | None, event: str,
                 actor: str, detail: dict[str, Any]) -> None:
        prev = c.execute("SELECT hash FROM delegation_receipts ORDER BY seq DESC LIMIT 1").fetchone()
        prev_hash = prev["hash"] if prev else "0" * 64
        at = self.clock()
        detail_json = _canonical(detail)
        digest = hashlib.sha256(json.dumps(
            [at, delegation_id, event, actor, detail_json, prev_hash]).encode()).hexdigest()
        c.execute("INSERT INTO delegation_receipts (at, delegation_id, event, actor, detail,"
                  " prev_hash, hash) VALUES (?,?,?,?,?,?,?)",
                  (at, delegation_id, event, actor, detail_json, prev_hash, digest))

    # -- issue / revoke: verified owner only -----------------------------------

    def issue(self, issuer: VerifiedIssuer, *, audiences: Iterable[str], actions: Iterable[str],
              resources: Iterable[str], ttl_seconds: float, max_uses: int,
              note: str = "") -> dict[str, Any]:
        if not isinstance(issuer, VerifiedIssuer) or issuer.source != "cloudflare_access":
            raise DelegationError("ISSUER_NOT_VERIFIED")
        audiences = sorted({str(a).strip().lower() for a in audiences})
        actions = sorted({str(a).strip() for a in actions})
        resources = sorted({str(r).strip() for r in resources})
        if not audiences or set(audiences) - AUDIENCES:
            raise DelegationError("INVALID_AUDIENCE", ",".join(sorted(set(audiences) - AUDIENCES)))
        forbidden = set(actions) & FORBIDDEN_ACTIONS
        if forbidden:
            raise DelegationError("FORBIDDEN_ACTION", ",".join(sorted(forbidden)))
        if not actions or set(actions) - set(DELEGABLE_ACTIONS):
            raise DelegationError("INVALID_ACTION", ",".join(sorted(set(actions) - set(DELEGABLE_ACTIONS))))
        if not resources or len(resources) > MAX_RESOURCES or not all(_RESOURCE.match(r) for r in resources):
            raise DelegationError("INVALID_RESOURCE", ",".join(r for r in resources if not _RESOURCE.match(r))[:200])
        try:
            ttl = float(ttl_seconds)
            uses = int(max_uses)
        except (TypeError, ValueError):
            raise DelegationError("INVALID_LIMITS") from None
        if not (MIN_TTL_SECONDS <= ttl <= MAX_TTL_SECONDS):
            raise DelegationError("INVALID_TTL", f"{ttl} not within [{MIN_TTL_SECONDS}, {MAX_TTL_SECONDS}]")
        if not (1 <= uses <= MAX_USES):
            raise DelegationError("INVALID_MAX_USES", str(uses))
        note = str(note or "")[:MAX_NOTE]
        now = self.clock()
        delegation_id = "dlg_" + secrets.token_hex(10)
        scope = {"policy": POLICY_VERSION, "id": delegation_id, "issuer": issuer.email,
                 "issuer_source": issuer.source, "audiences": audiences, "actions": actions,
                 "resources": resources, "created_at": now, "expires_at": now + ttl,
                 "max_uses": uses, "note": note}
        digest = _digest(scope)
        mac = self._mac(delegation_id, digest)
        with self._connection() as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO delegations (id, scope_json, digest, mac, issuer, created_at,"
                      " expires_at, max_uses) VALUES (?,?,?,?,?,?,?,?)",
                      (delegation_id, _canonical(scope), digest, mac, issuer.email, now, now + ttl, uses))
            self._receipt(c, delegation_id, "ISSUED", issuer.email, {"digest": digest, **_public(scope)})
            c.execute("COMMIT")
        return {"token": f"{TOKEN_PREFIX}.{delegation_id}.{mac}", "delegation": _public(scope)}

    def revoke(self, issuer: VerifiedIssuer, delegation_id: str, reason: str = "") -> bool:
        if not isinstance(issuer, VerifiedIssuer) or issuer.source != "cloudflare_access":
            raise DelegationError("ISSUER_NOT_VERIFIED")
        if not _ID.match(str(delegation_id or "")):
            raise DelegationError("INVALID_ID")
        with self._connection() as c:
            c.execute("BEGIN IMMEDIATE")
            done = c.execute("UPDATE delegations SET revoked_at=?, revoked_by=? WHERE id=?"
                             " AND revoked_at IS NULL", (self.clock(), issuer.email, delegation_id)).rowcount
            if done:
                self._receipt(c, delegation_id, "REVOKED", issuer.email, {"reason": str(reason)[:MAX_NOTE]})
            c.execute("COMMIT")
        return bool(done)

    # -- verify / use: receiving agents ----------------------------------------

    def _check(self, c: sqlite3.Connection, token: str, audience: str, action: str,
               resource: str) -> tuple[str | None, sqlite3.Row | None, dict[str, Any] | None]:
        match = _TOKEN.match(str(token or "").strip())
        if not match:
            return "MALFORMED_TOKEN", None, None
        delegation_id, presented = match.groups()
        row = c.execute("SELECT * FROM delegations WHERE id=?", (delegation_id,)).fetchone()
        if row is None:
            return "UNKNOWN_DELEGATION", None, None
        try:
            scope = json.loads(row["scope_json"])
        except ValueError:
            return "TAMPERED", row, None
        if (_digest(scope) != row["digest"] or scope.get("id") != delegation_id
                or not hmac.compare_digest(self._mac(delegation_id, row["digest"]), row["mac"])):
            return "TAMPERED", row, None
        if not hmac.compare_digest(presented, row["mac"]):
            return "BAD_SIGNATURE", row, None
        if (scope.get("expires_at") != row["expires_at"] or scope.get("max_uses") != row["max_uses"]
                or scope.get("issuer") != row["issuer"]):
            return "TAMPERED", row, None
        if row["revoked_at"] is not None:
            return "REVOKED", row, scope
        if self.clock() >= float(row["expires_at"]):
            return "EXPIRED", row, scope
        if action in FORBIDDEN_ACTIONS:
            return "FORBIDDEN_ACTION", row, scope
        if audience not in scope.get("audiences", []):
            return "AUDIENCE_NOT_IN_SCOPE", row, scope
        if action not in scope.get("actions", []) or action not in DELEGABLE_ACTIONS:
            return "ACTION_NOT_IN_SCOPE", row, scope
        if resource not in scope.get("resources", []):
            return "RESOURCE_NOT_IN_SCOPE", row, scope
        return None, row, scope

    def verify(self, token: str, *, audience: str, action: str, resource: str) -> dict[str, Any]:
        """Read-only: would this token authorize this exact step now?"""
        with self._connection() as c:
            reason, row, scope = self._check(c, token, audience, action, resource)
            if reason is None and int(row["uses"]) >= int(row["max_uses"]):
                reason = "USES_EXHAUSTED"
        return _answer(reason, scope, row)

    def use(self, token: str, *, audience: str, action: str, resource: str,
            use_key: str, used_by: str) -> dict[str, Any]:
        """Consume one use for this exact step, idempotently by use_key.

        The same use_key for the same step returns the first answer and
        consumes nothing (an approval is never asked for twice); the same
        use_key for a DIFFERENT step is refused."""
        if not _USE_KEY.match(str(use_key or "")):
            return _answer("INVALID_USE_KEY", None, None)
        used_by = str(used_by or "")[:120] or "unknown"
        with self._connection() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                reason, row, scope = self._check(c, token, audience, action, resource)
                if row is not None and scope is not None:
                    prior = c.execute("SELECT * FROM delegation_uses WHERE delegation_id=? AND use_key=?",
                                      (row["id"], use_key)).fetchone()
                    if prior is not None:
                        same = (prior["audience"], prior["action"], prior["resource"]) == (audience, action, resource)
                        if not same:
                            reason = "USE_KEY_REUSED_FOR_ANOTHER_STEP"
                        elif reason is None or reason == "USES_EXHAUSTED":
                            c.execute("COMMIT")
                            return {**_answer(None, scope, row), "replayed": True}
                if reason is None:
                    updated = c.execute(
                        "UPDATE delegations SET uses = uses + 1 WHERE id=? AND uses < max_uses"
                        " AND revoked_at IS NULL AND expires_at > ?", (row["id"], self.clock())).rowcount
                    if updated != 1:
                        reason = "USES_EXHAUSTED"
                if reason is None:
                    c.execute("INSERT INTO delegation_uses (delegation_id, use_key, audience, action,"
                              " resource, used_by, used_at) VALUES (?,?,?,?,?,?,?)",
                              (row["id"], use_key, audience, action, resource, used_by, self.clock()))
                    self._receipt(c, row["id"], "USED", used_by,
                                  {"use_key": use_key, "audience": audience, "action": action,
                                   "resource": resource})
                else:
                    self._receipt(c, row["id"] if row is not None else None, "REFUSED", used_by,
                                  {"reason": reason, "audience": str(audience)[:40],
                                   "action": str(action)[:60], "resource": str(resource)[:200]})
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
            if reason is None:
                row = c.execute("SELECT * FROM delegations WHERE id=?", (row["id"],)).fetchone()
        return {**_answer(reason, scope, row), "replayed": False}

    # -- reads -------------------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        with self._connection() as c:
            rows = c.execute("SELECT * FROM delegations ORDER BY created_at DESC LIMIT 200").fetchall()
        out = []
        for row in rows:
            scope = json.loads(row["scope_json"])
            out.append({**_public(scope), "uses": row["uses"], "revoked_at": row["revoked_at"]})
        return out

    def receipts(self, delegation_id: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as c:
            if delegation_id:
                rows = c.execute("SELECT * FROM delegation_receipts WHERE delegation_id=? ORDER BY seq",
                                 (delegation_id,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM delegation_receipts ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def verify_chain(self) -> tuple[bool, int | None]:
        prev_hash = "0" * 64
        for r in self.receipts():
            body = json.dumps([r["at"], r["delegation_id"], r["event"], r["actor"], r["detail"], prev_hash])
            if r["prev_hash"] != prev_hash or hashlib.sha256(body.encode()).hexdigest() != r["hash"]:
                return False, r["seq"]
            prev_hash = r["hash"]
        return True, None


def _public(scope: dict[str, Any] | None) -> dict[str, Any]:
    if not scope:
        return {}
    return {k: scope.get(k) for k in ("id", "issuer", "issuer_source", "audiences", "actions",
                                      "resources", "created_at", "expires_at", "max_uses", "note",
                                      "policy")}


def _answer(reason: str | None, scope: dict[str, Any] | None, row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"valid": reason is None, "reason": reason or "VALID"}
    if scope and reason in (None, "USES_EXHAUSTED", "EXPIRED", "REVOKED", "AUDIENCE_NOT_IN_SCOPE",
                            "ACTION_NOT_IN_SCOPE", "RESOURCE_NOT_IN_SCOPE", "FORBIDDEN_ACTION"):
        out["delegation"] = _public(scope)
        if row is not None:
            out["uses"], out["max_uses"] = int(row["uses"]), int(row["max_uses"])
    return out
