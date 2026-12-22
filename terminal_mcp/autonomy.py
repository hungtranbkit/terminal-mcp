"""Autonomous Execution VNext -- deterministic blocker policy for supervised tasks.

THE FAILURE THIS EXISTS FOR

A supervised direct task has exactly one way to say "not now": a terminal
state. Observed in the registry on 2026-12-22:

* a task whose agent was still working went FAILED because the controller
  could not reach its node for 30 minutes (``NODE_UNREACHABLE``);
* a task went BLOCKED because a node was under the 20 GiB disk floor -- an
  infra condition, reported to the owner as if it needed a decision;
* an agent that hit its usage limit went BLOCKED and had to be re-supervised
  by hand, re-sending the whole prompt after the reset;
* an agent waiting on CI or on another task has no way to wait except to end
  its turn and be prodded by continuation prompts, each one a paid turn that
  only re-checks the same thing.

All of these collapse "something will clear this" into "a human must decide",
or the reverse. This module separates them.

WHAT IT DECIDES (pure functions, no I/O)

``classify_blocker`` maps one observed signal to exactly one ``Blocker``:

* ``OWNER_BLOCKED``      -- only a human can clear it (security/PIN/credential,
                            an explicit decision, or anything not recognised:
                            UNKNOWN fails closed to the owner);
* ``RECOVERING``         -- an infra condition a bounded script/Muse action may
                            clear (node unreachable, SSH transport, disk low,
                            stale registry);
* ``WAITING_DEPENDENCY`` -- something else must finish first (usage reset,
                            CI, another task, a Muse job, a lease holder).

Rules are an ordered table; the first match wins and its id is recorded, so
every classification is reproducible and explainable. Security rules are
FIRST: a signal that mentions a PIN, a credential or a permission change is
owner-only even if it also looks like an outage.

WHAT IT NEVER DOES

* It never widens authority. A ``RecoveryScope`` is fixed when the task
  starts (sha256 digest, expiry, revocable, never widened); every action is
  checked against it AND against ``FORBIDDEN_ACTIONS``, which no scope can
  contain (PIN entry, credentials, permission/grant changes, sudo, deploy,
  merge, controller restart, destructive cleanup).
* It never lets agent text reach Muse. Muse requests are fixed templates
  whose only parameters are validated identifiers.
* It never retries blindly. Every episode has a ``RetryBudget`` bounded by
  attempts, wall time, cost units and progress; a per-(kind, node)
  ``circuit breaker`` stops a retry storm across tasks.

The durable half (``AutonomyStore``) keeps episodes idempotent per
(task, kind, epoch), fences concurrent supervisors with a monotonic epoch,
drops duplicate events, and writes a hash-chained audit receipt for every
decision. It lives in its own SQLite file so the existing direct-task schema
is untouched.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

POLICY_VERSION = "autonomy-1.0.0"

# -- categories ---------------------------------------------------------------

OWNER_BLOCKED = "OWNER_BLOCKED"
RECOVERING = "RECOVERING"
WAITING_DEPENDENCY = "WAITING_DEPENDENCY"
CATEGORIES = (OWNER_BLOCKED, RECOVERING, WAITING_DEPENDENCY)

# -- blocker kinds ------------------------------------------------------------

SECURITY_ACTION = "SECURITY_ACTION"
OWNER_DECISION = "OWNER_DECISION"
AGENT_USAGE_LIMIT = "AGENT_USAGE_LIMIT"
DISK_LOW = "DISK_LOW"
SSH_FAILURE = "SSH_FAILURE"
NODE_UNREACHABLE = "NODE_UNREACHABLE"
STALE_REGISTRY = "STALE_REGISTRY"
LEASE_CONFLICT = "LEASE_CONFLICT"
MUSE_TIMEOUT = "MUSE_TIMEOUT"
DEPENDENCY_PENDING = "DEPENDENCY_PENDING"
CI_FAILED = "CI_FAILED"
CIRCUIT_OPEN = "CIRCUIT_OPEN"
UNKNOWN = "UNKNOWN"

# -- actions ------------------------------------------------------------------

#: Everything a scope may grant. Each is bounded, reversible or read-only.
SAFE_ACTIONS = frozenset({
    "probe",            # re-observe the target (read-only)
    "wait",             # hold the task without sending anything
    "resume",           # one bounded continuation after a verified clear
    "invalidate_location",  # drop a cached session location and re-probe
    "muse_diagnose",    # Muse: read-only diagnosis from a fixed template
    "muse_safe_infra",  # Muse: fixed, non-destructive infra template only
})
#: No scope can contain these; a request naming one is refused outright.
FORBIDDEN_ACTIONS = frozenset({
    "enter_pin", "unlock_device", "use_credentials", "change_permissions",
    "grant_access", "sudo", "deploy", "merge", "restart_controller",
    "destructive_cleanup", "delete_worktree", "force_push", "trust_folder",
})
DEFAULT_SCOPE_ACTIONS = ("probe", "wait", "resume", "invalidate_location", "muse_diagnose")
MAX_SCOPE_SECONDS = 7 * 86_400.0
DEFAULT_SCOPE_SECONDS = 86_400.0


@dataclass(frozen=True)
class Blocker:
    kind: str
    category: str
    rule: str
    detail: str = ""
    #: The actions this kind may use, in order. Empty for owner blockers.
    actions: tuple[str, ...] = ()
    #: For AGENT_USAGE_LIMIT: epoch seconds the provider said it resets, if parsed.
    resume_at: float | None = None

    @property
    def owner_required(self) -> bool:
        return self.category == OWNER_BLOCKED

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["actions"] = list(self.actions)
        out["owner_required"] = self.owner_required
        return out


# Ordered: FIRST MATCH WINS. Security before everything else.
_SECURITY = re.compile(
    r"\bpins?\b|passcode|password|passphrase|credential|secret|api[ _-]?key|"
    r"\b(?:2fa|mfa|otp)\b|\bsudo\b|\broot (?:access|password)\b|"
    r"permission denied|publickey|host key verification|unauthori[sz]ed|forbidden|"
    r"invalid token|token (?:expired|revoked)|trust (?:this|the) folder|do you trust|hooks need review|"
    r"unlock (?:the )?device|grant (?:access|permission)|allowlist|keychain",
    re.IGNORECASE)
_USAGE = re.compile(
    r"usage limit|rate limit(?:ed)?|quota (?:exceeded|exhausted)|weekly limit|"
    r"hit your (?:usage )?limit|\d+-hour limit|"
    r"limit reached|out of (?:credits|usage)", re.IGNORECASE)
_DISK = re.compile(
    r"disk_free_bytes\s+(\d+)\s*<\s*required\s+(\d+)|no space left on device|disk (?:full|low)|"
    r"ENOSPC", re.IGNORECASE)
_SSH = re.compile(
    r"\bssh\b.*(?:connection (?:refused|timed out|reset|closed)|could not resolve|"
    r"no route to host|broken pipe|kex_exchange)|"
    r"(?:connection (?:refused|timed out|reset)|no route to host).*\bssh\b", re.IGNORECASE)
_NODE = re.compile(
    r"NODE_UNREACHABLE|NODE_OFFLINE|REMOTE_UNAVAILABLE|TUNNEL_DOWN|URLError|"
    r"TimeoutError|timed out|connection (?:refused|reset)|no route to host|"
    r"name or service not known|temporarily unavailable", re.IGNORECASE)
_STALE = re.compile(r"STALE_REGISTRY|LOCATION_STALE|stale (?:registry|location)|"
                    r"SESSION_MOVED", re.IGNORECASE)
_LEASE = re.compile(r"LEASE_(?:HELD|CONFLICT|FENCED)|lease (?:held|conflict)|"
                    r"resource lock held|LOCK_HELD", re.IGNORECASE)
_RESET_AT = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)
_RESET_IN = re.compile(
    r"(?:try again|resets?)\s+in\s+(\d+)\s*(hours?|hrs?|h|minutes?|mins?|m)\b", re.IGNORECASE)

_KIND_ACTIONS: dict[str, tuple[str, ...]] = {
    NODE_UNREACHABLE: ("probe", "wait", "muse_diagnose", "resume"),
    SSH_FAILURE: ("probe", "wait", "muse_diagnose", "resume"),
    DISK_LOW: ("muse_diagnose", "muse_safe_infra", "probe", "wait", "resume"),
    STALE_REGISTRY: ("invalidate_location", "probe", "resume"),
    AGENT_USAGE_LIMIT: ("wait", "resume"),
    DEPENDENCY_PENDING: ("wait", "resume"),
    LEASE_CONFLICT: ("wait", "resume"),
    CI_FAILED: ("resume",),
}


def parse_reset_at(text: str, now: float) -> float | None:
    """Epoch seconds a usage notice says the limit resets, or None.

    Only two unambiguous forms are understood: "in N hours/minutes" and a
    clock time ("resets 5pm", "resets at 17:00"), taken as the NEXT
    occurrence in local time. Anything else is None and the caller waits on
    a bounded backoff instead of guessing.
    """
    text = text or ""
    m = _RESET_IN.search(text)
    if m:
        n = int(m.group(1))
        unit = m.group(2).lower()
        return now + n * (3600 if unit.startswith("h") else 60)
    m = _RESET_AT.search(text)
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        local = time.localtime(now)
        candidate = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, hour, minute, 0,
                                 0, 0, -1))
        if candidate <= now:
            candidate += 86_400
        return candidate
    return None


def classify_blocker(signal: dict[str, Any], *, now: float | None = None) -> Blocker:
    """One deterministic classification for one signal.

    ``signal`` keys (all optional): ``source`` (observe | notice | agent_blocked |
    admission | dependency | muse | ci | wait_input), ``code``, ``text``, ``hop``.
    """
    now = time.time() if now is None else now
    source = str(signal.get("source") or "")
    code = str(signal.get("code") or "")
    text = " ".join(str(signal.get(k) or "") for k in ("code", "text"))[:2_000]

    def make(kind: str, category: str, rule: str, **extra: Any) -> Blocker:
        actions = _KIND_ACTIONS.get(kind, ()) if category != OWNER_BLOCKED else ()
        return Blocker(kind, category, rule, detail=text.strip()[:300], actions=actions, **extra)

    if _SECURITY.search(text):
        return make(SECURITY_ACTION, OWNER_BLOCKED, "R01-security")
    if source == "wait_input":
        # A dialog in the pane is an authorization question by definition.
        return make(OWNER_DECISION, OWNER_BLOCKED, "R02-dialog")
    if source == "agent_blocked":
        # The agent itself judged it needs a human. Never overridden; the
        # agent has TMCP-WAITING for "something else must finish first".
        return make(OWNER_DECISION, OWNER_BLOCKED, "R03-agent-blocked")
    if source == "notice" and _USAGE.search(text):
        return make(AGENT_USAGE_LIMIT, WAITING_DEPENDENCY, "R04-usage-limit",
                    resume_at=parse_reset_at(text, now))
    if _DISK.search(text):
        return make(DISK_LOW, RECOVERING, "R05-disk")
    if source == "muse" and code in {"MUSE_TIMEOUT", "MUSE_FAILED"}:
        return make(MUSE_TIMEOUT, OWNER_BLOCKED, "R06-muse-timeout")
    if source == "ci" and code == "CI_FAILED":
        return make(CI_FAILED, WAITING_DEPENDENCY, "R07-ci-failed")
    if source == "dependency" and code in {"PENDING", "RUNNING", "QUEUED"}:
        return make(DEPENDENCY_PENDING, WAITING_DEPENDENCY, "R08-dependency")
    if _LEASE.search(text):
        return make(LEASE_CONFLICT, WAITING_DEPENDENCY, "R09-lease")
    if _STALE.search(text):
        return make(STALE_REGISTRY, RECOVERING, "R10-stale-registry")
    if _SSH.search(text):
        return make(SSH_FAILURE, RECOVERING, "R11-ssh")
    if source == "observe" and (signal.get("hop") in {"node", "transport", "controller"}
                                or _NODE.search(text)):
        return make(NODE_UNREACHABLE, RECOVERING, "R12-node")
    if _NODE.search(text) and source in {"admission", "observe"}:
        return make(NODE_UNREACHABLE, RECOVERING, "R12-node")
    return make(UNKNOWN, OWNER_BLOCKED, "R99-unknown-fails-closed")


# -- durable approval scope ---------------------------------------------------

class ScopeError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class RecoveryScope:
    actions: tuple[str, ...]
    created_at: float
    expires_at: float
    granted_by: str
    digest: str = ""

    @staticmethod
    def create(actions: Iterable[str] | None, *, now: float, granted_by: str,
               seconds: float = DEFAULT_SCOPE_SECONDS) -> "RecoveryScope":
        wanted = tuple(sorted(set(DEFAULT_SCOPE_ACTIONS if actions is None else actions)))
        forbidden = sorted(a for a in wanted if a in FORBIDDEN_ACTIONS)
        if forbidden:
            raise ScopeError("FORBIDDEN_ACTION", ", ".join(forbidden))
        unknown = sorted(a for a in wanted if a not in SAFE_ACTIONS)
        if unknown:
            raise ScopeError("UNKNOWN_ACTION", ", ".join(unknown))
        if not isinstance(seconds, (int, float)) or not 0 < seconds <= MAX_SCOPE_SECONDS:
            raise ScopeError("INVALID_EXPIRY", f"0 < seconds <= {int(MAX_SCOPE_SECONDS)}")
        if not granted_by or not isinstance(granted_by, str):
            raise ScopeError("GRANTOR_REQUIRED")
        body = {"actions": list(wanted), "created_at": now, "expires_at": now + seconds,
                "granted_by": granted_by, "policy": POLICY_VERSION}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        return RecoveryScope(wanted, now, now + seconds, granted_by, digest)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @staticmethod
    def from_json(raw: str) -> "RecoveryScope":
        data = json.loads(raw)
        scope = RecoveryScope(tuple(data["actions"]), data["created_at"], data["expires_at"],
                              data["granted_by"], data.get("digest", ""))
        body = {"actions": list(scope.actions), "created_at": scope.created_at,
                "expires_at": scope.expires_at, "granted_by": scope.granted_by,
                "policy": POLICY_VERSION}
        if hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest() != scope.digest:
            # A tampered or cross-version row grants nothing.
            raise ScopeError("SCOPE_DIGEST_MISMATCH")
        return scope


def authorize(scope: RecoveryScope | None, action: str, *, now: float,
              revoked: bool = False) -> tuple[bool, str]:
    """Fail-closed check for one autonomous action."""
    if action in FORBIDDEN_ACTIONS:
        return False, f"FORBIDDEN_ACTION:{action}"
    if action not in SAFE_ACTIONS:
        return False, f"UNKNOWN_ACTION:{action}"
    if scope is None:
        return False, "NO_SCOPE"
    if revoked:
        return False, "SCOPE_REVOKED"
    if now >= scope.expires_at:
        return False, "SCOPE_EXPIRED"
    if action not in scope.actions:
        return False, f"OUT_OF_SCOPE:{action}"
    return True, "OK"


# -- bounded retries ----------------------------------------------------------

@dataclass(frozen=True)
class RetryBudget:
    max_attempts: int
    max_seconds: float
    max_cost_units: int
    #: Attempts in a row with no new progress evidence before giving up.
    max_no_progress: int

    def decide(self, *, attempts: int, started_at: float, now: float, cost_units: int,
               no_progress: int) -> tuple[bool, str]:
        if attempts >= self.max_attempts:
            return False, f"ATTEMPTS_EXHAUSTED:{attempts}/{self.max_attempts}"
        if now - started_at >= self.max_seconds:
            return False, f"TIME_EXHAUSTED:{int(now - started_at)}s/{int(self.max_seconds)}s"
        if cost_units >= self.max_cost_units:
            return False, f"COST_EXHAUSTED:{cost_units}/{self.max_cost_units}"
        if no_progress >= self.max_no_progress:
            return False, f"NO_PROGRESS:{no_progress}/{self.max_no_progress}"
        return True, "OK"


#: cost unit = one prompt sent to an agent or one Muse task. Probes are free.
BUDGETS: dict[str, RetryBudget] = {
    NODE_UNREACHABLE: RetryBudget(240, 4 * 3600.0, 2, 240),
    SSH_FAILURE: RetryBudget(120, 2 * 3600.0, 2, 120),
    DISK_LOW: RetryBudget(60, 2 * 3600.0, 3, 60),
    STALE_REGISTRY: RetryBudget(10, 900.0, 1, 10),
    AGENT_USAGE_LIMIT: RetryBudget(4, 12 * 3600.0, 3, 3),
    DEPENDENCY_PENDING: RetryBudget(2_000, 6 * 3600.0, 1, 2_000),
    LEASE_CONFLICT: RetryBudget(400, 3600.0, 1, 400),
    CI_FAILED: RetryBudget(1, 600.0, 1, 1),
}
MAX_DEPENDENCY_SECONDS = 24 * 3600.0
#: A task/Muse dependency with no observable progress this long is stalled.
DEPENDENCY_STALL_SECONDS = 30 * 60.0
MIN_STALL_SECONDS, MAX_STALL_SECONDS = 5 * 60.0, 4 * 3600.0
#: A Muse task unclaimed this long, or unfinished this long, has timed out.
MUSE_CLAIM_TIMEOUT_SECONDS = 15 * 60.0
MUSE_DONE_TIMEOUT_SECONDS = 2 * 3600.0
#: Ask Muse only after a node has been unreachable this long (blips self-heal).
MUSE_AFTER_SECONDS = 10 * 60.0

# -- circuit breaker ----------------------------------------------------------

BREAKER_THRESHOLD = 3
# Wider than three of the longest episodes (4 h), or a node that fails every
# recovery would never trip it.
BREAKER_WINDOW_SECONDS = 24 * 3600.0
BREAKER_COOLDOWN_SECONDS = 3600.0

# -- Muse templates (no agent text ever reaches Muse) ------------------------

_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
MUSE_TEMPLATES: dict[str, tuple[str, str]] = {
    # name: (required scope action, prompt)
    "node_unreachable_diagnose": ("muse_diagnose", (
        "READ-ONLY diagnosis. The Terminal MCP controller cannot reach node {node} "
        "(task {task_id}, since {since}). Check, without changing anything: is the node "
        "powered and on the network, is its terminal-node-agent service running, is its "
        "port reachable from the controller, free disk and memory. Do NOT restart the "
        "controller, do NOT deploy, do NOT touch credentials, PINs, permissions or any "
        "repository or worktree. Report facts with the command and its output.")),
    "disk_low_diagnose": ("muse_diagnose", (
        "READ-ONLY diagnosis. Node {node} is below the disk floor ({detail}) for task "
        "{task_id}. List the largest directories and which are regenerable caches. "
        "Change nothing. Report sizes with the command and its output.")),
    "disk_low_safe_cleanup": ("muse_safe_infra", (
        "SAFE INFRA, bounded. Node {node} is below the disk floor ({detail}) for task "
        "{task_id}. You may ONLY remove regenerable package/build caches owned by the "
        "service user (pip/npm/uv/playwright download caches, __pycache__, files under "
        "the user's tmp older than 7 days). NEVER remove repositories, worktrees, "
        "databases, session state, logs under investigation, or anything outside the "
        "user's home; never use sudo. Follow your own approval rules. Report bytes freed "
        "with the commands run.")),
}


def muse_request(template: str, *, task_id: str, kind: str, epoch: int,
                 params: dict[str, Any]) -> dict[str, str]:
    """A validated Muse submission; raises ScopeError for anything unexpected."""
    if template not in MUSE_TEMPLATES:
        raise ScopeError("UNKNOWN_TEMPLATE", template)
    _, prompt = MUSE_TEMPLATES[template]
    clean: dict[str, str] = {"task_id": task_id}
    for key, value in params.items():
        value = str(value)
        if key == "detail":
            # Only the measured numbers survive: never free prose.
            m = re.search(r"disk_free_bytes\s+(\d{1,20})\s*<\s*required\s+(\d{1,20})", value)
            value = (f"disk_free_bytes {m.group(1)} < required {m.group(2)}" if m
                     else "below the disk floor")
        elif not _IDENT.match(value):
            raise ScopeError("INVALID_TEMPLATE_PARAM", key)
        clean[key] = value
    if not _IDENT.match(task_id):
        raise ScopeError("INVALID_TEMPLATE_PARAM", "task_id")
    try:
        text = prompt.format(**clean)
    except KeyError as exc:
        raise ScopeError("MISSING_TEMPLATE_PARAM", str(exc)) from None
    return {"prompt": text, "title": f"[autonomy] {template} {task_id}",
            "idempotency_key": f"autonomy:{task_id}:{kind}:{epoch}:{template}",
            "acceptance": "facts with commands and outputs; no action outside the template",
            "context": f"Terminal MCP {POLICY_VERSION}; automatic, policy-scoped"}


# -- recovery verifier ---------------------------------------------------------

CLEARED, STILL_BLOCKED, UNVERIFIED = "CLEARED", "STILL_BLOCKED", "UNVERIFIED"


def verify_recovery(kind: str, evidence: dict[str, Any], *, now: float,
                    resume_at: float | None = None) -> tuple[str, str]:
    """Positive evidence that ``kind`` cleared. Anything less is not CLEARED.

    ``evidence`` is FRESH, independent of whoever acted (the supervisor's own
    status probe, a dependency resolver, the clock) -- never Muse's report or
    the agent's claim.
    """
    if kind in (NODE_UNREACHABLE, SSH_FAILURE, STALE_REGISTRY):
        observed = evidence.get("observed")
        if not isinstance(observed, dict):
            return UNVERIFIED, "no fresh observation"
        if observed.get("error") or observed.get("exists") is False:
            return STILL_BLOCKED, f"still not observable: {observed.get('error') or 'absent'}"
        if str(observed.get("state") or "UNKNOWN").upper() == "UNKNOWN":
            return UNVERIFIED, "observation returned UNKNOWN"
        return CLEARED, f"target observable again ({observed.get('state')})"
    if kind == DISK_LOW:
        free, floor = evidence.get("disk_free_bytes"), evidence.get("required_bytes")
        if not isinstance(free, int) or not isinstance(floor, int):
            return UNVERIFIED, "no fresh disk measurement"
        if free >= floor:
            return CLEARED, f"disk_free_bytes {free} >= {floor}"
        return STILL_BLOCKED, f"disk_free_bytes {free} < {floor}"
    if kind == AGENT_USAGE_LIMIT:
        if resume_at is not None and now < resume_at:
            return STILL_BLOCKED, f"reset in {int(resume_at - now)}s"
        if evidence.get("notice_after_last_resume"):
            return STILL_BLOCKED, "limit notice shown again after the last resume"
        if resume_at is None and not evidence.get("backoff_elapsed"):
            return STILL_BLOCKED, "reset time unknown; bounded backoff not elapsed"
        return CLEARED, "reset time reached"
    if kind in (DEPENDENCY_PENDING, LEASE_CONFLICT):
        state = str(evidence.get("dependency_state") or "").upper()
        if state in {"DONE", "SUCCESS", "COMPLETED", "RELEASED", "PASSED"}:
            return CLEARED, f"dependency {state}"
        if state in {"FAILED", "BLOCKED", "CANCELLED", "FAILURE", "ERROR"}:
            # Cleared as a WAIT: the agent resumes with the failure as input.
            return CLEARED, f"dependency ended {state}"
        if state in {"PENDING", "RUNNING", "QUEUED", "IN_PROGRESS", "HELD", "CLAIMED"}:
            return STILL_BLOCKED, f"dependency {state}"
        return UNVERIFIED, f"dependency state unknown ({state or 'none'})"
    if kind == CI_FAILED:
        return CLEARED, "CI result delivered to the agent"
    return UNVERIFIED, f"no verifier for {kind}"


# -- TMCP-WAITING marker (agent-declared dependency) --------------------------

#: An agent that must wait prints: TMCP-WAITING:<task id> <dep> [max=<minutes>]
#: where <dep> is task:dt_<16 hex> | muse:muse_<hex> | ci:<owner>/<repo>@<sha>
#: | until:<ISO-8601 or epoch>, optional max=<minutes> (hard timeout) and
#: stall=<minutes> (no observable progress, task/muse deps; default 30).
#: The server then waits for it -- no prompts --
#: and resumes the agent once, with the outcome.
_WAIT_DEP = (r"(?P<dep>task:dt_[0-9a-f]{16}|muse:muse_[0-9a-f]{8,32}|"
             r"ci:[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}@[0-9a-f]{7,40}|"
             r"until:[0-9T:+.Z-]{10,32})")


def find_wait_marker(output: str, task_id: str) -> dict[str, Any] | None:
    """The latest TMCP-WAITING marker for this exact task id, parsed, or None."""
    pattern = re.compile(
        r"^[ \t●⏺•◦·*\-–—│|`]*TMCP-WAITING:[ \t]*" + re.escape(task_id)
        + r"(?![0-9A-Za-z_])[ \t]+" + _WAIT_DEP + r"(?:[ \t]+max=(?P<max>\d{1,4}))?"
        + r"(?:[ \t]+stall=(?P<stall>\d{1,4}))?[ \t`*]*$",
        re.MULTILINE)
    found = None
    for match in pattern.finditer(output or ""):
        dep = match.group("dep")
        kind, _, ref = dep.partition(":")
        minutes = int(match.group("max")) if match.group("max") else None
        stall = (min(MAX_STALL_SECONDS, max(MIN_STALL_SECONDS, int(match.group("stall")) * 60.0))
                 if match.group("stall") else None)
        found = {"kind": kind, "ref": ref, "raw": dep, "offset": match.start(), "stall_seconds": stall,
                 "max_seconds": min(MAX_DEPENDENCY_SECONDS,
                                    minutes * 60.0 if minutes else BUDGETS[DEPENDENCY_PENDING].max_seconds)}
    return found


def parse_until(ref: str) -> float | None:
    with contextlib.suppress(ValueError):
        return float(ref) if re.fullmatch(r"\d{10}(?:\.\d+)?", ref) else None
    return None


# -- compact resume text (token optimization) ----------------------------------

def resume_text(task_id: str, kind: str, outcome: str, number: int, limit: int) -> str:
    """One short line instead of a status re-check turn.

    The agent is not asked to poll; it is told what changed, once.
    """
    outcome = re.sub(r"\s+", " ", outcome or "").strip()[:240]
    return (f"[Terminal MCP supervised task {task_id}, resume {number}/{limit}] "
            f"{kind} cleared: {outcome}. Continue from where you stopped; do not repeat "
            "finished work. Finish with TMCP-DONE or TMCP-BLOCKED, a colon and the task id.")


# -- durable store --------------------------------------------------------------

def default_autonomy_path() -> Path:
    import os
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "autonomy.db"


class FencedError(RuntimeError):
    """A stale holder tried to act after another supervisor took the fence."""


class AutonomyStore:
    """Episodes, fences, scopes, breakers, deduped events and audit receipts."""

    def __init__(self, path: str | Path | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path is not None else default_autonomy_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.clock = clock
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript("""
            CREATE TABLE IF NOT EXISTS scopes (
                task_id TEXT PRIMARY KEY, digest TEXT NOT NULL, scope_json TEXT NOT NULL,
                revoked_at REAL, revoked_by TEXT);
            CREATE TABLE IF NOT EXISTS fences (
                task_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL, holder TEXT NOT NULL,
                expires_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS episodes (
                episode_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
                category TEXT NOT NULL, rule TEXT NOT NULL, node TEXT,
                state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                cost_units INTEGER NOT NULL DEFAULT 0, no_progress INTEGER NOT NULL DEFAULT 0,
                progress_fp TEXT, started_at REAL NOT NULL, updated_at REAL NOT NULL,
                resume_at REAL, max_seconds REAL, dependency TEXT, muse_task_id TEXT,
                outcome TEXT, version INTEGER NOT NULL DEFAULT 0,
                generation INTEGER NOT NULL DEFAULT 0,
                UNIQUE(task_id, kind, generation));
            CREATE INDEX IF NOT EXISTS episodes_open ON episodes(task_id, state);
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, received_at REAL NOT NULL, kind TEXT, ref TEXT);
            CREATE TABLE IF NOT EXISTS breakers (
                key TEXT PRIMARY KEY, failures TEXT NOT NULL, opened_at REAL);
            CREATE TABLE IF NOT EXISTS receipts (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, task_id TEXT,
                episode_id TEXT, action TEXT NOT NULL, decision TEXT NOT NULL,
                detail TEXT, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
            """)
        with contextlib.suppress(OSError):
            self.path.chmod(0o600)

    @contextlib.contextmanager
    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    @contextlib.contextmanager
    def _tx(self):
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    # receipts --------------------------------------------------------------

    @staticmethod
    def _receipt(c: sqlite3.Connection, now: float, task_id: str | None, episode_id: str | None,
                 action: str, decision: str, detail: Any = None) -> str:
        prev = c.execute("SELECT hash FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()
        prev_hash = prev["hash"] if prev else "0" * 64
        detail_json = json.dumps(detail, sort_keys=True, default=str)[:2_000] if detail is not None else None
        body = json.dumps([now, task_id, episode_id, action, decision, detail_json, prev_hash])
        digest = hashlib.sha256(body.encode()).hexdigest()
        c.execute("INSERT INTO receipts (at, task_id, episode_id, action, decision, detail,"
                  " prev_hash, hash) VALUES (?,?,?,?,?,?,?,?)",
                  (now, task_id, episode_id, action, decision, detail_json, prev_hash, digest))
        return digest

    def receipt(self, task_id: str | None, episode_id: str | None, action: str,
                decision: str, detail: Any = None) -> str:
        with self._tx() as c:
            return self._receipt(c, self.clock(), task_id, episode_id, action, decision, detail)

    def receipts(self, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as c:
            q = "SELECT * FROM receipts" + (" WHERE task_id = ?" if task_id else "") + " ORDER BY seq"
            return [dict(r) for r in c.execute(q, (task_id,) if task_id else ())]

    def verify_chain(self) -> tuple[bool, int | None]:
        """(intact, first broken seq)."""
        prev_hash = "0" * 64
        with self._conn() as c:
            for r in c.execute("SELECT * FROM receipts ORDER BY seq"):
                body = json.dumps([r["at"], r["task_id"], r["episode_id"], r["action"],
                                   r["decision"], r["detail"], prev_hash])
                if r["prev_hash"] != prev_hash or hashlib.sha256(body.encode()).hexdigest() != r["hash"]:
                    return False, r["seq"]
                prev_hash = r["hash"]
        return True, None

    # scopes ----------------------------------------------------------------

    def put_scope(self, task_id: str, scope: RecoveryScope) -> RecoveryScope:
        """Store once. A second call returns the FIRST scope: never widened."""
        with self._tx() as c:
            row = c.execute("SELECT scope_json FROM scopes WHERE task_id = ?", (task_id,)).fetchone()
            if row is not None:
                return RecoveryScope.from_json(row["scope_json"])
            c.execute("INSERT INTO scopes (task_id, digest, scope_json) VALUES (?,?,?)",
                      (task_id, scope.digest, scope.to_json()))
            self._receipt(c, self.clock(), task_id, None, "scope_grant", "OK",
                          {"actions": list(scope.actions), "digest": scope.digest,
                           "granted_by": scope.granted_by, "expires_at": scope.expires_at})
            return scope

    def scope(self, task_id: str) -> tuple[RecoveryScope | None, bool]:
        """(scope or None, revoked). A tampered row is no scope."""
        with self._conn() as c:
            row = c.execute("SELECT * FROM scopes WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None, False
        try:
            scope = RecoveryScope.from_json(row["scope_json"])
        except (ScopeError, ValueError, KeyError, TypeError):
            return None, False
        if scope.digest != row["digest"]:
            return None, False
        return scope, row["revoked_at"] is not None

    def revoke_scope(self, task_id: str, by: str) -> bool:
        with self._tx() as c:
            n = c.execute("UPDATE scopes SET revoked_at = ?, revoked_by = ? WHERE task_id = ?"
                          " AND revoked_at IS NULL", (self.clock(), by, task_id)).rowcount
            if n:
                self._receipt(c, self.clock(), task_id, None, "scope_revoke", "OK", {"by": by})
            return bool(n)

    # fencing ---------------------------------------------------------------

    def acquire_fence(self, task_id: str, holder: str, ttl: float = 120.0) -> int | None:
        """Monotonic epoch for ``holder``; None while another live holder has it."""
        now = self.clock()
        with self._tx() as c:
            row = c.execute("SELECT * FROM fences WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                c.execute("INSERT INTO fences VALUES (?,?,?,?)", (task_id, 1, holder, now + ttl))
                return 1
            if row["holder"] == holder:
                c.execute("UPDATE fences SET expires_at = ? WHERE task_id = ?", (now + ttl, task_id))
                return row["epoch"]
            if row["expires_at"] > now:
                return None
            epoch = row["epoch"] + 1
            c.execute("UPDATE fences SET epoch = ?, holder = ?, expires_at = ? WHERE task_id = ?",
                      (epoch, holder, now + ttl, task_id))
            self._receipt(c, now, task_id, None, "fence_takeover", "OK",
                          {"from": row["holder"], "to": holder, "epoch": epoch})
            return epoch

    def _check_fence(self, c: sqlite3.Connection, task_id: str, epoch: int) -> None:
        row = c.execute("SELECT epoch FROM fences WHERE task_id = ?", (task_id,)).fetchone()
        if row is None or row["epoch"] != epoch:
            raise FencedError(f"fence epoch {epoch} is stale for {task_id}")

    # episodes --------------------------------------------------------------

    def open_episode(self, task_id: str, blocker: Blocker, *, epoch: int, node: str | None,
                     dependency: dict[str, Any] | None = None,
                     max_seconds: float | None = None) -> tuple[dict[str, Any], bool]:
        """The open episode for (task, kind), creating it once. (episode, created)."""
        now = self.clock()
        with self._tx() as c:
            self._check_fence(c, task_id, epoch)
            row = c.execute("SELECT * FROM episodes WHERE task_id = ? AND kind = ? AND state = 'OPEN'",
                            (task_id, blocker.kind)).fetchone()
            if row is not None:
                return dict(row), False
            gen = c.execute("SELECT COALESCE(MAX(generation), 0) + 1 FROM episodes WHERE task_id = ?"
                            " AND kind = ?", (task_id, blocker.kind)).fetchone()[0]
            episode_id = "ep_" + uuid.uuid4().hex[:20]
            c.execute(
                "INSERT INTO episodes (episode_id, task_id, kind, category, rule, node, state,"
                " started_at, updated_at, resume_at, max_seconds, dependency, generation)"
                " VALUES (?,?,?,?,?,?,'OPEN',?,?,?,?,?,?)",
                (episode_id, task_id, blocker.kind, blocker.category, blocker.rule, node, now, now,
                 blocker.resume_at, max_seconds,
                 json.dumps(dependency, sort_keys=True) if dependency else None, gen))
            self._receipt(c, now, task_id, episode_id, "episode_open", blocker.category,
                          {"kind": blocker.kind, "rule": blocker.rule, "node": node,
                           "dependency": dependency, "epoch": epoch})
            return dict(c.execute("SELECT * FROM episodes WHERE episode_id = ?",
                                  (episode_id,)).fetchone()), True

    def episode(self, episode_id: str) -> dict[str, Any] | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
        return dict(row) if row else None

    def open_episodes(self, task_id: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM episodes WHERE task_id = ? AND state = 'OPEN' ORDER BY started_at",
                (task_id,))]

    def episodes(self, task_id: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM episodes WHERE task_id = ? ORDER BY started_at", (task_id,))]

    def advance(self, episode_id: str, *, epoch: int, expect_version: int, action: str,
                progress_fp: str | None = None, cost: int = 0, attempt: bool = True,
                muse_task_id: str | None = None, close: str | None = None,
                outcome: str | None = None) -> dict[str, Any]:
        """CAS update of one episode; raises FencedError on a stale holder or version."""
        now = self.clock()
        with self._tx() as c:
            row = c.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
            if row is None:
                raise KeyError(episode_id)
            self._check_fence(c, row["task_id"], epoch)
            if row["version"] != expect_version or row["state"] != "OPEN":
                raise FencedError(f"episode {episode_id} changed under us")
            progressed = progress_fp is not None and progress_fp != row["progress_fp"]
            fields = {
                "attempts": row["attempts"] + (1 if attempt else 0),
                "cost_units": row["cost_units"] + cost,
                "no_progress": 0 if progressed else row["no_progress"] + (1 if attempt else 0),
                "progress_fp": progress_fp if progress_fp is not None else row["progress_fp"],
                "updated_at": now, "version": row["version"] + 1,
            }
            if muse_task_id:
                fields["muse_task_id"] = muse_task_id
            if close:
                fields["state"] = close
                fields["outcome"] = (outcome or "")[:500]
            sets = ", ".join(f"{k} = ?" for k in fields)
            c.execute(f"UPDATE episodes SET {sets} WHERE episode_id = ?",
                      (*fields.values(), episode_id))
            self._receipt(c, now, row["task_id"], episode_id, action, close or "CONTINUE",
                          {"epoch": epoch, "attempts": fields["attempts"],
                           "cost_units": fields["cost_units"], "no_progress": fields["no_progress"],
                           "outcome": outcome})
            return dict(c.execute("SELECT * FROM episodes WHERE episode_id = ?",
                                  (episode_id,)).fetchone())

    # events ------------------------------------------------------------------

    def accept_event(self, event_id: str, kind: str | None = None, ref: str | None = None) -> bool:
        """True the FIRST time an event id is seen; a duplicate is a no-op."""
        if not event_id:
            return False
        with self._tx() as c:
            try:
                c.execute("INSERT INTO events VALUES (?,?,?,?)", (event_id, self.clock(), kind, ref))
            except sqlite3.IntegrityError:
                return False
            return True

    # circuit breaker ---------------------------------------------------------

    def breaker_open(self, key: str) -> bool:
        now = self.clock()
        with self._conn() as c:
            row = c.execute("SELECT * FROM breakers WHERE key = ?", (key,)).fetchone()
        return bool(row and row["opened_at"] and now - row["opened_at"] < BREAKER_COOLDOWN_SECONDS)

    def breaker_record(self, key: str, success: bool) -> bool:
        """Record one episode outcome; returns True when this opened the breaker."""
        now = self.clock()
        with self._tx() as c:
            row = c.execute("SELECT * FROM breakers WHERE key = ?", (key,)).fetchone()
            failures = json.loads(row["failures"]) if row else []
            opened_at = row["opened_at"] if row else None
            if success:
                failures, opened_at = [], None
            else:
                failures = [t for t in failures if now - t < BREAKER_WINDOW_SECONDS] + [now]
            opened = (not success and len(failures) >= BREAKER_THRESHOLD
                      and not (opened_at and now - opened_at < BREAKER_COOLDOWN_SECONDS))
            if opened:
                opened_at = now
            c.execute("INSERT INTO breakers VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET"
                      " failures = excluded.failures, opened_at = excluded.opened_at",
                      (key, json.dumps(failures), opened_at))
            if opened:
                self._receipt(c, now, None, None, "breaker_open", "OPEN",
                              {"key": key, "failures": len(failures)})
            return opened


def breaker_key(kind: str, node: str | None) -> str:
    return f"{kind}@{node or '-'}"


def progress_fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]
