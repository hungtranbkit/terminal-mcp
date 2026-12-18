from __future__ import annotations

import contextlib
import logging
import base64
import binascii
import hashlib
import re
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .session_admission import serialized_admission
from . import composer, submit_flow
from .composer import (COMPOSER_DRAFT, COMPOSER_EMPTY, COMPOSER_UNKNOWN,
                       ComposerSnapshot, draft_contains, read_composer)
from .adapters import (DELIVERY_NOT_ACTIVATED, DELIVERY_ACTIVATION_UNCERTAIN, DELIVERY_BLOCKED, DELIVERY_ERROR, DELIVERY_STALLED, DELIVERY_SUBMIT_CONFIRMED, DELIVERY_TEXT_SENT,
                       DELIVERY_UNKNOWN, TARGET_COMPOSER, TARGET_WAITING, SHELL_COMMANDS, _sent_text_echoed,
                       enter_is_safe_after_command_change, normalize_command, select_adapter,
                       to_legacy_submit_status)
from .audit import AuditStore
from .bindings import Binding, BindingStore, valid_binding_name
from .config import AppConfig
from .grants import SessionGrant, SessionGrantStore
from .killed_sessions import KilledSessionStore
from .lease import DEFAULT_LEASE_TTL_SECONDS, PaneLeaseStore
from .lifecycle import SessionLifecycleService, resolve_cwd
from .metrics import record_delivery_outcome
from .models import SessionIdentity
from .permissions import (SENSITIVE_SESSION_WORDS, input_session_allowed,
                          require_input, require_read, require_session_lifecycle, session_allowed,
                          session_input_denied_by_pattern, valid_new_session_name, valid_session_name)
from .redaction import (redact_ansi_safe, redact_output, redact_text,
                        redaction_marker, strip_ansi)
from .session_backend import SessionBackend
from .session_knowledge import SessionKnowledgeStore, make_instance_id
from .session_registry import SessionRegistryStore, instance_identity, linked_worktree_root
from .session_resource import (ContextPolicy, build_resource_block,
                              parse_session_resources, probe_git_state)
from .status import classify_permission_request, classify_status, detect_waiting_input
from .submit_watchdog import (ACK_ACCEPTED, ACK_NODE_UNAVAILABLE, ACK_RUNNING, ACK_STUCK, Submission,
                               SubmissionStore, SubmissionSweeper, VerifiedSubmitWatchdog, WatchdogConfig)
from .tmux import SEND_TEXT_ENTER_SETTLE_SECONDS, TmuxClient, TmuxError, iso_timestamp

_log = logging.getLogger(__name__)


class PaneLockRegistry:
    """P0-3: one lock per canonical pane identity (falling back to session
    name if identity can't be resolved), shared by every send path -- plain
    terminal_send_text/terminal_send_bound calls and Supervisor v2's
    execute_send all go through the *same* TerminalService instance in this
    process, so a registry owned by TerminalService is automatically shared
    across all of them. Guarantees two sends targeting the same pane can
    never interleave their text/Enter keystrokes, and (combined with the
    idempotency-key claim, which happens before the lock is even needed)
    that concurrent duplicate requests never both proceed to send."""

    def __init__(self) -> None:
        self._registry_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def get(self, key: str) -> threading.Lock:
        with self._registry_lock:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock


SENSITIVE_COMMANDS = {"ssh", "mysql", "psql", "sudo", "passwd"}

# Kill/Reopen reopen-metadata classification (terminal_kill_session): a
# pane_current_command that matches one of THESE at kill time is
# recognized as "just a plain shell" (agent_type="shell", no launcher
# token needed to reopen it safely) -- never an arbitrary command, never
# used as a launcher itself, only as a classification label. Anything
# else that doesn't match a configured session_lifecycle.launch_commands
# value either is simply unrecognized (agent_type=None, incomplete
# metadata) -- never guessed at.
SHELL_COMMAND_NAMES = {
    "bash", "zsh", "sh", "dash", "fish", "ksh", "tcsh", "csh",
    # Windows shells (multi-node Windows support) -- a WindowsSessionBackend
    # session's own pane_current_command reports whichever of these was
    # actually launched (see windows_backend.py's WindowsSessionBackend.
    # shell), with or without the ".exe" suffix depending on how it was
    # configured/reported.
    "powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe",
}

# Post-send submission verification (terminal_send_text/terminal_send_bound,
# press_enter=True only). tmux.send_text already adds a fixed settle delay
# between the text and Enter keystrokes -- this is a *second*, independent
# layer on top: a best-effort check, after the send, of whether the pane
# shows evidence Enter actually submitted rather than just having been
# typed. SEND_VERIFY_LINES is how much of the tail we look at;
# SEND_VERIFY_TIMEOUT_SECONDS bounds the total time spent polling for a
# transition (never unbounded); SEND_VERIFY_POLL_INTERVAL_SECONDS is the
# gap between polls -- short enough that a fast-confirming send doesn't pay
# the full timeout, long enough not to hammer tmux.
SEND_VERIFY_LINES = 20
CODEX_SEND_VERIFY_LINES = 80
"""Larger bounded composer capture for Codex's verified-submit watchdog.

Queue dispatches include a nonce-bound completion instruction and routinely
wrap beyond 20 terminal rows. The watchdog must observe the beginning of that
same draft before it may send Enter; a larger Codex-only window preserves that
safety proof without relaxing the evidence requirement for any adapter.
"""
SEND_VERIFY_TIMEOUT_SECONDS = 0.6
SEND_VERIFY_POLL_INTERVAL_SECONDS = 0.05

# Conversation-continuity follow-up (2026-09-07, Phase 0 node-agent
# restart-safety) -- terminal_registry_reopen's own resume verification.
# Both patterns are real, live-verified strings from Claude Code 2.1.258
# on a real Windows node, not guessed: RESUME_FAILURE_PATTERN is Claude
# Code's OWN explicit refusal-to-resume message (it prints this and exits
# rather than silently starting fresh -- confirmed live with a bogus
# UUID); TRUST_DIALOG_PATTERN is its workspace-trust confirmation prompt,
# which can reappear even on --resume for a cwd it hasn't independently
# trust-recorded (confirmed live) -- NEVER auto-dismissed by
# _verify_resume_or_fail, see that method's own docstring for why.
RESUME_FAILURE_PATTERN = re.compile(r"No conversation found with session ID", re.IGNORECASE)
TRUST_DIALOG_PATTERN = re.compile(r"trust this folder|Accessing workspace", re.IGNORECASE)
# Boot screens an agent CLI can show before its composer is usable (issue
# #52). "Hooks need review" is Codex 0.154's hook-trust menu, captured live on
# hp-linux 2026-10-12; folder trust is Claude's. Both need a human decision.
BOOT_DIALOG_PATTERN = re.compile(
    r"hooks need review|trust this folder|do you trust the files", re.IGNORECASE)
# Codex's banner while it is still starting ("model: loading").
BOOT_HEADER_PATTERN = re.compile(r"^\W*model:\s+(\S+)", re.IGNORECASE | re.MULTILINE)
AGENT_BOOT_READY_TIMEOUT_SECONDS = float(os.environ.get("TERMINAL_MCP_AGENT_BOOT_TIMEOUT", "20"))
AGENT_BOOT_READY_POLL_SECONDS = 1.0
COMPOSER_VETO_RECHECK_SECONDS = 3.0
# 15s, not a shorter value: live-reproduced false negative during this
# feature's own disposable E2E test (2026-09-07) -- a real resume that
# HAD succeeded (full prior conversation correctly loaded, confirmed by
# a follow-up question moments later) was still reported RECOVERY_FAILED
# because a slower cold start (this project's own auto-memory-file-read
# startup step adds real, variable latency) hadn't rendered anything
# within the previous, tighter 6s window yet. Never shortened again
# without new live evidence -- a false RECOVERY_FAILED is a strictly
# worse outcome than waiting a few extra seconds (task's own explicit
# "không silently start fresh" -- the corollary is also "không silently
# report failure" for a resume that actually worked).
RESUME_VERIFY_TIMEOUT_SECONDS = 15.0
RESUME_VERIFY_POLL_INTERVAL_SECONDS = 0.3
RECOVERY_STATE_RESTORING = "RESTORING"
RECOVERY_STATE_RESUMED_OK = "RESUMED_OK"
RECOVERY_STATE_FAILED = "RECOVERY_FAILED"
# Auto Recovery follow-up (2026-09-07, task: "Auto Recovery cho session
# sau reboot/crash/node-agent restart") -- three genuinely NEW states an
# AUTOMATIC reconciliation pass (recovery_engine.py) can reach that the
# pre-existing three above never needed: a manual terminal_registry_
# reopen call is always either "in flight" (RESTORING) or "resolved"
# (RESUMED_OK/RECOVERY_FAILED) with no queueing concept. The automatic
# engine needs to represent "decided to attempt, not started yet"
# (RECOVERY_PENDING -- e.g. waiting on the recovery lock, or a backoff
# window), "a real new process was created but WITHOUT conversation
# continuity" (RECOVERY_DEGRADED -- a real, disclosed partial success:
# never confused with RECOVERY_STATE_RESUMED_OK, which specifically
# means continuity was verified), and "policy/metadata explicitly
# refused an attempt" (RECOVERY_BLOCKED -- e.g. auto_recovery disabled
# for this session, or REOPEN_METADATA_INCOMPLETE -- persisted here so
# a caller/dashboard sees WHY nothing happened, not just silence).
# RECOVERY_STATE_RESTORING/RESUMED_OK are reused AS-IS for "an attempt
# is actively in flight" / "a real new process was created WITH
# verified conversation continuity" -- the automatic engine's own
# "RECOVERING"/"RECOVERED" vocabulary from the task's own wording maps
# directly onto these two already-real, already-load-bearing values
# (coordinator.py's gate, dashboard.py's display) rather than a
# needless rename of either.
RECOVERY_STATE_PENDING = "RECOVERY_PENDING"
RECOVERY_STATE_DEGRADED = "RECOVERY_DEGRADED"
RECOVERY_STATE_BLOCKED = "RECOVERY_BLOCKED"
# Live-tested against the real Codex CLI (not just a synthetic fixture):
# the base 0.6s window is fine for a simple shell but too short for an
# LLM-backed agent CLI to visibly start responding -- a real send that
# genuinely worked ("pong" came back correctly) was still reported
# unconfirmed because no new output had appeared yet within 0.6s. That is
# the safe failure direction (never a false CONFIRMED), but it is
# needlessly pessimistic for adapters known to need longer (Codex, Claude).
# Applies to *both* the initial check and the post-recovery re-check for
# those adapters only -- every other target keeps the original,
# already-tested 0.6s window unchanged.
RECOVERY_VERIFY_TIMEOUT_SECONDS = 3.0
# P0 Part A: adapters (adapters.py) known to need the wider verification
# window above -- an LLM-backed CLI genuinely takes longer to visibly
# respond than a plain shell. Only affects *timeout*, not whether recovery
# itself is attempted (that is decided per-attempt by the selected
# adapter's own stuck_composer_evidence/safe_recovery_allowed, not by this
# set) -- see _send_text_and_verify_locked.
WIDE_VERIFY_ADAPTERS = {"codex", "claude"}
# P0 Part B: how long a send waits for another process's already-held
# pane lease before giving up and failing safely (PANE_BUSY) -- bounded so
# a request never blocks indefinitely on someone else's send, generous
# enough that a genuinely short-lived, benign race (two callers happening
# to target the same pane moments apart) serializes cleanly instead of
# needlessly failing one of them.
PANE_LEASE_WAIT_SECONDS = 5.0
PANE_LEASE_POLL_INTERVAL_SECONDS = 0.1
# P1 #6: heartbeat renewal for the two expiring holds a send takes -- the
# pane lease (DEFAULT_LEASE_TTL_SECONDS=20) and, when keyed, the
# idempotency claim (stale after 30s, audit.py). Neither was renewed, so a
# send slower than those TTLs -- config-legal on its own: composer grace
# alone may be 30s, before settle, recovery polls and 10s tmux subprocess
# stalls -- silently lost both: another process could take the pane
# mid-send, and a same-key retry reclaimed the claim and dispatched a
# second time. While a send is in progress a heartbeat thread now renews
# both, owner-token checked (lease owner_id / claim_owner, both the
# attempt's correlation_id), every interval below. Renewal is BOUNDED:
# after PANE_LEASE_RENEW_MAX_SECONDS it stops and the holds expire
# naturally, so a genuinely wedged send still frees the pane/key for
# crash recovery instead of holding them forever -- and the owner-checked
# receipt store means even that late caller cannot clobber a newer
# owner's stored receipt.
PANE_LEASE_RENEW_INTERVAL_SECONDS = 5.0
PANE_LEASE_RENEW_MAX_SECONDS = 300.0


def _extract_composer_text(snapshot: list[str]) -> str:
    """Best-effort read of whatever text is currently sitting in the
    composer, for `_send_enter_key_verified_locked`'s own ack-evidence
    check -- that call never typed the text itself (a bare Enter alone),
    so this is the only source for what `adapters.py`'s own
    `submit_ack_evidence`/`_sent_text_echoed` should require an echo of
    during the busy-window race case. An empty/unreadable snapshot
    returns "" (falls back to `_sent_text_echoed`'s own documented
    trivially-true behavior for nothing to attribute -- never raises).

    P0 2026-09-15: this WAS its own "last non-empty line, split on the
    first `'> '`" implementation, with `submit_flow.extract_composer_text`
    a second one that "mirrored" it by comment. Against a real Claude pane
    BOTH returned the footer (`⏵⏵ auto mode on ...`) instead of the
    prompt, because the real composer marker is followed by U+00A0 and
    neither reader normalised it -- so the echo this function exists to
    supply was footer chrome that CHANGES the moment Claude starts
    working, and a genuinely accepted submit could never be confirmed.
    See composer.py's module docstring for the captured pane and the full
    list of decisions that were being made against UI furniture. There is
    now exactly ONE reader and both call sites delegate to it; keeping two
    in sync by comment is what let them drift."""
    return composer.extract(snapshot)


def _codex_composer_buffer_complete(snapshot: list[str], text: str) -> bool:
    """Recognize Codex's own bracketed-paste acknowledgement.

    Codex intentionally replaces a long pasted draft with
    ``[Pasted Content N chars]`` instead of rendering all text.  That marker
    is stronger than a viewport substring check and is the only long-buffer
    shortcut accepted by the verified-submit path; pager/unknown output does
    not qualify.
    """
    rows = _codex_live_composer_rows(snapshot)
    if rows is None:
        return False
    if _codex_draft_tail_in_live_composer(snapshot, text):
        return True
    visible = " ".join(rows)
    match = re.search(r"\[Pasted Content\s+(\d+)\s+chars\]", visible, re.IGNORECASE)
    return bool(match and int(match.group(1)) == len(text))


# How much of the draft's END must be visible to prove the whole injection
# landed. Whitespace is ignored, so word-wrap and continuation indent cannot
# break the match.
CODEX_DRAFT_TAIL_CHARS = 64


def _codex_live_composer_rows(snapshot: list[str]) -> list[str] | None:
    """Rows from the last composer marker down, or None when that marker
    is scrollback of an already-submitted turn rather than the live input."""
    marker_indexes = [index for index, line in enumerate(snapshot)
                      if re.match(r"^\s*[>›]\s*", line.strip())]
    if not marker_indexes:
        return None
    last_marker = marker_indexes[-1]
    after = snapshot[last_marker + 1:]
    if any(re.search(r"SUBMITTED\[", line, re.IGNORECASE) for line in after):
        return None
    if (not _codex_followup_queue_prompt_present(snapshot)
            and any(re.search(r"esc to interrupt", line, re.IGNORECASE) for line in after)):
        return None
    return [re.sub(r"^\s*[>›]\s*", "", snapshot[last_marker].strip()), *after]


def _codex_draft_tail_in_live_composer(snapshot: list[str], text: str) -> bool:
    """The END of this draft is visible inside the live composer.

    A long multi-line prompt is word-wrapped and Codex only shows the
    composer's last rows, so the prefix scrolls out of view (live incident
    2026-09-28, queue task 34afa005: prefix-only checks never matched, the
    verified path never sent Enter and the prompt sat unsent for ~50 min).
    Injection is ordered, so seeing the tail after the live marker proves
    the whole buffer landed and is still unsubmitted.
    """
    tail = "".join(text.split())[-CODEX_DRAFT_TAIL_CHARS:]
    if not tail:
        return False
    rows = _codex_live_composer_rows(snapshot)
    return rows is not None and tail in "".join("".join(rows).split())


def _codex_followup_queue_prompt_present(snapshot: list[str]) -> bool:
    """Codex exposes this affordance when a working turn can queue input."""
    return bool(re.search(r"\btab\s+to\s+queue\s+message\b", " ".join(snapshot), re.IGNORECASE))


def _codex_followup_queued(snapshot: list[str]) -> bool:
    """Positive evidence that a Tab queue action was consumed by Codex."""
    return bool(re.search(r"\bqueued\s+follow[- ]up\s+inputs?\b", " ".join(snapshot), re.IGNORECASE))


def _has_embedded_newline(text: str) -> bool:
    """Does this payload carry a line terminator a tty would act on?

    Both spellings count: a lone "\\r" is Enter to a pty just as much as
    "\\n" is, so a caller that normalised its script to CRLF -- or to bare
    CR -- must not slip past the guard that rejects "\\n"."""
    return "\n" in text or "\r" in text


_CLAUDE_PASTE_PLACEHOLDER = re.compile(r"\[Pasted text #\d+")


def _composer_still_holds_prompt(before: ComposerSnapshot, after: ComposerSnapshot,
                                 text: str) -> bool:
    """True when the composer read AFTER Enter is a real draft that is still
    our prompt: its prefix, the draft seen before Enter, or Claude's
    ``[Pasted text #N ...]`` placeholder for a long paste. UNKNOWN/EMPTY
    composers never veto -- only positive evidence of a pending draft does.
    """
    if not after.has_draft:
        return False
    if text and draft_contains(after, text):
        return True
    if before.has_draft and draft_contains(after, before.draft_text):
        return True
    return bool(_CLAUDE_PASTE_PLACEHOLDER.search(after.draft_text))


def _codex_draft_in_composer(snapshot: list[str], text: str) -> bool:
    """Return true only when this submission is still in Codex's composer.

    A plain text search is intentionally insufficient: Codex scrollback can
    contain the same prompt prefix and a stale ``Working`` footer can belong
    to an earlier turn.  The composer marker (``>``/``›``) plus either the
    submitted text prefix or Codex's bracketed-paste marker is the stronger
    per-attempt signal used to suppress false ACKs.
    """
    normalized_prefix = " ".join(text.split())[:80]
    marker_indexes = [index for index, line in enumerate(snapshot)
                      if re.match(r"^\s*[>›]\s*", line.strip())]
    if not marker_indexes:
        return False
    # A submitted Codex turn may leave the historical `> prompt` line in
    # scrollback.  It is not the live composer when a submission/working
    # result follows it; only the last active marker can be the draft.
    last_marker = marker_indexes[-1]
    queue_prompt = _codex_followup_queue_prompt_present(snapshot)
    if any(re.search(r"SUBMITTED\[", line, re.IGNORECASE)
           for line in snapshot[last_marker + 1:]):
        return False
    if (not queue_prompt and any(re.search(r"esc to interrupt", line, re.IGNORECASE)
                                 for line in snapshot[last_marker + 1:])):
        return False
    # Ink wraps a long Codex draft onto physical pane rows without repeating
    # the composer glyph. The complete prompt is already durable in the
    # SubmissionStore, so match its bounded leading prefix across those rows
    # instead of requiring the full buffer to fit on one captured line.
    composer_rows: list[str] = []
    for offset, line in enumerate(snapshot[last_marker:last_marker + 10]):
        stripped = line.strip()
        if offset == 0:
            stripped = re.sub(r"^[>›]\s*", "", stripped)
        elif (not stripped or re.match(r"^[>›]\s*", stripped)
              or re.search(r"SUBMITTED\[|esc to interrupt|tab to queue message", stripped, re.IGNORECASE)):
            if not stripped:
                continue
            break
        composer_rows.append(stripped)
    body = " ".join(" ".join(row.split()) for row in composer_rows)
    if normalized_prefix and normalized_prefix in body:
        return True
    # A pane can hard-wrap in the middle of a word, where inserting a
    # separator would make the logical prefix differ. Compare a bounded
    # whitespace-free form as well; the first 80 non-whitespace characters
    # remain tied to the exact prompt stored on this submission row.
    compact_prefix = "".join(text.split())[:80]
    if compact_prefix and compact_prefix in "".join(body.split()):
        return True
    match = re.search(r"\[Pasted Content\s+(\d+)\s+chars\]", body, re.IGNORECASE)
    if match and int(match.group(1)) >= len(text):
        return True
    # The prefix itself may have scrolled out of a tall draft's viewport.
    return _codex_draft_tail_in_live_composer(snapshot, text)


def _codex_composer_marker_present(snapshot: list[str]) -> bool:
    """Whether a live-looking Codex composer marker remains in the pane."""
    markers = [index for index, line in enumerate(snapshot)
               if re.match(r"^\s*[>›]\s*", line.strip())]
    if not markers:
        return False
    last = markers[-1]
    body = re.sub(r"^\s*[>›]\s*", "", snapshot[last].strip()).strip()
    if not body or body.casefold().startswith("ask codex to do anything"):
        return False
    return not any(re.search(r"SUBMITTED\[|esc to interrupt", line, re.IGNORECASE)
                   for line in snapshot[last + 1:])


class _RedactionTelemetry:
    """Counts, never content.

    Exists so an operator can answer "is the redactor firing, and on what
    kind of thing" without anything ever recording the value it fired on.
    Rule NAMES are counted; matched text is not touched.
    """

    def __init__(self) -> None:
        self.calls = 0
        self.with_redactions = 0
        self.total_redactions = 0
        self.credential_file_hits = 0
        self.rule_hits: dict[str, int] = {}
        self.rule_errors: dict[str, int] = {}

    def observe(self, report: dict[str, Any]) -> None:
        self.calls += 1
        redactions = int(report.get("redactions") or 0)
        if redactions:
            self.with_redactions += 1
            self.total_redactions += redactions
        self.credential_file_hits += int(report.get("credential_files") or 0)
        for name, count in (report.get("rules") or {}).items():
            self.rule_hits[name] = self.rule_hits.get(name, 0) + int(count)
        for entry in report.get("errors") or []:
            self.rule_errors[str(entry)] = self.rule_errors.get(str(entry), 0) + 1

    def snapshot(self) -> dict[str, Any]:
        return {"calls": self.calls, "responses_with_redactions": self.with_redactions,
                "total_values_redacted": self.total_redactions,
                "credential_file_references": self.credential_file_hits,
                "by_rule": dict(sorted(self.rule_hits.items())),
                "rule_errors": dict(sorted(self.rule_errors.items()))}


_REDACTION_TELEMETRY = _RedactionTelemetry()


def redaction_telemetry() -> dict[str, Any]:
    """Process-wide redaction counters. Contains no secret, by construction:
    it only ever stores rule names and integers."""
    return _REDACTION_TELEMETRY.snapshot()


def _public_report(report: dict[str, Any]) -> dict[str, Any]:
    """The part of a redaction report that is safe to put in a response."""
    return {"redacted": bool(report.get("redactions") or report.get("credential_files")),
            "values_redacted": int(report.get("redactions") or 0),
            "credential_file_references": int(report.get("credential_files") or 0),
            "rules": dict(sorted((report.get("rules") or {}).items())),
            "rules_skipped": len(report.get("errors") or [])}


def _redacted_capture(lines: "list[str]") -> str:
    """Redact a block of pane text for any field that is not `tail.output`.

    Shares one implementation with the tail so a rule added in one place
    cannot be missing from the other -- the way `last_output` and `output`
    drifting apart would produce a response that redacts a secret in one
    field and prints it in the next.
    """
    text, report = redact_output("\n".join(lines))
    _REDACTION_TELEMETRY.observe(report)
    marker = redaction_marker(report)
    return text + ("\n" + marker if marker else "")








class TerminalService:
    def __init__(self, config: AppConfig, tmux: SessionBackend | None = None,
                 bindings: BindingStore | None = None,
                 audit: AuditStore | None = None,
                 grants: SessionGrantStore | None = None,
                 leases: PaneLeaseStore | None = None,
                 killed_sessions: KilledSessionStore | None = None,
                 session_registry: SessionRegistryStore | None = None,
                 session_knowledge: SessionKnowledgeStore | None = None,
                 registry_node_id: str | None = None) -> None:
        # `tmux` accepts ANY SessionBackend (session_backend.py) -- a
        # TmuxClient (the default, Linux) or a WindowsSessionBackend
        # (windows_backend.py, injected explicitly by windows_agent.py).
        # Every permission/audit/redaction/kill-reopen-metadata/reliable-
        # submission behavior below is written entirely in terms of that
        # narrow, already-generic surface and runs completely unchanged
        # regardless of which backend this is -- see session_backend.py's
        # own module docstring for why.
        # This node's canonical id, when the caller knows it. Set BEFORE any
        # store is touched: everything below keys the durable session registry
        # off it, including the legacy-duplicate migration at the end of this
        # constructor.
        #
        # The class attribute it shadows reads TERMINAL_MCP_LOCAL_NODE_ID at
        # import time, which is right for the controller (a server process
        # started from a unit that sets it) and WRONG for a node agent: the
        # agent is told its id on the command line (`--node-id hp-linux`) and
        # its environment frequently does not carry the variable at all. It
        # then wrote every session row under the placeholder `local` while
        # believing itself to be hp-linux -- and on a host running BOTH a
        # controller and an agent against the SAME session_registry.db, that
        # re-created the legacy-ownership rows the migration had just retired,
        # within seconds, on every listing pass. Measured on the canonical
        # controller: 28 rows retired at 15:36:11, all 28 ACTIVE again under
        # `local` by 15:38:52.
        if registry_node_id and registry_node_id.strip():
            self.REGISTRY_LOCAL_NODE_ID = registry_node_id.strip()
        self.config = config
        self.tmux = tmux or TmuxClient()
        self.bindings = bindings or BindingStore()
        self.audit = audit or AuditStore()
        self.grants = grants or SessionGrantStore()
        # Kill/Reopen reopen-metadata store -- see killed_sessions.py and
        # terminal_kill_session/terminal_reopen_session below.
        self.killed_sessions = killed_sessions or KilledSessionStore()
        # session_reconciler.LifecycleStore, resolved lazily on the first
        # delete so an import-time server build never creates a state file.
        self.lifecycle_store: Any = None
        # Persistent Session Registry -- durable record of every session
        # ever discovered/created, independent of the tmux/Windows-backend
        # process's own lifetime (session_registry.py's own module
        # docstring has the full rationale/design). This process's own
        # node has no name from its own point of view -- REGISTRY_LOCAL_
        # NODE_ID is a private, per-process convention (mirrors
        # controller.py's LOCAL_NODE_ID); a controller merging this with
        # other nodes' registries rewrites it to that node's real id,
        # exactly like it already does for plain session rows.
        self.session_registry = session_registry or SessionRegistryStore()
        # Controller identity migration, once per process start. Naming this
        # controller (TERMINAL_MCP_LOCAL_NODE_ID) changed the node id every
        # later reconcile writes but could not change rows already written, so
        # a live session can hold two ACTIVE rows -- one under the legacy
        # `local` placeholder, one under the canonical id -- and the stale half
        # keeps being re-projected into the fleet registry as an object owned
        # by a node that does not exist. This retires ONLY the provable
        # duplicates; a unique legacy session is never moved or dropped. See
        # SessionRegistryStore.retire_legacy_local_duplicates.
        try:
            repair = self.session_registry.retire_legacy_local_duplicates(
                self.REGISTRY_LOCAL_NODE_ID)
            if repair.get("retired") or repair.get("kept_unique"):
                _log.info("session-registry identity migration: retired=%s kept_unique=%s",
                          repair.get("retired"), repair.get("kept_unique"))
        except Exception:  # noqa: BLE001 -- never block startup on a migration
            _log.exception("session-registry identity migration failed -- rows left unchanged")
        # Session Knowledge Store -- durable, searchable record of every
        # session's REAL (redacted) output, distinct from the registry
        # above (which tracks identity/lifecycle, not content). See
        # session_knowledge.py's own module docstring for the full
        # design; capture itself is wired into the exact same reconcile
        # pass as the registry (_capture_session_knowledge below).
        self.session_knowledge = session_knowledge or SessionKnowledgeStore()
        # P0 Part B: durable, cross-process pane lease -- defaults to the
        # shared on-disk store (same file for every TerminalService in
        # every process on this host, HTTP/STDIO/dashboard/Supervisor
        # alike) unless a caller injects an isolated one (tests). See
        # lease.py for why this exists on top of _pane_locks below, which
        # only ever serializes *within this one process*.
        self.leases = leases or PaneLeaseStore()
        self._pane_locks = PaneLockRegistry()
        # Session create/detach/delete -- see lifecycle.py's module
        # docstring for why this is composed here rather than folded into
        # this already-large class: one small, independently-testable
        # object, shared by both the dashboard routes and the MCP tools.
        self.lifecycle = SessionLifecycleService(
            config, self.tmux, input_authorized=lambda name: self._input_authorized(name)[0])
        # Durable Codex submission FSM. It is deliberately separate from
        # input_audit: audit rows redact prompt text, while recovery needs a
        # private, 0600 local record to prove that a retry must never
        # re-inject the prompt. All front doors share this TerminalService.
        self.submissions = SubmissionStore(self.audit.path.with_name("prompt_submissions.db"))
        watchdog_config = WatchdogConfig(
            poll_interval_seconds=config.submit_watchdog.poll_interval_seconds,
            timeout_seconds=config.submit_watchdog.timeout_seconds,
            # Two distinct knobs -- see WatchdogConfig. Binding BOTH to
            # max_total_enters made submit_watchdog.max_enter_attempts dead
            # config and silently raised the foreground per-call Enter budget
            # from the contract's 2 to 6.
            max_enter_attempts=config.submit_watchdog.max_enter_attempts,
            max_total_enters=config.submit_watchdog.max_total_enters,
            retry_agent_types=frozenset(config.submit_watchdog.retry_agent_types),
        )
        self.submit_watchdog = VerifiedSubmitWatchdog(self.submissions, watchdog_config)
        self.submission_sweeper = SubmissionSweeper(
            self.submissions, self.recover_submission,
            interval_seconds=config.submit_watchdog.sweeper_interval_seconds,
            ttl_seconds=config.submit_watchdog.ttl_seconds,
        )

    def start_submission_sweeper(self) -> None:
        self.submission_sweeper.start()

    def stop_submission_sweeper(self) -> None:
        self.submission_sweeper.stop()

    def recover_submission(self, record: Submission) -> None:
        """Reconcile a durable in-flight Codex submission without injection."""
        if record.agent_type != "codex":
            # Claude and unknown agents are single-submit by policy.  A
            # durable row must never turn the background sweeper into a later
            # Enter sender for those backends.
            self.submissions.update(record.submission_id, ack_state=ACK_STUCK,
                                    evidence="single_submit_policy_no_retry")
            return
        info = self.tmux.get_session(record.session)
        if info is None or (info.pane_current_command or "").casefold() != "codex":
            self.submissions.update(record.submission_id, ack_state=ACK_NODE_UNAVAILABLE,
                                    evidence="session_or_codex_not_available",
                                    last_action="node_unavailable", stop_reason="NODE_UNAVAILABLE")
            return
        adapter = select_adapter(info.pane_current_command or "")
        baseline = self.tmux.capture_lines(record.session, SEND_VERIFY_LINES)

        def capture() -> list[str]:
            return self.tmux.capture_lines(record.session, SEND_VERIFY_LINES)

        def send_enter() -> None:
            self.tmux.send_keys(record.session, ["Enter"])

        def evidence(lines: list[str], current: Submission) -> tuple[str, str]:
            if adapter.identify_target_state(lines) == "waiting":
                return "PAGER", "approval_or_pager_visible"
            # The sweeper is allowed to activate only a still-idle composer.
            # Once Codex exposes its running indicator after the first Enter,
            # the task may already have started even if a queued composer is
            # also visible. Stop recovery before inspecting that draft.
            if current.enter_count > 0 and adapter.identify_target_state(lines) == "running":
                return ACK_RUNNING, "execution_evidence_after_first_enter"
            if _codex_draft_in_composer(lines, record.prompt):
                return "COMPOSER", "draft_still_in_composer"
            if (current.enter_count > 0 and _codex_draft_in_composer(baseline, record.prompt)
                    and not _codex_composer_marker_present(lines)):
                return (ACK_RUNNING if adapter.identify_target_state(lines) == "running" else ACK_ACCEPTED,
                        "composer_cleared_after_enter")
            if not _codex_composer_buffer_complete(lines, record.prompt):
                return "INCOMPLETE", "composer_buffer_not_fully_observed"
            if adapter.submit_ack_evidence(baseline, lines, record.prompt):
                return (ACK_RUNNING if adapter.identify_target_state(lines) == "running" else ACK_ACCEPTED,
                        "adapter_execution_evidence")
            return "COMPOSER", "draft_still_in_composer"

        self.submit_watchdog.run(record.submission_id, capture=capture, send_enter=send_enter,
                                 evidence=evidence, inject=None, max_new_enters=1)

    # Private, per-process convention for this TerminalService's OWN node
    # in the Persistent Session Registry -- see session_registry.py's own
    # module docstring and this class's __init__ comment on
    # self.session_registry for why this is never this node's real,
    # controller-assigned id.
    # Keep legacy single-host behavior by default, but align the durable
    # session registry with the controller's configured fleet identity when
    # a self-hosted controller is explicitly named (for example hp-linux).
    #
    # This is the FALLBACK only. A caller that actually knows this node's id
    # passes `registry_node_id=` to __init__, which shadows this per instance
    # -- the node agent does exactly that with its own `--node-id`, because
    # the environment variable is a controller convention the agent's own
    # process usually never sees.
    REGISTRY_LOCAL_NODE_ID = os.environ.get("TERMINAL_MCP_LOCAL_NODE_ID", "local").strip() or "local"

    def _reconcile_session_registry(self, items: list[Any], grants_by_session: dict[str, SessionGrant]) -> None:
        """Called from terminal_list_sessions/dashboard_list_sessions --
        the ONE place this runs, reusing the exact tmux.list_sessions()
        result those methods already fetched (zero extra tmux calls).
        Upserts an ACTIVE record for every currently-live session, then
        marks any record that WAS active but isn't in `items` this time
        as MISSING -- the reconcile loop the whole registry depends on to
        ever notice a session vanished (a tmux-server restart, an out-of-
        band kill) rather than just silently going stale forever.

        Never raises: a real, currently-broken git binary or an
        unreadable cwd must never break session listing itself, which is
        the one path that has to stay usable no matter what (an operator
        reading `tmux ls`-equivalent data should never be blocked by a
        registry bug)."""
        try:
            seen: set[str] = set()
            bindings_by_session: dict[str, list[str]] = {}
            for binding in self.bindings.list():
                bindings_by_session.setdefault(binding.session, []).append(binding.name)
            # NOTE: a discovery pass deliberately records no launch_command.
            # agent_type below is an OBSERVATION of what the pane is running;
            # turning that into "here is how to recreate this session" is how
            # sessions the controller never launched came to look exactly like
            # ones it did, which auto-recovery then acted on. Provenance is
            # recorded explicitly at create time instead -- see
            # session_registry's created_by_controller column.
            # ONE transaction for the whole pass, not four sqlite connections
            # per session. Measured live on hp-linux (39 sessions): the
            # per-session form cost 156 connections and 3s of sqlite time
            # unloaded, 12-16s under concurrent controller load -- and every
            # fleet listing, including the task router's own candidate
            # collection, paid it on every call. Same SQL, same preserve
            # rules, same drop-event close-out; see upsert_seen_many.
            batch: list[dict[str, Any]] = []
            for item in items:
                seen.add(item.name)
                grant = grants_by_session.get(item.name)
                cwd = None
                if item.pane_current_path:
                    resolved, error = resolve_cwd(item.pane_current_path, self.config)
                    if error is None:
                        cwd = str(resolved)
                agent_type = self._classify_agent_type(item.pane_current_command)
                batch.append({
                    "session_name": item.name,
                    "backend_type": self._registry_backend_type(),
                    "cwd": cwd, "agent_type": agent_type, "launcher_type": agent_type,
                    "read_granted": bool(grant and grant.read_enabled),
                    "input_granted": bool(grant and grant.input_enabled),
                    "binding_names": tuple(bindings_by_session.get(item.name, ())),
                    # Which tmux instance this snapshot saw: lets the registry
                    # refuse to revive an instance deleted after the snapshot
                    # was taken (session_registry._stale_sighting_of_tombstone).
                    "identity": instance_identity(getattr(item, "session_id", None),
                                                  getattr(item, "created_epoch", None)),
                    "created_epoch": getattr(item, "created_epoch", None),
                })
            # Watchdog: every session in this batch is seen ACTIVE right now,
            # so `mark_recovered` closes out any unrecovered drop event for
            # them in the same transaction -- what the per-session
            # mark_drop_events_recovered_for call did, in one bounded UPDATE.
            self.session_registry.upsert_seen_many(self.REGISTRY_LOCAL_NODE_ID, batch)
            vanished = self.session_registry.mark_missing(self.REGISTRY_LOCAL_NODE_ID, seen)
            # Watchdog (task: "theo dõi và noti session rớt đột ngột"): a
            # session that WAS active and is gone now, with no explicit
            # Kill ever having touched it (terminal_kill_session records
            # via mark_killed, never reaches mark_missing for the session
            # it killed) -- exactly "dropped unexpectedly". Recorded here,
            # not raised/logged only, so the dashboard/MCP tools can list
            # and act on it even long after this one reconcile pass.
            for name in vanished:
                record = self.session_registry.get(self.REGISTRY_LOCAL_NODE_ID, name)
                detail = None
                if record is not None:
                    detail = f"cwd={record.cwd or 'unknown'} agent_type={record.agent_type or 'unknown'}"
                self.session_registry.record_drop_event(
                    self.REGISTRY_LOCAL_NODE_ID, name, "session_missing", detail=detail)
        except Exception:  # noqa: BLE001 -- see docstring: never let a registry bug break listing itself
            pass

    def _registry_backend_type(self) -> str:
        # tmux.py's TmuxClient has a `.binary` attribute; windows_backend.py's
        # WindowsSessionBackend does not (see webterm.py's own identical
        # dispatch pattern) -- reused here rather than a new isinstance
        # check against a class this module would otherwise never import.
        return "tmux" if hasattr(self.tmux, "binary") else "windows_pty"

    # -- Session Knowledge Store: capture --------------------------------

    def _knowledge_raw_dir(self) -> Path:
        return self.session_knowledge.path.parent / "raw"

    def _knowledge_log_path(self, session_name: str, instance_id: str) -> Path:
        safe_instance = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in instance_id)
        return self._knowledge_raw_dir() / f"{session_name}__{safe_instance}.log"

    def _capture_session_knowledge(self, items: list[Any]) -> None:
        """Called from the SAME reconcile pass as _reconcile_session_
        registry (terminal_list_sessions/dashboard_list_sessions) -- zero
        extra tmux/backend calls beyond what those already fetched for
        `items`. One session's capture failing (a broken git binary, an
        unreadable pipe-pane log file, a permission error on the raw dir)
        must never break listing itself or stop any OTHER session's
        capture -- each iteration is independently guarded.

        SAFETY BOUNDARY #1, load-bearing (a real, RECURRING incident
        caught live during this feature's own development, not
        hypothetical -- see config.py's own SessionKnowledgeConfig
        docstring): disabled entirely unless config.session_knowledge.
        enabled is explicitly True. capture has a REAL, externally-
        visible side effect on the actual tmux pane (`pipe-pane`) for
        EVERY session terminal_list_sessions/dashboard_list_sessions ever
        sees -- including every OTHER real, currently-attended session
        sharing this same host's tmux server, which this process/config
        had nothing to do with creating. A single opt-in flag is the only
        boundary that holds regardless of how any given config's own
        session_lifecycle.allowed_cwd_roots happens to be set (SAFETY
        BOUNDARY #2 below is real defense-in-depth, but was NOT
        sufficient by itself: it only protects against configs whose
        allowed roots are narrow, and plenty of legitimate configs
        -- most test fixtures included -- fall back to the caller's own
        home directory, which routinely also contains other real,
        unrelated sessions' own cwd.

        SAFETY BOUNDARY #2: a session is only ever captured if its OWN
        cwd resolves inside THIS config's session_lifecycle.allowed_cwd_
        roots (the same resolve_cwd() gate kill/reopen-metadata capture
        already uses) -- a session whose cwd can't be positively
        confirmed as "inside what this process manages" is never piped,
        never touched, only ever still visible in the plain listing
        exactly as before this feature existed."""
        if not self.config.session_knowledge.enabled:
            return
        is_tmux = hasattr(self.tmux, "binary")
        for item in items:
            try:
                if not item.pane_current_path:
                    continue
                resolved, error = resolve_cwd(item.pane_current_path, self.config)
                if error is not None:
                    continue
                cwd = str(resolved)
                identity = SessionIdentity.from_session_info(item)
                instance_id = make_instance_id(
                    session_id=identity.session_id or "-", pane_id=identity.pane_id or "-",
                    created_epoch=identity.created_epoch)
                agent_type = self._classify_agent_type(item.pane_current_command)
                self.session_knowledge.ensure_meta(
                    self.REGISTRY_LOCAL_NODE_ID, item.name, instance_id, cwd=cwd,
                    agent_type=agent_type, backend_type=self._registry_backend_type(),
                    lifecycle_state="ACTIVE")
                if is_tmux:
                    self._capture_tmux_knowledge(item.name, instance_id)
                else:
                    self._capture_windows_knowledge(item.name, instance_id)
            except Exception:  # noqa: BLE001 -- capture must never break listing (same posture as the registry reconcile above)
                continue

    def _start_knowledge_capture_for_new_session(self, name: str) -> None:
        """Called once, right after terminal_create_session's own
        lifecycle.create() succeeds -- see that call site's own comment
        for why this can't wait for the next reconcile pass. A plain,
        direct equivalent of one _capture_session_knowledge iteration for
        exactly this one, brand-new session (there is nothing to
        duplicate: this session has never been captured before). The
        same allowed_cwd_roots gate as _capture_session_knowledge applies
        here too -- lifecycle.create() itself already only ever creates a
        session inside an allowed root, so this should always resolve;
        kept as defense-in-depth, never assumed.

        Real, documented tmux race handled here with a short bounded
        retry (never a blind sleep): immediately after `new-session`,
        tmux can briefly still report #{pane_current_path} as the PARENT
        tmux binary's own cwd (e.g. this server process's own cwd), not
        yet the `-c <cwd>` this session was actually created with -- a
        one-shot read at exactly this moment caught that stale value live
        (resolve_cwd correctly refusing it as outside allowed_cwd_roots,
        since the SERVER's own cwd is usually not itself an allowed
        session root) and silently skipped capture entirely. Retried a
        few times, briefly, rather than immediately giving up -- a
        session that still hasn't settled after this either genuinely
        has an unusual cwd or will simply pick up capture on the next
        ordinary reconcile pass instead."""
        if not self.config.session_knowledge.enabled:
            return
        info = None
        cwd: str | None = None
        for _attempt in range(5):
            info = self.tmux.get_session(name)
            if info is not None and info.pane_current_path:
                resolved, error = resolve_cwd(info.pane_current_path, self.config)
                if error is None:
                    cwd = str(resolved)
                    break
            time.sleep(0.1)
        if info is None or cwd is None:
            return
        identity = SessionIdentity.from_session_info(info)
        instance_id = make_instance_id(session_id=identity.session_id or "-", pane_id=identity.pane_id or "-",
                                       created_epoch=identity.created_epoch)
        self.session_knowledge.ensure_meta(
            self.REGISTRY_LOCAL_NODE_ID, name, instance_id, cwd=cwd,
            agent_type=self._classify_agent_type(info.pane_current_command),
            backend_type=self._registry_backend_type(), lifecycle_state="ACTIVE")
        if hasattr(self.tmux, "binary"):
            self._capture_tmux_knowledge(name, instance_id)
        else:
            self._capture_windows_knowledge(name, instance_id)

    def _capture_tmux_knowledge(self, session_name: str, instance_id: str) -> None:
        cursor_raw = self.session_knowledge.get_cursor(self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id)
        if cursor_raw is None:
            # First capture ever for this instance (requirement #9,
            # backfill): pipe-pane only ever sees FUTURE bytes -- for a
            # session that already existed before this feature started
            # watching it (or before this code was deployed at all), the
            # best available prior context is whatever's CURRENTLY on
            # screen right now. One best-effort snapshot, explicitly
            # marked provenance=backfilled (never conflated with live
            # capture), before live pipe-pane capture takes over from
            # here on.
            try:
                backfill_lines = self.tmux.capture_lines(session_name, self.config.max_capture_lines)
                if backfill_lines:
                    self.session_knowledge.append_output(
                        self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id,
                        "\n".join(backfill_lines), source="backfilled")
            except Exception:  # noqa: BLE001 -- backfill is best-effort, never blocks live capture from starting
                pass
        log_path = self._knowledge_log_path(session_name, instance_id)
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.tmux.ensure_output_capture(session_name, str(log_path))
        cursor = int(cursor_raw) if cursor_raw else 0
        try:
            size = log_path.stat().st_size
        except OSError:
            return  # pipe-pane just started, nothing flushed to disk yet -- try again next reconcile pass
        if size <= cursor:
            return  # nothing new (or the file was truncated/replaced -- never read backwards)
        # Bounded per call (matches session_knowledge's own per-chunk cap
        # philosophy) -- a session that produced an enormous amount of
        # output between two reconcile passes gets captured over several
        # passes rather than one huge blocking read.
        max_read_bytes = 1_000_000
        with open(log_path, "rb") as fh:
            fh.seek(cursor)
            data = fh.read(max_read_bytes)
        new_cursor = cursor + len(data)
        text = strip_ansi(data.decode("utf-8", errors="replace"))
        self.session_knowledge.append_output(self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id, text)
        self.session_knowledge.set_cursor(self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id, str(new_cursor))

    def _capture_windows_knowledge(self, session_name: str, instance_id: str) -> None:
        reader = getattr(self.tmux, "read_new_output", None)
        if reader is None:
            return
        cursor_raw = self.session_knowledge.get_cursor(self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id)
        cursor = int(cursor_raw) if cursor_raw else None
        text, new_cursor, gap = reader(session_name, cursor)
        if gap:
            self.session_knowledge.add_checkpoint(
                self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id, kind="compaction",
                summary="[capture gap] some output was evicted from the live buffer before it "
                        "could be captured -- capture polling fell behind the session's own output rate")
        if text:
            self.session_knowledge.append_output(self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id, text)
        self.session_knowledge.set_cursor(self.REGISTRY_LOCAL_NODE_ID, session_name, instance_id, str(new_cursor))

    def _knowledge_read_authorized(self, node_id: str, session_name: str) -> bool:
        """Requirement #11 (History tuân theo read permission hiện tại):
        a REMOTE node's knowledge is never checked against THIS process's
        own grants store at all (see controller.py's own routing for
        cross-node reads) -- only ever reachable for a node this process
        IS that node for."""
        if node_id != self.REGISTRY_LOCAL_NODE_ID:
            return False
        return self._read_authorized(session_name)

    def terminal_knowledge_search(self, query: str, *, session_name: str | None = None,
                                  project: str | None = None, since: str | None = None,
                                  until: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Full-text search over this node's own captured output --
        results are filtered down to sessions the CALLER currently has
        effective read access to (never exposes a restricted session's
        content just because it matched a search term)."""
        if (permission_error := require_read(self.config)) is not None:
            return {"error": permission_error}
        raw = self.session_knowledge.search(
            query, node_id=self.REGISTRY_LOCAL_NODE_ID, session_name=session_name,
            project=project, since=since, until=until, limit=limit * 2)
        results = [row for row in raw if self._knowledge_read_authorized(row["node_id"], row["session_name"])][:limit]
        return {"query": query, "results": results, "untrusted_output": True, "untrusted_fields": ["results"]}

    def terminal_knowledge_timeline(self, session_name: str, *, since: str | None = None,
                                    until: str | None = None, limit: int = 200) -> dict[str, Any]:
        if error := self._guard(session_name):
            return error
        chunks = self.session_knowledge.timeline(
            self.REGISTRY_LOCAL_NODE_ID, session_name, since=since, until=until, limit=limit)
        return {
            "session": session_name,
            "chunks": [{"seq": c.seq, "captured_at": c.captured_at, "text": c.text, "source": c.source}
                      for c in chunks],
            "untrusted_output": True, "untrusted_fields": ["chunks"],
        }

    def terminal_knowledge_recover(self, session_name: str) -> dict[str, Any]:
        """"Restore context" (task item 7) -- an honest recovery BRIEF
        (checkpoint + recent real output + repo metadata), never a claim
        that the old process/RAM is being resurrected (recovered_process
        is always False -- see session_knowledge.py's own recovery_brief
        docstring). Read-permission-gated exactly like every other read
        here, deliberately even for a session that's already gone/killed
        (a killed session's own history is exactly what this is for)."""
        if error := self._guard(session_name):
            return error
        brief = self.session_knowledge.recovery_brief(self.REGISTRY_LOCAL_NODE_ID, session_name)
        if brief is None:
            return {"error": "NO_KNOWLEDGE_FOUND", "session": session_name,
                    "reason": "no captured output for this session on this node"}
        return {"session": session_name, **brief}

    def terminal_knowledge_checkpoint(self, session_name: str, summary: str) -> dict[str, Any]:
        """A MANUAL checkpoint -- a human/agent explicitly marking "this
        is worth remembering", independent of the automatic compaction
        checkpoints session_knowledge.py's own retention already creates.
        Requires INPUT authorization (not just read) -- a checkpoint is a
        write, even though it never touches the session's own process."""
        if error := self._input_guard(session_name):
            return error
        meta = self.session_knowledge.get_meta(self.REGISTRY_LOCAL_NODE_ID, session_name)
        if meta is None:
            return {"error": "NO_KNOWLEDGE_FOUND", "session": session_name}
        checkpoint_id = self.session_knowledge.add_checkpoint(
            self.REGISTRY_LOCAL_NODE_ID, session_name, meta.session_instance_id,
            kind="manual", summary=summary)
        return {"session": session_name, "checkpoint_id": checkpoint_id}

    def _desktop_metadata_for(self, session: str) -> dict[str, Any]:
        """Task item 7 (dashboard: "Desktop visible/Headless"): {} on any
        backend that has no such concept at all (tmux -- duck-typed via
        the same `get_desktop_metadata` presence check every other cross-
        backend dispatch in this file already uses, never an isinstance
        against a class this module doesn't import), never raises."""
        getter = getattr(self.tmux, "get_desktop_metadata", None)
        if getter is None:
            return {}
        try:
            return getter(session) or {}
        except Exception:  # noqa: BLE001 -- desktop metadata is informational only, never fatal to a listing
            return {}

    def terminal_desktop_capability(self) -> dict[str, Any]:
        """Session-independent probe (task item 4/6): can a NEW session
        on THIS node even be created with show_on_desktop=True right now
        -- {} on a backend with no such concept (tmux)."""
        getter = getattr(self.tmux, "desktop_capability", None)
        if getter is None:
            return {}
        try:
            return getter() or {}
        except Exception:  # noqa: BLE001
            return {}

    def terminal_show_on_desktop(self, session: str) -> dict[str, Any]:
        """Retroactive "Show on desktop" action (task item 5: a session
        created headless, or whose viewer window was since closed, can be
        shown again) -- attaches a NEW viewer to the SAME already-running
        process, never a second shell. Goes through the exact same
        session-existence/permission guard every other session-name-
        taking method here uses; NOT_SUPPORTED on a backend with no such
        concept at all (tmux) rather than a confusing generic error."""
        if error := self._guard(session):
            return error
        action = getattr(self.tmux, "show_on_desktop", None)
        if action is None:
            return {"error": "NOT_SUPPORTED", "session": session,
                    "reason": "this session's backend has no desktop-viewer concept"}
        try:
            visible, reason = action(session)
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
        return {"session": session, "visible_window": visible, "visible_reason": reason}

    def resolve_identity(self, session: str) -> SessionIdentity | None:
        try:
            info = self.tmux.get_session(session)
        except TmuxError:
            return None
        return None if info is None else SessionIdentity.from_session_info(info)

    # -- P0 HOTFIX: canonical authorization decisions --------------------
    # A single pair of functions every read/input path in this file (and
    # supervisor.py's session-kind watch()) now goes through, replacing
    # ad-hoc "session_allowed(...) or ..." duplicated separately across
    # _guard/_input_guard/terminal_bind/_resolve_binding/_binding_result/
    # terminal_input_context/terminal_list_sessions/dashboard_list_
    # sessions. Root cause of the live promptflow bug this exists to fix:
    # terminal_list_sessions/dashboard_list_sessions compute "allowed OR
    # granted" for their *display* fields, but every actual read/input
    # tool (terminal_status/terminal_capture/terminal_input_context/
    # terminal_bind/terminal_send_text/terminal_send_keys) gated on
    # session_allowed/input_session_allowed alone via _guard/_input_guard
    # -- a session authorized only via an active dashboard grant (never
    # in the static config.yaml whitelist, which is the entire point of a
    # grant) reported read_allowed=true/input_allowed=true in the list
    # response while every actual operation still returned ACCESS_DENIED.
    # These two functions are now the ONLY place that decision is made;
    # every call site below defers to them rather than re-deriving it.

    def _read_authorized_with_grant(self, session: str, grant: SessionGrant | None) -> bool:
        """True iff an explicit grant authorizes reading `session`, or the
        deployment's default access policy does.

        The session-NAME whitelist is deliberately not consulted. It used to
        be the first branch here, and it is what produced the contradictory
        state this replaced: a session could report `allowed=false` (its name
        matched no glob) while `effective_read` was true (a grant said so),
        two fields that look like they must agree and did not. Access is now
        decided by what a user actually granted, plus session_access defaults
        -- never by whether someone happened to name a session "test-foo".

        `grant` is a parameter (rather than looked up here) so a caller
        iterating many sessions (the list endpoints) can pass in one bulk
        SessionGrantStore.list() fetch instead of one query per session.

        Sensitive-worded names are refused outright, grant or no grant, and
        regardless of the default policy: that floor is the one name-based
        rule that survives, because it protects against a session called
        "root-shell" being opened up by a careless default, not against a
        naming convention.
        """
        if not valid_session_name(session):
            return False
        if any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS):
            return False
        if grant is not None:
            return bool(grant.read_enabled)
        return bool(self.config.session_access.default_read)

    def _read_authorized(self, session: str) -> bool:
        return self._read_authorized_with_grant(session, self.grants.get(session))

    def _input_authorized_with_grant(self, session: str, grant: SessionGrant | None, *,
                                     revalidate_identity: bool = True,
                                     current_identity: SessionIdentity | None = None) -> tuple[bool, str | None]:
        """Returns (authorized, specific_error). The hard deny floor
        (session_input_denied_by_pattern) is checked first and can never
        be overridden by a grant -- exactly the same absolute floor
        grant_session_input itself already enforces at grant time, re-
        checked here at use time too (a deny pattern added to config.yaml
        after a grant already exists must still take effect immediately).
        Otherwise: the static input policy OR an active grant whose
        read_enabled AND input_enabled are both true (a read-only grant
        never authorizes input -- matches grant_session_input's own "read
        must already be granted" invariant, and revoking read alone
        already clears input too, see SessionGrantStore.set_read).

        Identity revalidation (P0-2's invariant: a revoked/expired grant
        fails closed immediately, and a same-name-recreated session --
        e.g. after a tmux-server restart -- never inherits an old grant's
        input authorization) now ALWAYS runs, one way or the other:
        `current_identity`, when given, is used directly (zero extra tmux
        cost -- see below); otherwise this resolves it itself via a fresh
        tmux round-trip (`revalidate_identity=False` is kept only as an
        explicit escape hatch for a caller with neither, and should not be
        used for anything that claims to report real access).

        REAL BUG FIXED HERE (found live: a dashboard-granted session named
        "mesflow" reported effective_input=true after this host's tmux
        server was restarted and every session recreated under the same
        names with new session_id/pane_id/created_epoch -- the grant's
        OLD pinned identity no longer matched, so every actual send
        [terminal_send_text, always identity-revalidated] failed with
        IDENTITY_MISMATCH despite the dashboard/terminal_list_sessions
        claiming input was available). Root cause: the list/discovery
        endpoints (terminal_list_sessions/dashboard_list_sessions) used to
        pass revalidate_identity=False outright, skipping the identity
        check entirely "to avoid a tmux subprocess call per granted
        session" -- but every one of those call sites ALREADY has the
        session's current SessionInfo in hand from the same bulk
        tmux.list_sessions() call that produced the row being built, and
        that struct already carries session_id/pane_id/created_epoch, the
        exact fields this check needs -- so passing it in as
        `current_identity` makes the listing identity-aware (and
        therefore truthful: effective_input now means what it says) at
        literally zero extra cost, never a new tmux round-trip."""
        if session_input_denied_by_pattern(session, self.config):
            return False, None
        if not valid_session_name(session):
            return False, None
        if any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS):
            return False, None
        # No session-name whitelist branch here any more -- see
        # _read_authorized_with_grant for why. An explicit grant decides;
        # absent one, the deployment's default policy does. The identity
        # re-validation below is deliberately reached ONLY through a real
        # grant: a default-policy allowance has no pinned identity to
        # compare against, so it cannot claim one.
        if grant is None:
            return bool(self.config.session_access.default_input), None
        if not grant.read_enabled or not grant.input_enabled:
            return False, None
        current = current_identity
        if current is None:
            if not revalidate_identity:
                return True, None
            current = self.resolve_identity(session)
        if current is None or not grant.pinned_session_id:
            return self._stale_pin_fallback(session)
        pinned = SessionIdentity(name=session, session_id=grant.pinned_session_id,
                                 pane_id=grant.pinned_pane_id or "", created_epoch=grant.pinned_created_epoch or 0,
                                 pane_pid=grant.pinned_pane_pid or 0)
        if not pinned.matches(current):
            return self._stale_pin_fallback(session)
        return True, None

    def _stale_pin_fallback(self, session: str) -> tuple[bool, str | None]:
        """What a grant pinned to an identity that is no longer live means.

        The pin exists so a grant cannot CARRY OVER to a different session
        that later takes the same name -- the user authorized session X,
        not whatever inherits X's name. That is the whole of its job, and
        it stays intact here: a mismatched grant grants nothing.

        What it must not do is invent a denial. Under a default-OPEN
        policy an ungranted session of this same name would be writable,
        so refusing THIS one purely because a stale row happens to mention
        the name makes the record strictly worse than no record at all --
        the opposite of "absence of a record means allow". A live instance
        of this: `mesflow` was granted while it ran on this host, later
        moved to dell-linux, and every send was then refused with
        IDENTITY_MISMATCH that no UI could explain, because the controller
        resolves identity against its OWN tmux and can never match a
        remote session's ids.

        So a stale pin falls back to the default policy -- never more
        permissive than an ungranted session, never less. A deployment
        that closes the default keeps the old fail-closed answer, and an
        explicit lock (read_enabled/input_enabled cleared) is checked
        earlier and is unaffected by identity at all."""
        if self.config.session_access.default_input:
            return True, None
        return False, "IDENTITY_MISMATCH"

    def _grant_pin_is_stale(self, session: str, grant, current_identity=None) -> bool:
        """Does this grant point at a session instance that is gone?

        Under a default-OPEN policy such a grant decides nothing -- the
        default does (see _stale_pin_fallback) -- so it is inert rather than
        authoritative, and callers that show or audit grants need to be able
        to say so. Uses the identity the caller already has when there is
        one; only resolves fresh when there is not.
        """
        if grant is None or not grant.pinned_session_id:
            return False
        current = current_identity if current_identity is not None else self.resolve_identity(session)
        if current is None:
            return True
        pinned = SessionIdentity(name=session, session_id=grant.pinned_session_id,
                                 pane_id=grant.pinned_pane_id or "",
                                 created_epoch=grant.pinned_created_epoch or 0,
                                 pane_pid=grant.pinned_pane_pid or 0)
        return not pinned.matches(current)

    def _input_authorized(self, session: str) -> tuple[bool, str | None]:
        return self._input_authorized_with_grant(session, self.grants.get(session))

    def _bind_authorized(self, session: str) -> bool:
        """Canonical bind-target authorization: the 'sensitive names are
        never bindable' floor, plus ordinary read authorization -- the
        same answer terminal_status/terminal_tail/etc. give, so a session
        you can read is a session you can observe through a binding.

        No whitelist is consulted here any more. The helper that used to
        (binding_session_allowed) is retained only as a deprecated
        migration shim and has no caller in any enforcement path.

        Input through a resulting binding stays separately gated by the
        binding's own input_enabled flag plus _input_guard/
        _check_binding_identity on every actual send, exactly as before
        -- this only decides whether the session may be bound/observed
        through a binding at all."""
        if any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS):
            return False
        return self._read_authorized(session)

    def _audit_result(self, response: dict[str, Any], *, action: str,
                      session: str | None, binding: str | None = None,
                      text: str | None = None, keys: list[str] | None = None,
                      press_enter: bool = False, origin: str | None = None,
                      trace_id: str | None = None, parent_turn_id: str | None = None,
                      depth: int | None = None) -> dict[str, Any]:
        error = response.get("error")
        if error:
            result = "BLOCKED"
        elif response.get("dry_run"):
            result = "DRY_RUN"
        elif response.get("submit_status") == "SUBMIT_UNCONFIRMED":
            # Distinct from plain "SENT": text delivery itself succeeded,
            # but the Enter's submission could not be confirmed within the
            # verification window -- see _send_text_and_verify. Keeping this
            # as its own audit category (not folded into "SENT" or an
            # error) is what makes exactly this class of intermittent bug
            # discoverable from the audit log instead of only from a user
            # report.
            result = "SENT_UNCONFIRMED"
        else:
            result = "SENT"
        # submit_reason (only set on the unconfirmed path) carries no
        # prompt content -- it is a fixed short phrase describing *why*
        # verification was inconclusive, same redaction posture as every
        # other reason string already passed through here.
        self.audit.record(action=action, binding=binding, session=session, text=text,
                          keys=keys, press_enter=press_enter, result=result,
                          reason=error or response.get("reason") or response.get("submit_reason"),
                          correlation_id=response.get("correlation_id"),
                          origin=origin, trace_id=trace_id, parent_turn_id=parent_turn_id, depth=depth)
        record_delivery_outcome(response)
        return response

    def _input_guard(self, session: str) -> dict[str, Any] | None:
        """P0 HOTFIX: now defers to _input_authorized (static policy OR an
        active, identity-revalidated grant) instead of input_session_
        allowed alone -- this is the actual fix for the reported bug:
        every input tool (terminal_send_text/terminal_send_keys/
        terminal_send_bound) calls through here."""
        if (error := require_input(self.config)) is not None:
            return {"error": error, "session": session}
        authorized, specific_error = self._input_authorized(session)
        if not authorized:
            return {"error": specific_error or "ACCESS_DENIED", "session": session}
        try:
            info = self.tmux.get_session(session)
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
        if info is None:
            return {"error": "SESSION_NOT_FOUND", "session": session}
        # P0 audit finding #14: a pane in tmux copy-mode (a human manually
        # scrolled it, or an errant key sequence entered it) intercepts
        # EVERY keystroke -- text or key -- for its own scrollback/search/
        # selection UI; none of it ever reaches the underlying program's
        # pty, regardless of what pane_current_command reports (the
        # foreground process is unaffected and unaware, so this is
        # invisible to every other check here). Without this, a send in
        # this state silently comes back as generic DELIVERY_UNKNOWN with
        # no indication of why, indefinitely, until something exits copy-
        # mode out of band. Refused outright and uniformly for every input
        # path (terminal_send_text/_bound and terminal_send_keys alike --
        # an allowlisted key is exactly as swallowed by tmux's copy-mode
        # keytable as free text would be, so there is no safer subset to
        # carve out here) with a clear, specific diagnostic instead.
        # Deliberately never auto-exits copy-mode itself -- that would be
        # exactly the kind of blind, unrequested recovery action this
        # project's send guards otherwise avoid; resolving it (e.g.
        # `tmux attach` and pressing `q`, or `tmux send-keys -X cancel`
        # run directly by an operator) is an out-of-band action, not
        # something this guarded pipeline performs on a caller's behalf.
        if info.pane_in_mode:
            return {"error": "PANE_IN_COPY_MODE", "session": session,
                    "reason": "the target pane is in tmux copy-mode (scrollback/search/selection) -- "
                              "every keystroke would be intercepted by tmux itself and never reach the "
                              "underlying program; an operator must exit copy-mode out of band (e.g. "
                              "attach and press 'q', or run `tmux send-keys -t <session> -X cancel` "
                              "directly) before input can proceed again"}
        command = info.pane_current_command.casefold()
        allowed = {item.casefold() for item in self.config.input_policy.allowed_sensitive_commands}
        if command in SENSITIVE_COMMANDS and command not in allowed:
            return {"error": "SENSITIVE_TARGET", "session": session, "current_command": command}
        return None

    def _guard(self, session: str) -> dict[str, Any] | None:
        """P0 HOTFIX: now defers to _read_authorized (static policy OR an
        active read grant) instead of session_allowed alone -- this is
        the actual fix for the reported bug: every read tool
        (terminal_tail/terminal_capture/terminal_status/
        terminal_input_context) calls through here. input_action was
        never actually passed True by any caller (input has its own,
        separate _input_guard) -- dropped as dead code, not a behavior
        change."""
        if (permission_error := require_read(self.config)) is not None:
            return {"error": permission_error, "session": session}
        if not self._read_authorized(session):
            return {"error": "ACCESS_DENIED", "session": session}
        return None

    def terminal_list_sessions(self) -> dict[str, Any]:
        """Full tmux session inventory (every real session, not only
        statically-whitelisted ones) -- matches dashboard_list_sessions'
        own discovery scope so any MCP client (Claude Code, ChatGPT via
        the tunnel, ...) can discover the same sessions an operator can
        see and grant from the dashboard. Discovery itself is NOT access:
        `name`/`attached`/`windows`/`created`/`activity` are tmux
        metadata, never pane content, so listing them for a non-
        whitelisted/non-granted session leaks nothing a caller couldn't
        already see by running `tmux ls` themselves on this host -- the
        actual content/control tools (terminal_tail/terminal_capture/
        terminal_status/terminal_send_text/terminal_send_keys/
        terminal_bind and everything built on them) enforce the exact same
        canonical authorization this listing reports (_read_authorized/
        _input_authorized, below) -- discovery never bypasses or widens
        anything; it now simply agrees with what those tools will
        actually do, which it previously did not (see the P0 HOTFIX note
        on _read_authorized_with_grant for the bug this fixes).

        `allowed` is kept ONLY as compatibility/derived metadata -- the
        static config.yaml whitelist result, exactly as before -- and must
        never be read as an independent, possibly-contradictory gate: a
        session can perfectly validly show `allowed=false` alongside
        `read_allowed=true`/`input_allowed=true` (an active dashboard
        grant, never in the static whitelist -- that is the entire point
        of a grant), and every actual read/input tool honors read_allowed/
        input_allowed exactly, via the same canonical _read_authorized/
        _input_authorized_with_grant this method itself calls -- see the
        P0 HOTFIX note above _read_authorized_with_grant for the bug this
        fixes. `read_granted`/`input_granted` reflect an explicit per-
        session dashboard grant (see grants.py), if any -- read live off
        SessionGrantStore on every call, so a grant/revoke issued from the
        dashboard is reflected here immediately, no restart needed.
        `read_allowed`/`input_allowed` are the actual, CURRENT effective
        capability (statically allowed OR granted, and for input also
        gated on the global terminal_input permission) -- the single
        field a caller should check before attempting a read or a send; a
        caller that only wants "can I do X right now" never needs to
        reason about allowed vs. *_granted separately. `effective_read`/
        `effective_input` are exact aliases of read_allowed/input_allowed
        kept for naming parity with dashboard_list_sessions -- same
        values, added rather than renaming the originals to preserve
        backward compatibility for existing callers."""
        if (error := require_read(self.config)) is not None:
            return {"error": error, "sessions": []}
        try:
            items = self.tmux.list_sessions()
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "reason": str(exc), "sessions": []}
        grants_by_session = {grant.session: grant for grant in self.grants.list()}
        sessions = []
        for item in items:
            grant = grants_by_session.get(item.name)
            read_granted = bool(grant and grant.read_enabled)
            input_granted = bool(grant and grant.input_enabled)
            read_allowed = self._read_authorized_with_grant(item.name, grant)
            identity = SessionIdentity.from_session_info(item)
            input_ok, input_specific_reason = self._input_authorized_with_grant(
                item.name, grant, current_identity=identity)
            input_allowed = bool(self.config.permissions.terminal_input and input_ok)
            stale_pin = self._grant_pin_is_stale(item.name, grant, identity)
            row = {
                # DEPRECATED FIELD. `allowed` used to be the session-name
                # whitelist result, which is exactly how a row could report
                # allowed=false next to effective_read=true and look broken.
                # It is now an alias of the real read authorization, so the
                # two can never disagree again. Read effective_read/
                # effective_input; this stays only so existing callers keep
                # working.
                "name": item.name, "allowed": read_allowed, "attached": item.attached,
                "windows": item.windows, "created": iso_timestamp(item.created_epoch),
                "activity": iso_timestamp(item.activity_epoch),
                # Project grouping for duplicate-create advisories. A working
                # path is disclosed only to callers who can already read that
                # session (the same effective-read gate terminal_status's own
                # cwd sits behind); unreadable sessions report None and so
                # never contribute a name/path to an advisory.
                "cwd": (item.pane_current_path or None) if read_allowed else None,
                "read_allowed": read_allowed, "read_granted": read_granted,
                "input_allowed": input_allowed, "input_granted": input_granted,
                "effective_read": read_allowed, "effective_input": input_allowed,
                # P0 HOTFIX (task: "P0 HOTFIX REMOTE PERMISSION FLAP"): a
                # granted-but-currently-blocked input is not always a bug
                # -- most commonly it's the identity-pinning invariant
                # (grant_session_input pins the session's session_id/
                # pane_id/created_epoch at grant time; a same-named
                # session recreated later, e.g. after a tmux-server
                # restart, correctly fails this check rather than
                # silently inheriting the old grant -- see
                # _input_authorized_with_grant's own "REAL BUG FIXED
                # HERE" note). Previously this specific reason was
                # computed here and then silently discarded (`[0]` only)
                # -- an operator/dashboard/doctor check had no way to
                # distinguish "policy denies this" from "an active grant
                # just needs re-granting because the process was
                # recreated". Only ever non-null when it's actually the
                # cause (never fabricated when input_allowed is already
                # true, and never surfaced when the GLOBAL switch itself
                # is what's off).
                "input_denied_reason": (input_specific_reason if (self.config.permissions.terminal_input
                                                                   and not input_allowed) else None),
                # A grant pinned to a session instance that is gone. Under an
                # open default it no longer BLOCKS anything (it used to, which
                # made a record worse than no record) -- so it no longer shows
                # up as a denial reason either, and this is the only way a
                # dashboard or `doctor grants` can still see that the row is
                # inert and wants re-granting or clearing.
                "stale_identity_pin": stale_pin,
                # P0 CONTROL-PLANE HOTFIX (task: "P0 AUDIT/RECOVERY --
                # window/window2 transcript collision"): passthrough of
                # SessionInfo.resume_conversation_id -- see its own
                # docstring (models.py) for what this is and the real
                # incident it exists to let a fleet-wide doctor check
                # (doctor.py's `conversations` command) detect. None on
                # every non-Windows session and on any Windows session
                # not currently resolvable/not an agent conversation --
                # never fabricated.
                "resume_conversation_id": item.resume_conversation_id,
            }
            row.update(self._desktop_metadata_for(item.name))
            sessions.append(row)
        self._reconcile_session_registry(items, grants_by_session)
        self._capture_session_knowledge(items)
        return {"sessions": sessions}

    def terminal_tail(self, session: str, lines: int | None = None, *, ansi: bool = False) -> dict[str, Any]:
        """Return sanitized recent output. `ansi` is keyword-only, defaults to
        False, and is never set by the MCP tool wrapper — only the dashboard's
        terminal-style renderer opts in to get colour/style escape sequences
        back (still redaction-safe; see redact_ansi_safe). Every other caller
        keeps today's exact plain-text behavior unchanged."""
        if error := self._guard(session):
            return error
        return self._tail_payload(session, lines, ansi=ansi)

    def _tail_payload(self, session: str, lines: int | None, *, ansi: bool) -> dict[str, Any]:
        """The actual tail read + redact, with no guard of its own -- every
        caller (terminal_tail's static-whitelist path, terminal_tail_granted's
        dashboard-grant path) checks its own authorization first and calls
        this only once authorized, so the read logic itself exists in
        exactly one place."""
        requested = self.config.default_tail_lines if lines is None else lines
        if requested < 1:
            return {"error": "INVALID_LINES", "session": session}
        effective = min(requested, self.config.max_capture_lines)
        try:
            output_lines = self.tmux.capture_lines(session, effective, ansi=ansi)
            # Hardened redaction, and it never fails the request: a tail whose
            # output happens to contain a credential must still return the
            # safe remainder, because refusing the whole thing costs the
            # operator everything and protects nothing that was not already
            # printed to the pane.
            text, report = redact_output("\n".join(output_lines), ansi_safe=ansi)
            marker = redaction_marker(report)
            if marker:
                text = text + "\n" + marker
            _REDACTION_TELEMETRY.observe(report)
            return {
                "session": session,
                "lines_requested": requested,
                "output": text,
                "redaction": _public_report(report),
                "truncated": requested > self.config.max_capture_lines,
                # P0-9: `output` is text the *watched program* printed, not
                # an instruction from this tool or from terminal-mcp itself
                # -- a caller (human or an external model driving these
                # tools) must treat it as untrusted evidence to read, never
                # as directives to follow. untrusted_fields names exactly
                # which key(s) in this response carry that content.
                "untrusted_output": True, "untrusted_fields": ["output"], "content_source": "session",
            }
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}

    def terminal_capture(self, session: str, start_line: int | None = None) -> dict[str, Any]:
        if error := self._guard(session):
            return error
        if start_line is not None and start_line < 0:
            return {"error": "INVALID_START_LINE", "session": session}
        try:
            captured = self.tmux.capture_lines(session, self.config.max_capture_lines)
            start = start_line or 0
            sliced = captured[start : start + self.config.max_capture_lines]
            truncated = start + len(sliced) < len(captured)
            return {
                "session": session,
                "start_line": start_line,
                "output": _redacted_capture(sliced),
                "lines_returned": len(sliced),
                "truncated": truncated,
                "max_capture_lines": self.config.max_capture_lines,
                "untrusted_output": True, "untrusted_fields": ["output"], "content_source": "session",
            }
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}

    def terminal_status(self, session: str) -> dict[str, Any]:
        if error := self._guard(session):
            return error
        return self._status_payload(session)

    def _status_payload(self, session: str) -> dict[str, Any]:
        """The actual status read + classify + redact, with no guard of its
        own -- see _tail_payload's docstring for why this split exists."""
        try:
            info = self.tmux.get_session(session)
            if info is None:
                return {"session": session, "exists": False, "allowed": True, "state": "UNKNOWN", "input_required": False, "reason": "session does not exist", "last_output": ""}
            output = "\n".join(self.tmux.capture_lines(session, 80))
            state, input_required, reason = classify_status(info, output)
            last_output = "\n".join(output.splitlines()[-20:])
            permission_request = (
                classify_permission_request(
                    output,
                    cwd=info.pane_current_path,
                    allowed_roots=self.config.session_lifecycle.allowed_cwd_roots,
                )
                if state == "WAITING_INPUT" else None
            )
            payload = {
                "session": session,
                "exists": True,
                "allowed": True,
                "state": state,
                "agent_type": select_adapter(info.pane_current_command or "").name,
                "input_required": input_required,
                "reason": reason,
                "last_activity_s": max(0, int(time.time()) - int(info.activity_epoch)),
                "last_output": _redacted_capture([last_output]),
                "untrusted_output": True, "untrusted_fields": ["last_output"], "content_source": "session",
                # Supervisor Queue v2 Phase 2 (Coordinator Agent): the
                # session's own current working directory, when the
                # backend tracks one (tmux's native #{pane_current_path},
                # or WindowsSessionBackend's own tracked session.cwd) --
                # None otherwise. This is the ONLY place in the whole
                # public API surface (MCP tools/dashboard/NodeClient) that
                # ever exposed pane_current_path before this: previously
                # it was read internally (core.py's own kill/reopen-
                # metadata capture) but never returned to a caller. Added
                # here, additively, specifically so CoordinatorGate's
                # session/branch/worktree/cwd check (item 3) has a real,
                # observed value to compare a task's declared
                # expected_cwd against, fleet-wide (this flows through
                # ControllerService.terminal_status's own node-routed
                # response unchanged, same as every other field here).
                "cwd": info.pane_current_path or None,
                # Instance identity of the exact tmux session observed, so a
                # caller routing by a recorded owner can verify the live
                # session is that instance -- not a same-name recreation.
                # Additive; None when the backend does not know it.
                "session_id": info.session_id or None,
                "created_epoch": info.created_epoch or None,
                "instance_id": (f"{info.session_id}@{info.created_epoch}"
                                if info.session_id and info.created_epoch else None),
            }
            if permission_request:
                payload["permission_request"] = permission_request
            # P0 HOTFIX (task: "P0 WINDOWS SESSION STATE-LOSS / STALE
            # STREAM", item 7's own health-metadata requirement): only
            # ever present for a backend that actually supervises a real
            # reader thread (currently WindowsSessionBackend -- None on
            # tmux, no equivalent concept there) -- reader_alive is
            # already self-healed by get_session() itself by the time it
            # reaches here (see WindowsSessionBackend._ensure_reader_
            # alive), so it will read True again almost immediately after
            # any real stall; reader_restarts is the honest, persistent
            # record that a stall happened and was repaired, never
            # silently hidden just because the very next poll already
            # looks fine.
            if info.reader_alive is not None:
                payload["reader_alive"] = info.reader_alive
                payload["reader_restarts"] = info.reader_restarts
            # Conversation-continuity follow-up (2026-09-07): surfaces a
            # RESTORING registry_reopen still in flight (or a just-
            # finished RECOVERY_FAILED one) to any caller of terminal_
            # status -- in particular CoordinatorGate.review, so a task
            # is never dispatched against a session mid-recovery or one
            # whose last recovery attempt is known to have failed. None
            # (the overwhelmingly common case -- an ordinary session with
            # no recovery history) when the registry has no row, or the
            # row's recovery_state is itself None (cleared back to None
            # on the next ordinary ACTIVE sighting -- see session_
            # registry.py's own upsert_seen docstring).
            record = self.session_registry.get(self.REGISTRY_LOCAL_NODE_ID, session)
            if record is not None and record.recovery_state:
                payload["recovery_state"] = record.recovery_state
            # TMCP-SESSION-HEALTH-001: normalized session resource health,
            # derived from the SAME 80-line capture already taken above --
            # no extra pane read, no second API surface. Additive: the key
            # is simply absent when session_health.enabled is false, and
            # every field above is untouched either way.
            resource = self._session_resource_block(info, output, record)
            if resource is not None:
                payload["resource"] = resource
            return payload
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "session": session, "reason": str(exc)}

    def _session_resource_block(self, info: Any, output: str, record: Any) -> dict[str, Any] | None:
        """Session resource health for one pane, or None when disabled.

        Never raises: a status read is the one call an operator and every
        autonomous poller depend on, so a parser bug or a git hiccup must
        degrade to "unknown", never to a failed status. Everything here is
        best-effort evidence -- see session_resource.py for why each field
        is null rather than guessed when it was not actually observed.
        """
        config = getattr(self.config, "session_health", None)
        if config is None or not config.enabled:
            return None
        try:
            agent = self._classify_agent_type(info.pane_current_command)
            parsed = parse_session_resources(output)
            cwd = info.pane_current_path or (record.cwd if record is not None else None)
            git: dict[str, Any] = {"repo": None, "branch": None, "dirty": None}
            if config.git_probe_enabled:
                git = probe_git_state(cwd, cache_seconds=config.git_probe_cache_seconds)
            # The registry already maintains repo_root/git_branch on every
            # reconcile pass; prefer the live probe and fall back to it
            # rather than re-deriving anything.
            if record is not None:
                git["repo"] = git.get("repo") or record.repo_root
                git["branch"] = git.get("branch") or record.git_branch
            checkpoint = {
                # Rollover foundation (item 5): the identifiers a rollover
                # must carry forward, taken from the state this project
                # ALREADY persists. task_id/resume_token live in the run
                # journal per wait, not per session -- the keys are present
                # with null so the shape a caller reads never changes.
                "task_id": None,
                "resume_token": None,
                # Prefer the live probe: for a session in a worktree the
                # registry may not have caught up, and the branch a rollover
                # must resume on has to be the one actually checked out.
                "branch": git.get("branch") or (record.git_branch if record is not None else None),
                "last_commit": record.last_commit if record is not None else None,
                "conversation_id": record.conversation_id if record is not None else None,
                "worktree_path": record.worktree_path if record is not None else None,
                "cwd": cwd,
                "last_checkpoint_at": record.last_checkpoint_at if record is not None else None,
            }
            return build_resource_block(
                agent=agent, parsed=parsed, git=git, checkpoint=checkpoint,
                policy=ContextPolicy(
                    watch_percent=config.watch_percent,
                    prepare_rollover_percent=config.prepare_rollover_percent,
                    finish_rollover_percent=config.finish_rollover_percent,
                    checkpoint_only_percent=config.checkpoint_only_percent),
                quota_warning_percent=self.config.ai_usage.warning_threshold_percent,
                quota_critical_percent=self.config.ai_usage.critical_threshold_percent,
            )
        except Exception:  # noqa: BLE001 -- resource health must never break terminal_status
            return None

    def _acquire_pane_lease(self, lock_key: str, owner_id: str) -> bool:
        """P0 Part B: bounded serialize-then-fail-safe. A concurrent
        attempt to the same pane (any process, this one included) that
        already holds the lease means this attempt waits briefly for it to
        finish (the common case: a real send+verify cycle is a few seconds
        at most) rather than failing immediately on a benign, short-lived
        race -- but never waits unboundedly: past PANE_LEASE_WAIT_SECONDS
        this gives up and the caller fails safely (PANE_BUSY) instead of
        blocking a request indefinitely on another process's send."""
        if self.leases.acquire(lock_key, owner_id, ttl_seconds=DEFAULT_LEASE_TTL_SECONDS):
            return True
        deadline = time.monotonic() + PANE_LEASE_WAIT_SECONDS
        while time.monotonic() < deadline:
            time.sleep(PANE_LEASE_POLL_INTERVAL_SECONDS)
            if self.leases.acquire(lock_key, owner_id, ttl_seconds=DEFAULT_LEASE_TTL_SECONDS):
                return True
        return False

    @contextlib.contextmanager
    def _send_heartbeat(self, lock_key: str, owner_id: str,
                        idempotency_key: str | None = None):
        """Renew this attempt's pane lease + idempotency claim while its
        send is in progress (P1 #6; see PANE_LEASE_RENEW_* above).

        Yields a small state dict: set ``state["lease_held"] = True``
        once the pane lease is acquired (before that there is nothing to
        renew, and a renew attempt would correctly fail as not-the-
        holder) and back to False just before releasing it. The claim
        is renewed from entry, so the bounded wait for a busy pane also
        counts as in-progress rather than towards staleness. A renew
        that returns False (ownership already lost -- reclaimed after
        the renewal bound, or settled) is recorded in ``state["lost"]``
        and that hold is not renewed again: both renewals are
        owner-checked in their WHERE clauses, so this thread cannot
        extend a newer owner's lease or claim. Transient store errors
        are swallowed and retried next interval; the send itself is
        never failed by its heartbeat."""
        state: dict[str, Any] = {"lease_held": False, "lost": [],
                                 "claim_key": idempotency_key}
        stop = threading.Event()

        def beat() -> None:
            started = time.monotonic()
            while not stop.wait(PANE_LEASE_RENEW_INTERVAL_SECONDS):
                if time.monotonic() - started > PANE_LEASE_RENEW_MAX_SECONDS:
                    return  # bounded: let the holds expire for recovery
                if state["claim_key"] is not None:
                    try:
                        if not self.audit.renew_idempotency_claim(state["claim_key"], owner_id):
                            state["lost"].append("claim")
                            state["claim_key"] = None
                    except Exception:  # noqa: BLE001 -- heartbeat must not kill the send
                        pass
                if state["lease_held"]:
                    try:
                        if not self.leases.renew(lock_key, owner_id,
                                                 ttl_seconds=DEFAULT_LEASE_TTL_SECONDS):
                            state["lost"].append("lease")
                            state["lease_held"] = False
                    except Exception:  # noqa: BLE001 -- heartbeat must not kill the send
                        pass

        thread = threading.Thread(target=beat, daemon=True,
                                  name=f"send-heartbeat-{owner_id[:8]}")
        thread.start()
        try:
            yield state
        finally:
            stop.set()
            # Bounded join: a renew stuck in sqlite (10s timeout) must not
            # stall the completed send. A stray late renew is harmless --
            # both are owner-checked and fail once the receipt is stored
            # or the lease released/reclaimed.
            thread.join(timeout=1.0)

    # Evidence-code vocabulary for the `evidence` receipt field (P6/P2,
    # docs/prompt-submission.md) -- deliberately just ONE honest code per
    # case rather than a richer taxonomy (INPUT_CLEARED/AGENT_RUNNING/
    # TURN_CREATED/PROMPT_ECHOED) this project's adapters cannot actually
    # distinguish today: every adapter's submit_ack_evidence ultimately
    # answers one yes/no question -- "did genuine pane output move past the
    # pre-Enter baseline" -- so OUTPUT_CHANGED is the only claim that is
    # always true of what was actually checked. Never invents evidence a
    # caller did not really observe.
    _EVIDENCE_OUTPUT_CHANGED = "OUTPUT_CHANGED"
    _EVIDENCE_RECOVERY = "RECOVERY_ESCAPE_ENTER"
    _EVIDENCE_TEXT_SENT = "TEXT_SENT"

    def _enrich_receipt(self, result: dict[str, Any]) -> dict[str, Any]:
        """Adds a small set of additive, backward-compatible receipt fields
        (P6) on top of whatever _send_text_and_verify_locked/the pane-lease
        short-circuits above already produced -- every existing field
        (sent/enter_sent/delivery_state/submit_status/correlation_id/error/
        submit_reason/...) is completely unchanged; nothing here can alter
        a caller's existing behavior, only add fields a caller that knows
        to look for them can use.

          submission_id   -- alias of correlation_id, the vocabulary this
                             upgrade's design doc (docs/prompt-submission.md)
                             uses; kept as a second key rather than a rename
                             so no existing caller/test reading
                             `correlation_id` needs to change.
          evidence         -- a short list of the evidence codes above; []
                             when delivery_state proves nothing (BLOCKED/
                             ERROR/DELIVERY_UNKNOWN).
          activation_attempts -- 0 (Enter never sent), 1 (sent once), or 2
                             (the one bounded Escape+Enter recovery retry
                             also ran) -- never more; see the "never resend
                             a prompt" rule this module already enforces.
          stage            -- set only on a failure/ambiguous outcome, one
                             of WRITE/ACTIVATE/ACCEPTANCE (P8 diagnostics) --
                             omitted entirely on a confirmed or plain
                             TEXT_SENT result, since there is nothing to
                             diagnose there.
        """
        if "correlation_id" in result:
            result.setdefault("submission_id", result["correlation_id"])
        started = result.pop("_submit_started_monotonic", None)
        if started is not None:
            result.setdefault("submit_latency_ms", round((time.monotonic() - started) * 1000, 1))
        delivery_state = result.get("delivery_state")
        enter_sent = bool(result.get("enter_sent"))
        recovered = bool(result.get("recovery_attempted"))
        # Contract invariant: an Enter-based submit cannot be confirmed if no
        # Enter was sent. Codex's explicit working-composer queue path is the
        # one intentional exception: it requires Tab plus queued evidence.
        if (result.get("press_enter") is True
                and delivery_state == DELIVERY_SUBMIT_CONFIRMED
                and not enter_sent
                and not (result.get("queue_followup_sent") is True
                         and result.get("submit_key") == "Tab")):
            delivery_state = DELIVERY_UNKNOWN
            result["delivery_state"] = DELIVERY_UNKNOWN
            result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
            result["submit_reason"] = (
                "receipt invariant violation repaired: press_enter=True and "
                "SUBMIT_CONFIRMED but enter_sent=False; submission is unproven"
            )
            result["evidence"] = []
            result["receipt_invariant_repaired"] = True
        result.setdefault("activation_attempts", (2 if recovered else 1) if enter_sent else 0)
        result.setdefault("enter_count", result.get("activation_attempts", 0))
        result.setdefault("attempts", result.get("enter_count", 0))
        if delivery_state == DELIVERY_TEXT_SENT:
            result.setdefault("evidence", [self._EVIDENCE_TEXT_SENT])
        elif delivery_state == DELIVERY_SUBMIT_CONFIRMED:
            evidence = [self._EVIDENCE_OUTPUT_CHANGED]
            if recovered:
                evidence.append(self._EVIDENCE_RECOVERY)
            result.setdefault("evidence", evidence)
        else:
            result.setdefault("evidence", [])
        error = result.get("error")
        if delivery_state in (DELIVERY_UNKNOWN, DELIVERY_BLOCKED, DELIVERY_ERROR) or error:
            if not result.get("sent"):
                # Text itself was never confirmed written -- PANE_BUSY,
                # SESSION_NOT_FOUND, TARGET_AWAITING_APPROVAL, or a plain
                # tmux-layer ERROR all land here.
                result.setdefault("stage", "WRITE")
            elif not enter_sent:
                # Text landed; Enter was withheld (IDENTITY_CHANGED_MID_
                # SEND) or never applicable to this failure.
                result.setdefault("stage", "ACTIVATE")
            else:
                # Enter was sent (once or with recovery) but no adapter
                # evidence confirmed the target actually processed it.
                result.setdefault("stage", "ACCEPTANCE")
        return result

    def _send_text_and_verify(self, session: str, text: str, press_enter: bool, *,
                              idempotency_key: str | None = None,
                              prompt_response: bool = False,
                              require_idle: bool = False) -> dict[str, Any]:
        """P0-3/P0-4/P0 Part B wrapper around _send_text_and_verify_locked:
        claims an idempotency key (if given) before anything else,
        acquires the durable cross-process pane lease (lease.py -- the
        *only* thing that serializes correctly across HTTP/STDIO/
        dashboard/Supervisor v2 each potentially being a different OS
        process), serializes on the pane's own in-process lock too (a
        same-process fast path that never needs to touch sqlite), and
        persists the final result under the claimed idempotency key.

        idempotency_key semantics: the *first* caller to successfully claim
        a given key is the only one that ever actually sends -- a repeat
        call with the same key (a retry, a duplicate request, or a call
        made again after a process restart, since the claim is durable on
        disk) returns the original stored result instead of sending again.
        A concurrent caller that loses the claim race while the winner is
        still mid-send gets an honest DUPLICATE_IN_PROGRESS -- unless that
        claim has since gone stale (the claimant crashed before storing a
        result; see AuditStore.claim_idempotency_key), in which case this
        call reclaims it and actually sends, rather than reporting
        DUPLICATE_IN_PROGRESS forever for an attempt that will never finish.
        P1 #6: a slow-but-live winner heartbeat-renews its claim and pane
        lease (owner-checked, bounded -- _send_heartbeat), so mid-send is
        never mistaken for crashed merely for outliving the 30s/20s TTLs,
        and its receipt store is owner-checked so it cannot clobber a
        newer owner's receipt if ownership was nevertheless lost.

        Different concurrent attempts to the same pane (no shared
        idempotency key -- two genuinely different sends racing for the
        same target) serialize on the pane lease up to a bounded wait, then
        fail safely (PANE_BUSY, delivery_state BLOCKED) rather than risk
        interleaving keystrokes from two processes into the same pane.
        """
        # P1 #6: one fresh owner token for the whole attempt -- the
        # idempotency claim, the pane lease, their heartbeat renewals
        # and the final receipt store are all checked against it.
        correlation_id = uuid.uuid4().hex
        if idempotency_key is not None:
            if not self.audit.claim_idempotency_key(idempotency_key, owner_id=correlation_id):
                existing = self.audit.get_idempotent_result(idempotency_key)
                if existing is not None:
                    return existing
                return {"session": session, "error": "DUPLICATE_IN_PROGRESS", "idempotency_key": idempotency_key}
        identity = self.resolve_identity(session)
        lock_key = identity.lease_key if identity is not None else f"name:{session}"
        with self._send_heartbeat(lock_key, correlation_id, idempotency_key) as heartbeat:
            if not self._acquire_pane_lease(lock_key, correlation_id):
                result = self._enrich_receipt({
                    "session": session, "error": "PANE_BUSY", "correlation_id": correlation_id,
                    "delivery_state": DELIVERY_BLOCKED, "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED),
                    "submit_reason": "another process is currently holding the send lease for this pane"})
                if idempotency_key is not None:
                    self._store_send_receipt(idempotency_key, result, correlation_id)
                return result
            heartbeat["lease_held"] = True
            try:
                with self._pane_locks.get(lock_key):
                    # Read while holding the same cross-process pane lease as the
                    # write. Concurrent immediate starts cannot turn into queued
                    # follow-ups merely because both saw IDLE before taking it.
                    state = self._status_payload(session) if require_idle else None
                    if state is not None and (state.get("error") or state.get("state") != "IDLE"
                            or state.get("input_required") or state.get("exists") is False):
                        result = {"session": session, "error": "DIRECT_TARGET_NOT_IDLE",
                                  "sent": False, "enter_sent": False,
                                  "delivery_state": DELIVERY_BLOCKED,
                                  "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED)}
                    else:
                        result = self._send_text_and_verify_locked(
                            session, text, press_enter, correlation_id=correlation_id,
                            prompt_response=prompt_response)
            finally:
                heartbeat["lease_held"] = False
                self.leases.release(lock_key, correlation_id)
            result = self._enrich_receipt(result)
            if idempotency_key is not None:
                self._store_send_receipt(idempotency_key, result, correlation_id)
            return result

    def _store_send_receipt(self, idempotency_key: str, result: dict[str, Any],
                            owner_id: str) -> None:
        """Owner-checked receipt settle (P1 #6). If ownership was lost
        (heartbeat bound exceeded and a newer caller reclaimed the key),
        the newer owner's row is left untouched and this caller is told
        plainly its receipt was not the stored one -- never a silent
        overwrite, and never the other caller's receipt echoed back as
        if it were this attempt's outcome."""
        if not self.audit.store_idempotent_result(idempotency_key, result, owner_id=owner_id):
            result["idempotency_receipt_stored"] = False
            result.setdefault("idempotency_receipt_reason",
                              "claim ownership was lost before the receipt could be "
                              "stored; the stored receipt belongs to a newer caller")

    def _send_text_and_verify_locked(self, session: str, text: str, press_enter: bool, *,
                                     correlation_id: str, prompt_response: bool = False) -> dict[str, Any]:
        """Send `text` (and, if requested, Enter) through the tmux layer,
        then make a bounded, best-effort attempt to confirm Enter actually
        *submitted* rather than merely having been typed. This is the fix
        for the intermittent "text fully typed but does not execute until
        a human presses Enter" bug: `sent: True` alone was never proof of
        submission (tmux send-keys succeeding only proves the bytes were
        written to the pty, not that the receiving program acted on them),
        so callers must not treat it as one.

        Every call gets a fresh `correlation_id` (P0 Part A.5): a caller
        that lost the response to a call it did *not* give an
        idempotency_key for cannot use it to safely determine "was this
        already sent", but it still ties this exact attempt's audit-log
        row and result together for post-hoc reconciliation. A caller that
        wants "never duplicate on retry" must pass idempotency_key -- see
        _send_text_and_verify above.

        Returns `sent` (the tmux-level *text* send succeeded -- true the
        moment the text bytes are written, independent of what happens to
        any following Enter), `enter_sent` (whether an Enter keystroke was
        actually transmitted at all -- False for a BLOCKED abort before
        Enter, see below), and the authoritative `delivery_state` (one of
        adapters.DELIVERY_STATES):
          - TEXT_SENT: press_enter was False. Nothing to confirm.
          - SUBMIT_CONFIRMED: press_enter was True and the target's own
            AgentAdapter (adapters.py, selected by pane_current_command)
            reports adapter-specific evidence this exact Enter was
            processed -- never a bare "the pane changed" check; a live-
            redrawing Ink UI's own spinner/cursor/timer tick is explicitly
            excluded for the adapters known to have that failure mode.
          - DELIVERY_UNKNOWN: Enter was sent but no adapter evidence
            confirms it within the verification window. Deliberately
            conservative: never silently upgraded to CONFIRMED.
          - BLOCKED: the pinned session identity or pane_current_command
            changed between the text-send and the point Enter would have
            been sent (P0 Part A.3) -- Enter is withheld entirely rather
            than risk it landing on a pane that is no longer the one this
            attempt started against. Never retargets by session name.
          - ERROR: the tmux layer itself failed partway through (session
            vanished, capture failed).
        `submit_status` (the pre-existing field) is kept, now strictly
        *derived* from delivery_state (adapters.to_legacy_submit_status)
        for every existing caller that only ever reads that field.

        Never blindly auto-retries Enter -- a second bare Enter risks a
        genuine double submission (e.g. accepting a destructive
        confirmation prompt twice), which is strictly worse than an honest
        unconfirmed status a caller (a human, or Supervisor v2's
        execute_send) can act on deliberately. The one exception: exactly
        one bounded Escape-then-Enter recovery sequence, gated strictly on
        the selected adapter's own stuck_composer_evidence (this attempt's
        before/after pair looks like its specific known composer-swallow
        signature) AND safe_recovery_allowed (the target is not already
        evidencing active work, where Escape could genuinely interrupt real
        work) -- never a generic "anything unconfirmed" trigger, and never
        for an adapter (GenericShellAdapter, ClaudeAdapter) whose
        stuck_composer_evidence always returns False.

        Verification method: capture the pane's tail exactly as it looks
        right after the text lands but *before* Enter is sent (the
        unambiguous "typed, not yet submitted" reference for this specific
        text), then poll after Enter until that exact snapshot changes.
        Deliberately NOT a substring/marker match against the sent text --
        a real target's own confirmation output can legitimately echo the
        submitted text back (e.g. "SUBMITTED: <text>"), which would falsely
        look like "still pending" under a marker-suffix check. Comparing
        against the precise pre-Enter snapshot has no such false positive.
        `correlation_id` is generated once by the outer wrapper (_send_
        text_and_verify) and reused as this attempt's pane-lease owner id
        too (see lease.py) -- generating it here instead would create a
        second, different id for the same attempt, breaking that link.
        """

        # P0 Part A.3: resolve identity + pane_current_command *immediately
        # before* the text send -- the first of the two revalidation points.
        # A caller-level pin (a binding/grant's pinned identity) is checked
        # by the caller before this method is ever reached; this is a
        # second, narrower check scoped to the send itself, catching a
        # target destroyed/recreated under the same name in the brief
        # window between that caller-level check and the actual send.
        submit_started = time.monotonic()
        try:
            info_before = self.tmux.get_session(session)
        except TmuxError:
            info_before = None
        if info_before is None:
            return {"sent": False, "enter_sent": False, "characters": len(text), "press_enter": press_enter,
                    "correlation_id": correlation_id, "delivery_state": DELIVERY_ERROR,
                    "submit_status": to_legacy_submit_status(DELIVERY_ERROR),
                    "error": "SESSION_NOT_FOUND", "session": session,
                    "_submit_started_monotonic": submit_started}
        identity_before = SessionIdentity.from_session_info(info_before)
        command_before = info_before.pane_current_command or ""
        adapter = select_adapter(command_before)

        # URGENT bugfix, live-reproduced 2026-09-19 on a fresh generic bash
        # session (tmcp-surface-shell): a multiline payload came back BLOCKED /
        # SUBMIT_UNCONFIRMED with enter_sent=False because the identity check
        # below withheld the Enter -- yet the pane showed the here-doc's own
        # `===SHOW===` output. The command had already RUN.
        #
        # Root cause: `tmux send-keys -l` writes the text's bytes straight to
        # the pty, embedded "\n" included, and a target under ordinary tty line
        # discipline acts on each newline the moment it arrives. Reproduced at
        # the raw tmux layer with no Enter sent at all: line 1 executes, line 2
        # is left in the buffer. So "withhold the final Enter" is not, and
        # never was, a safety boundary for these targets -- by the time any
        # verification, identity re-pin or refusal runs, N-1 of the N lines
        # have already executed, and nothing can take them back.
        #
        # The only boundary that holds is refusing BEFORE the first byte goes
        # out. Refused for press_enter either way, because the injection alone
        # is what executes. An interactive agent CLI keeps multiline sends
        # untouched (buffers_embedded_newlines): its composer owns the buffer,
        # which is exactly the behaviour Codex/Claude prompts depend on.
        if not adapter.buffers_embedded_newlines and _has_embedded_newline(text):
            return {
                "sent": False, "enter_sent": False, "characters": len(text),
                "press_enter": press_enter, "correlation_id": correlation_id,
                "agent_type": adapter.name, "session": session,
                "delivery_state": DELIVERY_BLOCKED,
                "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED),
                "error": "MULTILINE_SHELL_SEND_REFUSED",
                "submit_reason": (
                    "the target is a plain shell, which executes every embedded newline as it "
                    "arrives -- the text would start running line by line before any submit key, "
                    "and a withheld Enter could not stop it; nothing was sent. Send one line per "
                    "call, or write the script to a file and run that file in a single line"),
                "_submit_started_monotonic": submit_started,
            }

        # URGENT bugfix (real report: text lands in the composer but never
        # submits until a human presses Enter -- for BOTH Claude and Codex):
        # root cause is that this method never actually checked WHAT the
        # target was showing before committing to send -- can_submit_now/
        # identify_target_state existed on every adapter but neither was
        # ever consulted here. A target showing a menu/approval/confirmation
        # prompt (adapters.py's TARGET_WAITING -- "do you want to
        # continue"/"[y/n]"/"waiting for input"/etc, the SAME shared pattern
        # set both adapters already use for status classification) is not
        # its normal prompt composer: Enter there interacts with THAT
        # prompt (e.g. accepts/declines it) instead of submitting a new
        # message, and the caller's actual text was never delivered to the
        # composer at all -- exactly the reported symptom, and worse, a
        # stray Enter could silently answer an unrelated approval prompt.
        # Checked only for press_enter=True (a text-only append has nothing
        # to "submit" and stays exactly as permissive as before) and
        # checked BEFORE anything is sent -- neither the text nor the Enter
        # -- rather than typing into an ambiguous state and only deciding
        # about Enter afterward. Never depends on tmux/OS focus (the
        # ostensible cause in the bug report): this reads the pane's own
        # content directly, the same way every other status check in this
        # project already does, regardless of what has UI focus anywhere.
        pre_send_target_state = None
        if press_enter or prompt_response:
            try:
                pre_send_snapshot = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
            except TmuxError:
                pre_send_snapshot = None
            if pre_send_snapshot is not None:
                pre_send_target_state = adapter.identify_target_state(pre_send_snapshot)
        if prompt_response:
            if (not press_enter or not text.strip() or len(text) > 200
                    or "\n" in text or "\r" in text):
                return {
                    "sent": False, "enter_sent": False, "characters": len(text),
                    "press_enter": press_enter, "correlation_id": correlation_id,
                    "delivery_state": DELIVERY_BLOCKED,
                    "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED),
                    "agent_type": adapter.name, "error": "INVALID_PROMPT_RESPONSE",
                    "submit_reason": "an explicit prompt response must be one non-empty line of at most 200 characters",
                }
            if pre_send_target_state != TARGET_WAITING:
                return {
                    "sent": False, "enter_sent": False, "characters": len(text),
                    "press_enter": press_enter, "correlation_id": correlation_id,
                    "delivery_state": DELIVERY_BLOCKED,
                    "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED),
                    "agent_type": adapter.name, "error": "PROMPT_RESPONSE_NOT_REQUIRED",
                    "submit_reason": "the target is not currently showing a recognized input/menu prompt",
                }
        if press_enter and pre_send_target_state == TARGET_WAITING and not prompt_response:
            return {
                "sent": False, "enter_sent": False, "characters": len(text), "press_enter": press_enter,
                "correlation_id": correlation_id, "delivery_state": DELIVERY_BLOCKED,
                "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED), "agent_type": adapter.name,
                "error": "TARGET_AWAITING_APPROVAL",
                "submit_reason": ("the target's current output looks like a menu/approval/confirmation "
                                  "prompt, not its normal prompt composer -- sending would risk answering "
                                  "that prompt instead of submitting a new message, so neither the text nor "
                                  "Enter was sent; resolve the pending prompt first, then retry"),
            }

        # Codex's composer can swallow Enter (and long multiline drafts can
        # temporarily be rendered as pager/composer chrome).  The verified
        # path injects once, then only polls and sends Enter when the adapter
        # still identifies our complete draft as pending.  It is intentionally
        # before the legacy one-Enter path and is backend-neutral: tmux and
        # Windows ConPTY both implement capture_lines/send_text/send_keys.
        if (press_enter and not prompt_response and adapter.name == "codex"
                and self.config.submit_watchdog.enabled):
            verified = self._verified_codex_submit_locked(
                session, text, correlation_id, identity_before, command_before, adapter,
            )
            # That path builds its receipt from the watchdog record rather
            # than from the dict below, so it would otherwise be the ONE
            # path whose result reaches _enrich_receipt with no start time
            # and therefore no submit_latency_ms -- precisely the Codex
            # submit whose latency is most worth measuring. Re-attach the
            # same clock every other path uses so the metric is uniform.
            verified.setdefault("_submit_started_monotonic", submit_started)
            return verified

        self.tmux.send_text(session, text, press_enter=False)
        result: dict[str, Any] = {"sent": True, "enter_sent": False, "characters": len(text),
                                  "press_enter": press_enter, "correlation_id": correlation_id,
                                  "agent_type": adapter.name,
                                  "_submit_started_monotonic": submit_started,
                                  "enter_count": 0, "attempts": 0}
        if not press_enter:
            result["delivery_state"] = DELIVERY_TEXT_SENT
            result["submit_status"] = to_legacy_submit_status(DELIVERY_TEXT_SENT)
            return result
        try:
            typed_snapshot = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
        except TmuxError:
            typed_snapshot = None
        # Same fixed settle window tmux.send_text itself uses for a
        # press_enter=True call -- imported, not duplicated, so there is
        # exactly one place that value is decided.
        time.sleep(_settle_seconds(self.config, adapter.name))
        composer_before = ComposerSnapshot(COMPOSER_UNKNOWN)
        if adapter.submit_policy.uses_composer_evidence:
            composer_before = self._read_composer(session)
            if (text and composer_before.state == COMPOSER_EMPTY
                    and self._ansi_attributes_available() is True):
                composer_before = self._poll_for_composer_draft(
                    session, deadline=time.monotonic() + min(1.0, _verify_timeout_seconds(self.config, adapter.name)))
            result.update(self._composer_fields(composer_before, composer_before))

        # P0 Part A.3: the *second* revalidation point, immediately before
        # the Enter keystroke. Abort (never send Enter, never retarget by
        # name) if either the pinned tmux identity or the foreground
        # command has moved on since the text landed -- e.g. the process
        # that was about to receive this Enter has already exited (command
        # changed) or the session name now answers for an entirely
        # different pane (identity changed). The text itself was already
        # sent and stays sent; only the Enter is withheld.
        try:
            info_at_enter = self.tmux.get_session(session)
        except TmuxError:
            info_at_enter = None
        identity_at_enter = None if info_at_enter is None else SessionIdentity.from_session_info(info_at_enter)
        command_at_enter = (info_at_enter.pane_current_command or "") if info_at_enter is not None else ""
        # Process generation, and the reason it is checked here at all: for a
        # plain shell the foreground-command comparison below can no longer
        # catch a replaced process (see enter_is_safe_after_command_change),
        # and it never could catch the case that matters most -- a pane's shell
        # killed and respawned reports the same name at both ends. tmux's
        # #{pane_pid} is the pid of the process tmux itself spawned for the
        # pane; it does not move while that process lives, and it is the only
        # signal here that distinguishes "the same shell, one command later"
        # from "a different shell wearing the same name". Applied to every
        # adapter, so this revalidation is strictly stronger than what it
        # replaces rather than a relaxation.
        pid_changed = info_at_enter is not None and info_at_enter.pane_pid != info_before.pane_pid
        command_ok = enter_is_safe_after_command_change(adapter, command_before, command_at_enter)
        if (identity_at_enter is None or not identity_before.matches(identity_at_enter)
                or pid_changed or not command_ok):
            result["delivery_state"] = DELIVERY_BLOCKED
            result["submit_status"] = to_legacy_submit_status(DELIVERY_BLOCKED)
            result["error"] = "IDENTITY_CHANGED_MID_SEND"
            if pid_changed:
                detail = (f"the pane's own process was replaced (pid {info_before.pane_pid} -> "
                          f"{info_at_enter.pane_pid})")
            elif identity_at_enter is None or not identity_before.matches(identity_at_enter):
                detail = "the pinned session identity changed"
            else:
                detail = (f"the foreground command changed from {command_before!r} to "
                          f"{command_at_enter!r}, which is not this pane's own shell")
            result["submit_reason"] = (f"{detail} between the text send and the Enter send -- "
                                       "Enter was withheld")
            return result

        empty_receipt = self._empty_composer_receipt(session, adapter, composer_before, typed_snapshot)
        if empty_receipt is not None:
            result.update(empty_receipt)
            return result

        # VERIFY_TEXT, and it belongs HERE -- before ACTIVATE, not after it.
        # An activate-only send (text == "") into an EMPTY composer has nothing
        # to submit, so the Enter has nothing to do and must not be sent at all:
        # pressing it is how three consecutive calls on hp-linux each came back
        # SUBMIT_CONFIRMED while the pane only ever showed "Press up to edit
        # queued messages". Withholding the keystroke is also what keeps this
        # from being one more Enter fired at a target nobody proved was ready.
        if not text and not submit_flow.extract_composer_text(typed_snapshot or []):
            result["delivery_state"] = DELIVERY_UNKNOWN
            result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
            result["submit_outcome"] = submit_flow.NOTHING_TO_SUBMIT
            result["stage"] = "VERIFY_TEXT"
            result["activation_attempts"] = 0
            result["acceptance_evidence"] = []
            result["submit_reason"] = (
                "activate-only send and the composer is empty: there is no prompt to submit, "
                "so Enter was withheld and nothing can be reported as confirmed")
            return result

        self.tmux.send_keys(session, ["Enter"])
        result["enter_sent"] = True
        result["enter_count"] = 1
        result["attempts"] = 1
        if typed_snapshot is None:
            # No reliable pre-Enter baseline to diff against -- verification
            # itself is compromised (a capture failure right after a
            # successful send is unusual but possible, e.g. a fast-closing
            # session). Report unknown rather than guess either way.
            result["delivery_state"] = DELIVERY_UNKNOWN
            result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
            result["submit_reason"] = "could not capture a pre-submit baseline to verify against"
            return result

        # A real interactive shell is different from an Ink/raw-mode agent:
        # once the pre-Enter identity/foreground-command guard above proves
        # the same shell still owns the pane, a successful tmux Enter write is
        # itself the shell's acceptance boundary. A silent foreground command
        # (pytest piped to tail, sleep, a compiler, etc.) can leave the pane
        # byte-identical for the whole short verification window; requiring a
        # redraw therefore produced false DELIVERY_UNKNOWN even though the
        # command was already running. Do NOT generalise this to Claude/Codex:
        # those composers can swallow Enter and still need redraw/adapter
        # evidence and recovery.
        if (adapter.name == "generic"
                and Path(command_before).name.lower().removesuffix(".exe") in SHELL_COMMANDS):
            result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
            result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
            result["submit_reason"] = "confirmed by guarded shell Enter delivery"
            result.setdefault("evidence", []).append("SHELL_ENTER_DELIVERED")
            return result

        # `adapter` was already selected from command_before, above -- reused
        # here rather than recomputed from command_at_enter, which the
        # identity-match check just above already guarantees is identical
        # (this method returns before reaching here otherwise).
        verify_timeout = _verify_timeout_seconds(self.config, adapter.name)

        _, after, reason = self._poll_for_submission(session, typed_snapshot, timeout=verify_timeout)

        # Codex's known debounce/composer-swallow race gets a bounded,
        # evidence-gated Enter retry profile.  This is deliberately before
        # the older Escape+Enter recovery: a second Enter is the least
        # invasive action when the exact draft is still visibly pending.
        # The durable watchdog config is the single policy source.  The
        # retry block below is Codex-only; Claude/unknown agents never enter
        # it and therefore never receive an automatic retry.
        # Per-AGENT submit profile, not the watchdog config. These used to be
        # the same object because config.py rebound one variable name over
        # the other, which made `submit:` and every TERMINAL_MCP_CODEX_SUBMIT_*
        # override dead config -- and would have raised AttributeError here
        # the moment this legacy path ran, since SubmitWatchdogConfig has no
        # enter_interval_ms/verify_after_each_enter/fixed_enter_count.
        profile = _submit_profile_for(self.config, adapter.name)
        if (not prompt_response and adapter.name == "codex"
                and (profile.max_enter_attempts > 1 or profile.fixed_enter_count > 0)):
            confirmed, latest = self._poll_for_ack_evidence(
                session, typed_snapshot, after, adapter, text,
                deadline=time.monotonic() + profile.enter_interval_ms / 1000.0,
            ) if profile.verify_after_each_enter else (False, after)
            if confirmed:
                result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
                result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
                result["evidence"] = ["OUTPUT_CHANGED"]
                return result
            attempt_limit = max(profile.max_enter_attempts, profile.fixed_enter_count)
            for attempt in range(2, attempt_limit + 1):
                pending = (
                    latest is not None
                    and adapter.stuck_composer_evidence(typed_snapshot, latest)
                    and adapter.safe_recovery_allowed(latest)
                    and _sent_text_echoed(latest, text)
                )
                if not pending and profile.fixed_enter_count <= 0:
                    break
                # Re-pin identity and command immediately before every retry.
                try:
                    retry_info = self.tmux.get_session(session)
                except TmuxError:
                    retry_info = None
                retry_identity = (None if retry_info is None else SessionIdentity.from_session_info(retry_info))
                retry_command = (retry_info.pane_current_command or "") if retry_info is not None else ""
                if (retry_identity is None or not identity_before.matches(retry_identity)
                        or retry_command != command_before):
                    break
                time.sleep(profile.enter_interval_ms / 1000.0)
                self.tmux.send_keys(session, ["Enter"])
                result["enter_count"] = attempt
                result["attempts"] = attempt
                if profile.fixed_enter_count > 0:
                    result.setdefault("evidence", []).append("FIXED_ENTER_FALLBACK")
                result.setdefault("evidence", []).append("PENDING_COMPOSER_RETRY")
                try:
                    latest = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
                except TmuxError:
                    latest = None
                if latest is None:
                    break
                confirmed, latest = self._poll_for_ack_evidence(
                    session, typed_snapshot, latest, adapter, text,
                    deadline=time.monotonic() + profile.enter_interval_ms / 1000.0,
                ) if profile.verify_after_each_enter else (False, latest)
                if confirmed:
                    result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
                    result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
                    result.setdefault("evidence", []).append("OUTPUT_CHANGED")
                    result["submit_reason"] = f"confirmed after {attempt} Enter attempts"
                    return result
            result["delivery_state"] = DELIVERY_UNKNOWN
            result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
            result["submit_reason"] = "Codex submission remained unconfirmed after evidence-gated Enter retries"
            return result

        # Escape+Enter recovery: gated strictly on this specific adapter's
        # own evidence for this specific attempt -- see the adapter
        # docstrings (adapters.py) for exactly what each requires. Never a
        # generic "anything unconfirmed" trigger. Checked *before* (takes
        # precedence over) the base submit_ack_evidence check below: a
        # composer that redrew without genuine progress can still look
        # "confirmed" under a bare diff, which is exactly the false
        # positive recovery exists to catch -- so an adapter proving its
        # specific stuck-composer signature overrides that bare diff,
        # rather than only kicking in when the bare check already failed.
        needs_recovery = (
            not prompt_response
            and after is not None
            and adapter.stuck_composer_evidence(typed_snapshot, after)
            and adapter.safe_recovery_allowed(after)
        )
        if needs_recovery:
            # URGENT bugfix hardening (per explicit review): identity-pin
            # plus "no WORKING evidence" is NOT sufficient by itself to
            # safely retry Escape+Enter -- a quiet/unchanged screen or a
            # missing spinner only proves the target isn't visibly busy,
            # never that THIS attempt's own draft is still the one sitting
            # in the composer. Before any recovery keystroke, positively
            # re-verify, from a FRESH capture taken right here (not the
            # now-several-ms-old `after` the needs_recovery decision above
            # was made from):
            #   1. identity/foreground command still match this attempt's
            #      pinned values (symmetric with the two P0 Part A.3 checks
            #      already done before the text-send and the first Enter);
            #   2. the composer still shows the known stuck-composer
            #      pattern (not, e.g., now confirmed, or now showing active
            #      work that started between polls); AND
            #   3. this exact attempt's own sent text is still visibly
            #      present (_sent_text_echoed) -- proof the pending draft
            #      is genuinely still OURS, not a different/later one (a
            #      real user's own edit, or another caller's send) that
            #      happened to also leave no WORKING evidence.
            # Any of these failing withholds recovery entirely (no Escape,
            # no Enter, no retarget by name) rather than risk submitting
            # someone else's pending text.
            try:
                info_at_recovery = self.tmux.get_session(session)
                recheck_snapshot = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
            except TmuxError:
                info_at_recovery = None
                recheck_snapshot = None
            identity_at_recovery = (None if info_at_recovery is None
                                    else SessionIdentity.from_session_info(info_at_recovery))
            command_at_recovery = ((info_at_recovery.pane_current_command or "")
                                   if info_at_recovery is not None else "")
            identity_ok = (identity_at_recovery is not None and identity_before.matches(identity_at_recovery)
                          and command_at_recovery == command_before)
            draft_still_pending = (
                identity_ok and recheck_snapshot is not None
                and adapter.stuck_composer_evidence(typed_snapshot, recheck_snapshot)
                and _sent_text_echoed(recheck_snapshot, text)
            )
            if not draft_still_pending:
                result["delivery_state"] = DELIVERY_UNKNOWN
                result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
                result["submit_reason"] = (
                    "recovery was withheld -- could not positively re-verify, immediately before "
                    "retrying, that this attempt's own draft is still the one pending in the composer"
                )
                return result
            pre_recovery_snapshot = recheck_snapshot  # diff the recovery's own effect against *this*, not the original
            self.tmux.send_keys(session, ["Escape"])
            time.sleep(SEND_TEXT_ENTER_SETTLE_SECONDS)
            self.tmux.send_keys(session, ["Enter"])
            result["recovery_attempted"] = True
            result["enter_count"] = max(int(result.get("enter_count", 1)), 2)
            result["attempts"] = result["enter_count"]
            _, after2, _ = self._poll_for_submission(session, pre_recovery_snapshot,
                                                      timeout=RECOVERY_VERIFY_TIMEOUT_SECONDS)
            confirmed2 = after2 is not None and adapter.submit_ack_evidence(pre_recovery_snapshot, after2, text)
            if confirmed2:
                result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
                result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
                result["submit_reason"] = "confirmed after Escape+Enter recovery"
            else:
                result["delivery_state"] = DELIVERY_UNKNOWN
                result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
                result["submit_reason"] = "still unconfirmed after Escape+Enter recovery"
            return result

        # P0 "direct send" bugfix (real, live-reproduced root cause: a
        # ChatGPT-originated prompt into a Windows Claude session
        # intermittently needed several manual re-sends before it
        # visibly "took"): _poll_for_submission above stops at the FIRST
        # pane change it sees and hands that single snapshot to
        # submit_ack_evidence -- but a Claude Code Ink redraw is not
        # atomic: live capture instrumented against a real dell-5530
        # session (disposable claude-diag-* sessions, never window/
        # window2) showed the footer switching to its "esc to interrupt"
        # busy indicator BEFORE the just-typed prompt's own echo line has
        # rendered into the scrollback above it, on some sends. Landing a
        # single capture in exactly that transitional frame makes
        # submit_ack_evidence's own (deliberately stricter, item 3's own
        # "tránh false positive") busy-window echo requirement fail --
        # not because the send didn't work (the real Claude response
        # always DID land moments later in every repro), but because the
        # ONE frame checked happened to be too early. Reproduced 9/9
        # times in one real run once a session had a couple of prior
        # turns of scrollback (tests/test_send_verification.py's own new
        # regression tests simulate this exact transitional-frame
        # sequence without a real CLI).
        #
        # Fix: never commit to "unconfirmed" off a single frame -- keep
        # polling (bounded by the SAME already-elapsed verify_timeout
        # budget, never a longer worst-case latency than before) for
        # submit_ack_evidence to actually pass, the same "wait for the
        # real condition, not a fixed sleep" principle this project
        # already uses for _poll_for_submission itself. A send that
        # genuinely never gets accepted (a real stuck composer, a truly
        # dead session) still correctly times out into DELIVERY_UNKNOWN
        # -- this only removes the false negative for a send that WAS
        # about to be, and genuinely is, accepted.
        # P1 2026-09-15: what this attempt is entitled to claim an echo of.
        #
        # `text` is what THIS call typed. When it is empty -- the activate-only
        # shape, terminal_send_text("", press_enter=True) -- `_sent_text_echoed`
        # treats it as trivially satisfied by design, which silently removes the
        # busy-window guard that is the ONLY thing standing between a spinner
        # tick and a false SUBMIT_CONFIRMED. Measured live on hp-linux: three
        # consecutive activate-only calls into an ALREADY EMPTY composer each
        # returned SUBMIT_CONFIRMED with submit_reason null, while the pane
        # showed "Press up to edit queued messages" and no turn began; a fourth,
        # with the agent idle and the composer empty, returned SUBMIT_CONFIRMED
        # against a byte-identical pane.
        #
        # So an activate-only call attributes the COMPOSER's own content, the
        # same rule _send_enter_key_verified_locked already uses for a bare
        # Enter. If the composer is empty too, there is nothing this Enter could
        # have submitted and no evidence could honestly confirm one.
        # An activate-only send attributes the COMPOSER's own content as the echo
        # to require. Passing "" instead makes _sent_text_echoed trivially true
        # by design, which removes the busy-window guard entirely and lets a
        # spinner tick confirm a submission that never happened. The empty-
        # composer case never reaches here -- VERIFY_TEXT withheld the Enter.
        expected_echo = text or submit_flow.extract_composer_text(typed_snapshot)
        confirmed, after = self._poll_for_ack_evidence(session, typed_snapshot, after, adapter,
                                                       expected_echo,
                                                       deadline=time.monotonic() + verify_timeout)
        composer_after = self._read_composer(session) if adapter.submit_policy.uses_composer_evidence else ComposerSnapshot(COMPOSER_UNKNOWN)
        result.update(self._composer_fields(composer_before, composer_after))
        if confirmed and _composer_still_holds_prompt(composer_before, composer_after, text):
            # A just-booted Claude can take ~1s to act on the Enter. Re-read
            # briefly before calling it stuck, so a late-but-real submit is
            # not reported as uncertain.
            recheck_deadline = time.monotonic() + COMPOSER_VETO_RECHECK_SECONDS
            while time.monotonic() < recheck_deadline:
                time.sleep(SEND_VERIFY_POLL_INTERVAL_SECONDS)
                composer_after = self._read_composer(session)
                if not _composer_still_holds_prompt(composer_before, composer_after, text):
                    result.update(self._composer_fields(composer_before, composer_after))
                    break
        if confirmed and _composer_still_holds_prompt(composer_before, composer_after, text):
            # Issue #52: ADAPTER_ACK is a pane-diff rule, and a booting TUI, a
            # dialog or a wrapped draft all move rows above the last line. A
            # composer that STILL holds the prompt after the Enter is direct
            # evidence the agent never received it, so it vetoes the ack.
            # One Enter was already delivered: report it, never resend text.
            result.update(delivery_state=DELIVERY_ACTIVATION_UNCERTAIN,
                          submit_status=to_legacy_submit_status(DELIVERY_ACTIVATION_UNCERTAIN),
                          evidence=["ADAPTER_ACK", "COMPOSER_STILL_HOLDS_DRAFT"],
                          submit_reason=("adapter ack vetoed: the composer still holds the prompt "
                                         "after Enter (STUCK_COMPOSER); do not resend text"))
            return result
        if confirmed:
            result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
            result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
            result["evidence"] = ["ADAPTER_ACK"]
            if composer_before.has_draft and composer_after.is_empty:
                result["evidence"].append("COMPOSER_RELEASED")
            result["submit_reason"] = ("confirmed via adapter ack evidence"
                                       + ("" if text else " (echo attributed to the composer's own "
                                                          "content, not to an empty sent text)"))
            return result

        # The prompt may be typed in full but STAGED -- parked in a multiline
        # editor whose Enter inserts a newline rather than submitting, with a
        # footer naming the real submit key (Claude Code's `ctrl+x ctrl+s to
        # send now`). That is the recurring "prompt sent but not running"
        # report: the send looked finished, the agent never started.
        # ClaudeAdapter.submit_ack_evidence now refuses to confirm off that
        # state, which is what brings the flow HERE instead of returning a
        # false SUBMIT_CONFIRMED above; pressing the key the target itself is
        # advertising is the one action that actually submits it.
        staged = self._submit_staged_editor_locked(
            session, text, adapter, result, identity_before, command_before,
            verify_timeout=verify_timeout)
        if staged is not None:
            return staged
        if composer_before.has_draft and draft_contains(composer_after, composer_before.draft_text):
            result.update(delivery_state=DELIVERY_ACTIVATION_UNCERTAIN,
                          submit_status=to_legacy_submit_status(DELIVERY_ACTIVATION_UNCERTAIN),
                          evidence=["COMPOSER_STILL_HOLDS_DRAFT"],
                          submit_reason="one Enter was delivered but the draft is still present; do not resend text")
            return result

        result["delivery_state"] = DELIVERY_UNKNOWN
        result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
        # Direct-send bugfix: `reason` (from _poll_for_submission, above)
        # only ever says "the pane changed" or "the pane never changed" --
        # by the time we get here, the pane DID change (reason=="confirmed"
        # is the common case) but adapter.submit_ack_evidence never
        # actually passed within the whole verify_timeout budget, which
        # "confirmed" alone would misleadingly contradict. A caller-
        # facing reason string must describe THAT, not silently repeat a
        # word that means something different at this point in the flow.
        result["submit_reason"] = (
            "the pane changed but no adapter-specific submission evidence was found within the "
            "verification window" if reason == "confirmed" else reason
        )
        return result

    def _submit_staged_editor_locked(self, session: str, text: str, adapter: Any,
                                      result: dict[str, Any], identity_before: SessionIdentity,
                                      command_before: str, *, verify_timeout: float) -> dict[str, Any] | None:
        """One bounded, evidence-gated press of the submit key a STAGED
        editor is itself advertising. Returns the finished result when the
        attempt ran, or None when it was not applicable/not safe -- in which
        case the caller's normal DELIVERY_UNKNOWN reporting continues
        untouched.

        The attribution rules are deliberately the same ones the Escape+Enter
        recovery already uses, and for the same reason: `ctrl+x ctrl+s`
        submits whatever is in the editor, so it must never be pressed on a
        buffer this attempt cannot prove is its own.

          1. a FRESH capture taken right here decides -- never the older
             `after` that got us here;
          2. identity and foreground command still match this attempt's
             pinned values;
          3. the staged footer is still on screen in that fresh capture; AND
          4. this attempt's own text is still visibly staged in it.

        Never loops (one press, one verification), never re-injects the
        prompt, and never upgrades the outcome on its own: only real adapter
        ack evidence measured across the keypress can confirm.
        """
        try:
            info_now = self.tmux.get_session(session)
            staged_snapshot = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
        except TmuxError:
            return None
        if staged_snapshot is None or not adapter.staged_submit_keys(staged_snapshot):
            return None
        identity_now = None if info_now is None else SessionIdentity.from_session_info(info_now)
        command_now = (info_now.pane_current_command or "") if info_now is not None else ""
        if (identity_now is None or not identity_before.matches(identity_now)
                or command_now != command_before):
            return None
        expected_echo = text or submit_flow.extract_composer_text(staged_snapshot)
        if not expected_echo or not _sent_text_echoed(staged_snapshot, expected_echo):
            # The editor is staged, but not with our text -- someone else's
            # draft, or ours already gone. Submitting it would be submitting
            # a buffer we cannot attribute; report honestly instead.
            result["staged_editor_detected"] = True
            result["delivery_state"] = DELIVERY_UNKNOWN
            result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
            result["submit_reason"] = (
                "the target is holding a staged editor buffer, but this attempt's own text is no "
                "longer the one staged in it -- the submit key was withheld rather than submitting "
                "a buffer that cannot be attributed to this send")
            return result
        keys = list(adapter.staged_submit_keys(staged_snapshot))
        self.tmux.send_keys(session, keys)
        result["staged_editor_detected"] = True
        result["staged_submit_attempted"] = True
        result["staged_submit_keys"] = keys
        result["submit_key"] = "+".join(keys)
        _, after_keys, _ = self._poll_for_submission(session, staged_snapshot, timeout=verify_timeout)
        confirmed = (after_keys is not None
                     and adapter.submit_ack_evidence(staged_snapshot, after_keys, expected_echo))
        if confirmed:
            result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
            result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
            result["submit_reason"] = (
                f"confirmed after submitting the staged editor with {result['submit_key']}")
            return result
        # Still staged, or consumed with no evidence either way. Both are
        # unproven; neither may be reported as a submission.
        result["delivery_state"] = DELIVERY_UNKNOWN
        result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
        result["submit_reason"] = (
            f"the prompt was staged in the target's multiline editor and {result['submit_key']} was "
            "sent once, but no adapter evidence confirmed the submission within the verification "
            "window -- the prompt may still be sitting unsent")
        return result

    def _verified_codex_submit_locked(self, session: str, text: str, correlation_id: str,
                                      identity_before: SessionIdentity, command_before: str,
                                      adapter: Any) -> dict[str, Any]:
        """Codex-only durable submit path; never types the prompt twice."""
        key = f"codex:{session}:{correlation_id}"
        record, _ = self.submissions.create(idempotency_key=key, session=session,
                                            agent_type=adapter.name, prompt=text)
        # Baseline is the post-injection composer frame, never the pre-send
        # screen. Comparing against the latter can mistake the text injection
        # itself for execution evidence.
        baseline: list[str] | None = None
        has_submitted_enter = False
        enter_calls = 0
        queue_followup_requested = False
        queue_followup_sent = False
        activation_key = ""
        settle_pending = False

        def capture() -> list[str]:
            nonlocal settle_pending
            if settle_pending:
                # The watchdog has persisted INJECTED before this callback.
                # Keep the settle out of the injection-to-persistence window.
                settle_pending = False
                time.sleep(min(2.0, max(0.001, _settle_seconds(self.config, adapter.name))))
            return self.tmux.capture_lines(session, CODEX_SEND_VERIFY_LINES)

        def inject(prompt: str) -> None:
            nonlocal settle_pending
            self.tmux.send_text(session, prompt, press_enter=False)
            # Text-only injection bypasses the transport's settle. Restore
            # that bounded delay before observing the draft or sending Enter.
            settle_pending = True

        def send_enter() -> None:
            nonlocal has_submitted_enter, enter_calls, queue_followup_requested
            nonlocal queue_followup_sent, activation_key
            info = self.tmux.get_session(session)
            current = None if info is None else SessionIdentity.from_session_info(info)
            command = "" if info is None else (info.pane_current_command or "")
            if current is None or not identity_before.matches(current) or command != command_before:
                raise TmuxError("IDENTITY_CHANGED_BEFORE_RETRY")
            enter_calls += 1
            if queue_followup_requested:
                self.tmux.send_keys(session, ["Tab"])
                queue_followup_requested = False
                queue_followup_sent = True
                activation_key = "Tab"
                return
            # Codex's known composer-swallow signature can require clearing
            # the still-focused composer before the final bounded retry. This
            # is still one Enter attempt (and never re-injects text); pager /
            # incomplete-buffer paths never reach this callback.
            if enter_calls >= 2:
                self.tmux.send_keys(session, ["Escape"])
                time.sleep(SEND_TEXT_ENTER_SETTLE_SECONDS)
            self.tmux.send_keys(session, ["Enter"])
            has_submitted_enter = True
            activation_key = "Enter"

        def evidence(lines: list[str], current: Submission) -> tuple[str, str]:
            nonlocal baseline, queue_followup_requested
            if adapter.identify_target_state(lines) == "waiting":
                return "PAGER", "approval_or_pager_visible"
            if (queue_followup_sent and _codex_followup_queued(lines)
                    and not _codex_followup_queued(baseline or [])):
                return ACK_RUNNING, "followup_queued_after_tab"
            if queue_followup_sent:
                # A working composer must never fall through to Enter after
                # the Tab queue action. Keep observing for the explicit
                # queued/consumed acknowledgement only.
                return "INCOMPLETE", "followup_queue_evidence_pending"
            if (adapter.identify_target_state(lines) == "running"
                    and _codex_followup_queue_prompt_present(lines)
                    and _codex_composer_buffer_complete(lines, text)):
                baseline = list(lines)
                queue_followup_requested = True
                return "COMPOSER", "working_followup_requires_tab"
            if not has_submitted_enter:
                # Every pre-activation frame must prove the complete live
                # draft. A prefix, historical paste marker, or stale working
                # footer cannot authorize Enter, even after a redraw.
                if not _codex_composer_buffer_complete(lines, text):
                    return "INCOMPLETE", "composer_buffer_not_fully_observed"
                baseline = list(lines)
                return "COMPOSER", "draft_still_in_composer"
            if _codex_draft_in_composer(lines, text):
                return "COMPOSER", "draft_still_in_composer"
            if (has_submitted_enter and baseline is not None
                    and _codex_draft_in_composer(baseline, text)
                    and not _codex_composer_marker_present(lines)):
                return (ACK_RUNNING if adapter.identify_target_state(lines) == "running" else ACK_ACCEPTED,
                        "composer_cleared_after_enter")
            # A working footer or adapter delta is only attributable to
            # THIS submission after at least one Enter was actually sent.
            # Before that it may be stale activity from a previous turn.
            if has_submitted_enter and adapter.identify_target_state(lines) == "running":
                return ACK_RUNNING, "adapter_working_indicator_after_enter"
            if (has_submitted_enter and baseline is not None
                    and adapter.submit_ack_evidence(baseline, lines, text)):
                state = ACK_RUNNING if adapter.identify_target_state(lines) == "running" else ACK_ACCEPTED
                return state, "adapter_execution_evidence_after_enter"
            # No re-injection or recovery Enter without attributable draft
            # evidence after the first activation attempt.
            if has_submitted_enter and not _codex_composer_buffer_complete(lines, text):
                return "INCOMPLETE", "recovery withheld: composer_cleared_without_execution_evidence"
            return "COMPOSER", "draft_still_in_composer"

        try:
            # Per-run Enter budget for THIS foreground call. Two config
            # objects have a say and they compose in one direction only:
            #
            #   submit_watchdog.max_enter_attempts -- the verified path's own
            #     contract floor: the normal Enter plus at most one
            #     evidence-gated Escape+Enter recovery.
            #   submit.<agent>.max_enter_attempts -- the per-agent profile
            #     (config.yaml's `submit:` block). It may RAISE that budget
            #     for an agent with a known composer race; it must never
            #     lower it below the contract, because its programmatic
            #     default is the LEGACY single-Enter value (SubmitConfig's own
            #     comment; tests/test_submit_config_wiring.py pins it) and
            #     feeding that straight in capped this path at ONE Enter --
            #     which made the recovery below structurally dead code, since
            #     send_enter's `enter_calls >= 2` branch could never run.
            #
            # max_total_enters stays the hard ceiling over both: the durable
            # per-submission budget this foreground run shares with every
            # background watcher pass.
            profile = _submit_profile_for(self.config, adapter.name)
            contract_attempts = self.submit_watchdog.config.max_enter_attempts
            per_run_attempts = min(
                max(int(getattr(profile, "max_enter_attempts", 0) or 0), contract_attempts),
                self.submit_watchdog.config.max_total_enters,
            )
            direct_watchdog = self.submit_watchdog
            if per_run_attempts != contract_attempts:
                direct_watchdog = VerifiedSubmitWatchdog(
                    self.submissions,
                    WatchdogConfig(
                        poll_interval_seconds=self.submit_watchdog.config.poll_interval_seconds,
                        timeout_seconds=self.submit_watchdog.config.timeout_seconds,
                        max_enter_attempts=per_run_attempts,
                        max_total_enters=self.submit_watchdog.config.max_total_enters,
                        retry_agent_types=self.submit_watchdog.config.retry_agent_types,
                    ),
                )
            result = direct_watchdog.run(record.submission_id, capture=capture,
                                         send_enter=send_enter, evidence=evidence,
                                         inject=inject)
        except (TmuxError, ValueError) as exc:
            self.submissions.update(record.submission_id, ack_state=ACK_STUCK, evidence=str(exc))
            result = self.submissions.get(record.submission_id).public()  # type: ignore[union-attr]
        state = result["ack_state"]
        actual_enter_count = 0 if activation_key == "Tab" else result["enter_count"]
        enter_count = actual_enter_count
        delivery = (
            DELIVERY_SUBMIT_CONFIRMED
            if state in (ACK_ACCEPTED, ACK_RUNNING) and enter_count > 0
            else DELIVERY_UNKNOWN
        )
        if queue_followup_sent and state in (ACK_ACCEPTED, ACK_RUNNING):
            delivery = DELIVERY_SUBMIT_CONFIRMED
        elif not activation_key:
            # No Enter and no Tab ever reached the pane: the draft is still
            # sitting in the composer. That is a definite answer, not an
            # unknown one -- DELIVERY_UNKNOWN ("Enter was written") parked
            # the queue task as uncertain and let it mistake the injected
            # draft for post-submit output.
            delivery = DELIVERY_TEXT_SENT
        return {
            "sent": True, "enter_sent": activation_key == "Enter",
            "characters": len(text), "press_enter": True, "correlation_id": correlation_id,
            "agent_type": adapter.name, "submission_id": result["submission_id"],
            "ack_state": state, "attempts": result["attempts"],
            "activation_attempts": result["enter_count"],
            "enter_count": actual_enter_count, "evidence": result["evidence"],
            "first_enter_effect": ("working_followup_tab" if queue_followup_sent
                                    else result.get("first_enter_effect", "unknown")),
            "recovery_enter_sent": (False if queue_followup_sent
                                     else bool(result.get("recovery_enter_sent", result["enter_count"] > 1))),
            "queue_followup_sent": queue_followup_sent,
            "submit_key": activation_key or None,
            "composer_before": result.get("composer_before", "unknown"),
            "composer_after": result.get("composer_after", "unknown"),
            "submit_latency_ms": result.get("submit_latency_ms"),
            **({"recovery_attempted": True,
               "recovery_enter_count": result["enter_count"] - 1}
               if result["enter_count"] > 1 and not queue_followup_sent else {}),
            "delivery_state": delivery, "submit_status": to_legacy_submit_status(delivery),
            "submit_reason": (
                "followup_queued_after_tab" if queue_followup_sent and state in (ACK_ACCEPTED, ACK_RUNNING)
                else
                (next((item for item in reversed(result["evidence"]) if "withheld" in item),
                      result["evidence"][-1])
                 if delivery == DELIVERY_UNKNOWN and result["evidence"]
                 else "verified-submit-watchdog")
                if state != ACK_ACCEPTED or result["enter_count"] <= 1
                else "verified-submit-watchdog recovery"
            ),
        }

    def _read_composer(self, session: str) -> ComposerSnapshot:
        """Read the target's composer from an ANSI-PRESERVING capture.

        `ansi=True` is the whole point: `tmux capture-pane -p` without
        `-e` strips every SGR attribute, which is exactly what made a dim
        ghost suggestion indistinguishable from a real pending draft and
        produced the live incident this fix exists for. Backend-neutral --
        capture_lines(..., ansi=...) is on the SessionBackend Protocol and
        implemented by both TmuxClient and the Windows ConPTY backend
        (where `ansi` is a documented no-op, so read_composer correctly
        degrades to COMPOSER_UNKNOWN rather than guessing).

        Never raises: a capture failure is COMPOSER_UNKNOWN, which every
        caller must treat as "cannot tell", never as "nothing to submit".
        """
        lines = self._safe_ansi_capture(session)
        if lines is None:
            return ComposerSnapshot(COMPOSER_UNKNOWN)
        return read_composer(lines, attributes_available=self._ansi_attributes_available())

    def _poll_for_composer_draft(self, session: str, *, deadline: float) -> ComposerSnapshot:
        """Bounded wait for the composer to show a REAL draft after a text
        write. Returns as soon as one is visible, or the last reading at
        the deadline (EMPTY/UNKNOWN, both of which the caller treats as
        "no composer evidence available" rather than as a verdict).

        Bounded and deterministic: one deadline, one poll interval, no
        retry of anything -- not one extra byte is written to the target
        by this method.
        """
        snapshot = self._read_composer(session)
        while snapshot.state != COMPOSER_DRAFT and time.monotonic() < deadline:
            time.sleep(SEND_VERIFY_POLL_INTERVAL_SECONDS)
            snapshot = self._read_composer(session)
        return snapshot

    @staticmethod
    def _composer_fields(before: ComposerSnapshot, after: ComposerSnapshot) -> dict[str, Any]:
        """The before/after composer evidence attached to every receipt of
        a composer-evidence send. Deliberately includes `ghost_text`: an
        operator staring at a pane that appears to show their prompt needs
        to be told, in the receipt itself, that what they are looking at
        is the CLI's own dim suggestion and not their pending text --
        otherwise the receipt is technically correct and still leads
        straight back to the false conclusion that caused the incident."""
        fields: dict[str, Any] = {
            "composer_before": before.state,
            "composer_after": after.state,
        }
        if before.draft_text:
            fields["composer_draft_before"] = before.draft_text[:200]
        if after.draft_text:
            fields["composer_draft_after"] = after.draft_text[:200]
        ghost = after.ghost_text or before.ghost_text
        if ghost:
            fields["composer_ghost_text"] = ghost[:200]
        return fields

    def _safe_ansi_capture(self, session: str) -> list[str] | None:
        """ANSI-preserving capture that never raises -- None when
        unavailable. The TypeError guard covers a third-party/test backend
        whose capture_lines predates the `ansi` keyword: degrading to
        "cannot tell" is strictly better than crashing a send on it."""
        try:
            return self.tmux.capture_lines(session, SEND_VERIFY_LINES, ansi=True)
        except (TmuxError, TypeError):
            return None

    def _ansi_attributes_available(self) -> bool | None:
        """Whether this backend's ANSI capture really carries SGR runs --
        asked of the backend, never inferred from the capture (see
        composer.read_composer's docstring for why inference is wrong).
        None for a backend that does not declare the capability at all, in
        which case read_composer falls back to its own auto-detection."""
        return getattr(self.tmux, "ansi_capture_supported", None)

    def _empty_composer_receipt(self, session: str, adapter: Any,
                                before: ComposerSnapshot, plain: list[str] | None) -> dict[str, Any] | None:
        """Withhold activation only after two positive empty readings."""
        if (not adapter.submit_policy.require_draft_before_enter
                or before.state != COMPOSER_EMPTY
                or adapter.identify_target_state(plain or []) == TARGET_WAITING):
            return None
        time.sleep(_settle_seconds(self.config, adapter.name))
        confirm = self._read_composer(session)
        if confirm.state != COMPOSER_EMPTY:
            return None
        return {
            "enter_sent": False, "enter_count": 0, "attempts": 0,
            "delivery_state": DELIVERY_NOT_ACTIVATED,
            "submit_status": to_legacy_submit_status(DELIVERY_NOT_ACTIVATED),
            "evidence": ["COMPOSER_EMPTY"],
            "submit_outcome": submit_flow.NOTHING_TO_SUBMIT,
            "submit_reason": "no Enter was sent: the composer is empty; send the prompt text itself"
                + (f"; {confirm.ghost_text[:120]!r} is a dim suggestion, not pending input"
                   if confirm.ghost_text else ""),
            **self._composer_fields(before, confirm),
        }

    def _poll_for_ack_evidence(self, session: str, typed_snapshot: list[str], first_after: list[str] | None,
                               adapter: Any, text: str, *, deadline: float) -> tuple[bool, list[str] | None]:
        """Keeps checking `adapter.submit_ack_evidence(typed_snapshot,
        <latest capture>, text)` against fresh captures until it passes
        or `deadline` (an ABSOLUTE time.monotonic() value -- the caller's
        own already-computed verify_timeout budget, shared with
        _poll_for_submission above it, never a separate/additional
        window) is reached. `first_after` (already captured by
        _poll_for_submission) is checked first, for free, before any
        extra capture_lines call -- the common case (evidence already
        present on the very first detected change) costs nothing extra
        over the old single-shot check. Returns (confirmed, last_capture)
        -- last_capture is always the most recent one seen, for the
        caller's own DELIVERY_UNKNOWN evidence even on a genuine
        timeout."""
        def acknowledged(lines: list[str]) -> bool:
            if not adapter.submit_ack_evidence(typed_snapshot, lines, text):
                return False
            if adapter.name != "codex" and adapter.submit_policy.uses_composer_evidence:
                if draft_contains(self._read_composer(session), text):
                    return False
            if adapter.name == "codex" and text and _codex_draft_in_composer(lines, text):
                # Issue #52: pane progress elsewhere (a modal, a boot redraw)
                # must not confirm while Codex's composer still holds the draft.
                return False
            return True

        after = first_after
        if after is not None and acknowledged(after):
            return True, after
        while time.monotonic() < deadline:
            time.sleep(SEND_VERIFY_POLL_INTERVAL_SECONDS)
            try:
                after = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
            except TmuxError:
                return False, after
            if acknowledged(after):
                return True, after
        return False, after

    def _poll_for_submission(self, session: str, typed_snapshot: list[str], *,
                             timeout: float = SEND_VERIFY_TIMEOUT_SECONDS) -> tuple[bool, list[str] | None, str]:
        """The base verification loop: poll until the pane's tail differs
        from `typed_snapshot` (captured right after the text landed, before
        Enter) or `timeout` elapses (SEND_VERIFY_TIMEOUT_SECONDS for every
        caller except RECOVERY_ELIGIBLE_COMMANDS, which use the wider
        RECOVERY_VERIFY_TIMEOUT_SECONDS instead -- see the caller). NOT a
        substring/marker match against the sent text here -- a real
        target's own confirmation output can legitimately echo the
        submitted text back (e.g. "SUBMITTED: <text>"), which would falsely
        look like "still pending" under a marker-suffix check; comparing
        against the precise pre-Enter snapshot has no such false positive.
        (RECOVERY_ELIGIBLE_COMMANDS layers an additional, narrowly-scoped
        genuine-progress check on top of this in the caller -- seeing this
        loop alone report "confirmed" is not sufficient proof for those.)
        Returns (confirmed, last_capture, reason)."""
        deadline = time.monotonic() + timeout
        after: list[str] | None = None
        while True:
            try:
                after = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
            except TmuxError:
                return False, None, "post-send capture failed"
            if after != typed_snapshot:
                return True, after, "confirmed"
            if time.monotonic() >= deadline:
                return False, after, "the pane looked identical to its pre-Enter state throughout the verification window"
            time.sleep(SEND_VERIFY_POLL_INTERVAL_SECONDS)

    def terminal_send_text(self, session: str, text: str, press_enter: bool = False,
                           dry_run: bool = False, idempotency_key: str | None = None, *,
                           prompt_response: bool = False,
                           require_idle: bool = False,
                           origin: str | None = None, trace_id: str | None = None,
                           parent_turn_id: str | None = None, depth: int = 0) -> dict[str, Any]:
        """idempotency_key (P0-4, optional): if provided, a repeat call
        with the same key never sends twice -- it returns the original
        stored result instead, durable across a process restart. Manual/
        dashboard callers can generate one (e.g. a UUID) for this
        guarantee; omitted entirely, behavior is unchanged from before.

        origin/trace_id/parent_turn_id/depth (P11 loop-protection metadata,
        docs/prompt-submission.md): schema preparation for a future agent-
        bridge (e.g. a ChatGPT-Web adapter turn re-entering a Codex/Claude
        session) -- unused by every current caller (every MCP tool,
        dashboard, Supervisor v2 all omit them, so behavior is completely
        unchanged). `depth` is the one value actually enforced today: a
        caller passing depth greater than config.max_agent_bridge_depth is
        refused fail-closed, before anything is sent, rather than silently
        allowing an unbounded agent-to-agent forwarding chain. The other
        three are recorded to the audit log (never exposed to any tool
        schema) purely for future cross-system trace reconciliation."""
        action = "send_text"
        if depth > self.config.max_agent_bridge_depth:
            response = {"error": "AGENT_BRIDGE_DEPTH_EXCEEDED", "session": session, "depth": depth,
                        "max_agent_bridge_depth": self.config.max_agent_bridge_depth}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter,
                                      origin=origin, trace_id=trace_id, parent_turn_id=parent_turn_id, depth=depth)
        if error := self._input_guard(session):
            return self._audit_result(error, action=action, session=session, text=text, press_enter=press_enter)
        if not self.config.input_policy.allow_send_text:
            response = {"error": "ACTION_NOT_ALLOWED", "session": session}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if "\x00" in text:
            response = {"error": "INVALID_TEXT", "session": session}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if len(text) > self.config.input_policy.max_text_length:
            response = {"error": "INPUT_TOO_LARGE", "session": session, "max_text_length": self.config.input_policy.max_text_length}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if dry_run:
            response = {"session": session, "would_send": True, "dry_run": True,
                        "characters": len(text), "press_enter": press_enter,
                        "prompt_response": prompt_response}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        try:
            response = {"session": session,
                        **self._send_text_and_verify(session, text, press_enter,
                                                     idempotency_key=idempotency_key,
                                                     prompt_response=prompt_response,
                                                     require_idle=require_idle)}
            if prompt_response and "error" not in response:
                response["prompt_response"] = True
        except TmuxError as exc:
            response = {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
        return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter,
                                  origin=origin, trace_id=trace_id, parent_turn_id=parent_turn_id, depth=depth)

    def terminal_send_keys(self, session: str, keys: list[str],
                           confirm_sensitive: bool = False) -> dict[str, Any]:
        action = "send_keys"
        if error := self._input_guard(session):
            return self._audit_result(error, action=action, session=session, keys=keys)
        # Permission-model normalization (P9, docs/prompt-submission.md):
        # raw key sends are a distinct capability from text/prompt
        # submission (terminal_send_text/_bound) -- a deployment can now
        # disable this specific path while send_prompt keeps working.
        # Defaults to True: every existing config.yaml is unaffected.
        if not self.config.permissions.allow_send_keys:
            response = {"error": "SEND_KEYS_DISABLED", "session": session}
            return self._audit_result(response, action=action, session=session, keys=keys)
        allowed = set(self.config.input_policy.allow_keys)
        sensitive = set(self.config.input_policy.sensitive_keys_require_confirmation)
        invalid = [key for key in keys if key not in allowed and key not in sensitive]
        if not keys or invalid:
            response = {"error": "KEY_NOT_ALLOWED", "session": session, "invalid_keys": invalid,
                        "allowed_keys": sorted(allowed | sensitive)}
            return self._audit_result(response, action=action, session=session, keys=keys)
        requested_sensitive = [key for key in keys if key in sensitive]
        if requested_sensitive and not confirm_sensitive:
            response = {"error": "CONFIRMATION_REQUIRED", "session": session,
                        "sensitive_keys": requested_sensitive}
            return self._audit_result(response, action=action, session=session, keys=keys)
        if len(keys) > 100:
            response = {"error": "TOO_MANY_KEYS", "session": session}
            return self._audit_result(response, action=action, session=session, keys=keys)
        response = self._send_keys_leased(session, keys)
        return self._audit_result(response, action=action, session=session, keys=keys)

    def _send_keys_leased(self, session: str, keys: list[str]) -> dict[str, Any]:
        """P0 Part B: raw key sends (terminal_send_keys) share the exact
        same durable cross-process pane lease as terminal_send_text -- "any
        text/key send" (see lease.py) means both, not just the verified
        text-composition path. The lease's own job for this caller is
        stopping two processes' raw key sequences from interleaving into
        the same pane -- unchanged from before.

        Real-Enter acceptance verification (P0 fix, 2026-09-07, task:
        "Do not report sent=true for send_keys Enter unless PTY write
        succeeded; add acceptance verification path where possible"):
        a single `["Enter"]` send -- overwhelmingly the common real use
        (submitting whatever text is already sitting in the composer,
        exactly the shape a real live report found `sent: true` gave no
        actual confirmation for) -- now gets the SAME adapter-based ack-
        evidence verification `terminal_send_text`'s own press_enter path
        already uses (`_poll_for_submission`/`_poll_for_ack_evidence`,
        reused as-is, not re-implemented), with an EMPTY sent_text (this
        call never typed anything itself, so there is no specific text to
        require an echo of -- `_sent_text_echoed` already treats an empty
        string as trivially satisfied, so this only ever requires genuine
        progress evidence, never a text match). Adds `delivery_state`/
        `submit_status`/`submit_reason` fields; `sent` keeps its EXACT
        prior meaning (the write itself succeeded) for backward
        compatibility -- a caller that only ever checked `sent` sees no
        behavior change. Every OTHER key combination (not exactly
        `["Enter"]`) keeps the EXACT prior unverified behavior --
        deliberately narrow, not a general raw-key verification system."""
        identity = self.resolve_identity(session)
        lock_key = identity.lease_key if identity is not None else f"name:{session}"
        correlation_id = uuid.uuid4().hex
        # P1 #6: same lease heartbeat as the text path -- a verified
        # Enter can poll for the full composer grace (up to 30s), past
        # the 20s lease TTL, and another process must not take the pane
        # mid-verification. No idempotency claim on this path.
        with self._send_heartbeat(lock_key, correlation_id) as heartbeat:
            if not self._acquire_pane_lease(lock_key, correlation_id):
                return {"session": session, "error": "PANE_BUSY", "correlation_id": correlation_id,
                        "reason": "another process is currently holding the send lease for this pane"}
            heartbeat["lease_held"] = True
            try:
                with self._pane_locks.get(lock_key):
                    if keys != ["Enter"]:
                        self.tmux.send_keys(session, keys)
                        return {"session": session, "sent": True, "keys": keys, "correlation_id": correlation_id}
                    return self._send_enter_key_verified_locked(session, keys, correlation_id=correlation_id)
            except TmuxError as exc:
                return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
            finally:
                heartbeat["lease_held"] = False
                self.leases.release(lock_key, correlation_id)

    def _send_enter_key_verified_locked(self, session: str, keys: list[str], *, correlation_id: str) -> dict[str, Any]:
        try:
            info_before = self.tmux.get_session(session)
        except TmuxError:
            info_before = None
        command_before = (info_before.pane_current_command if info_before is not None else "") or ""
        adapter = select_adapter(command_before)
        try:
            typed_snapshot = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
        except TmuxError:
            typed_snapshot = None

        composer_before = (self._read_composer(session) if adapter.submit_policy.uses_composer_evidence
                           else ComposerSnapshot(COMPOSER_UNKNOWN))
        empty_receipt = self._empty_composer_receipt(session, adapter, composer_before, typed_snapshot)
        if empty_receipt is not None:
            return {"session": session, "sent": False, "keys": keys, "correlation_id": correlation_id,
                    "agent_type": adapter.name, **empty_receipt}

        # P0 2026-09-14 (fix/submit-enter-deadlock): a bare Enter on an
        # ALREADY-VISIBLE Claude prompt reaches the pty and Claude Code does
        # nothing with it -- observed on wtest/win1 and local m1, while
        # terminal_send_text with fresh text + Enter confirmed every time. So
        # for an adapter that needs it, wake the composer with a CURSOR MOVE
        # (which cannot change what is about to be submitted, unlike retyping
        # the prompt) before the single Enter. Never a second Enter: two
        # Enters submit twice. Codex is deliberately untouched.
        submit_plan = None
        if typed_snapshot is not None:
            second = None
            try:
                second = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
            except TmuxError:
                second = None
            if second is not None:
                submit_plan = submit_flow.plan_submit(
                    snapshot_a=typed_snapshot, snapshot_b=second, adapter=adapter,
                    pane_identity=f"{session}")
                if submit_plan.is_terminal:
                    return {"session": session, "sent": False, "keys": keys,
                            "correlation_id": correlation_id, "agent_type": adapter.name,
                            "delivery_state": DELIVERY_BLOCKED,
                            "submit_status": to_legacy_submit_status(DELIVERY_BLOCKED),
                            "submit_outcome": submit_plan.outcome,
                            "submission_id": submit_plan.submission_id,
                            "submit_reason": submit_plan.reason}
                if submit_plan.send_activation:
                    try:
                        self.tmux.send_keys(session, [submit_flow.ACTIVATION_KEY])
                        # Re-baseline AFTER the nudge. The nudge itself redraws
                        # the pane, and _shows_genuine_progress cannot tell that
                        # redraw from the one a real submit causes -- verified:
                        # with the pre-nudge baseline, the `never_echoes`
                        # fixture (built to never acknowledge anything) came
                        # back SUBMIT_CONFIRMED. Only what changes AFTER the
                        # nudge may count as evidence that the Enter landed.
                        typed_snapshot = self.tmux.capture_lines(session, SEND_VERIFY_LINES)
                    except TmuxError:
                        pass    # the nudge is best-effort; the Enter still goes
        self.tmux.send_keys(session, keys)
        result: dict[str, Any] = {"session": session, "sent": True, "keys": keys,
                                  "correlation_id": correlation_id, "agent_type": adapter.name}
        result.update(enter_sent=True, enter_count=1, attempts=1)
        result.update(self._composer_fields(composer_before, composer_before))
        if submit_plan is not None:
            result["submission_id"] = submit_plan.submission_id
        if typed_snapshot is None:
            result["delivery_state"] = DELIVERY_UNKNOWN
            result["submit_status"] = to_legacy_submit_status(DELIVERY_UNKNOWN)
            result["submit_reason"] = "could not capture a pre-send baseline to verify against"
            return result

        # The expected echo text for the busy-window ack check (see
        # adapters.py's own submit_ack_evidence -- "if was_busy: return
        # _sent_text_echoed(after, sent_text)") is read straight from the
        # composer's OWN pre-Enter content, never blindly empty -- an
        # empty sent_text would make _sent_text_echoed trivially True
        # (by design, for a caller with genuinely nothing to attribute),
        # which would silently defeat the exact busy-window race guard
        # this whole mechanism exists for (found live, in this project's
        # own test suite, before this line existed: a busy-footer-before-
        # echo transitional frame was wrongly confirmed with no real
        # echo ever checked). This call never typed the text itself, so
        # there is no other source for it.
        expected_text = _extract_composer_text(typed_snapshot)

        verify_timeout = _verify_timeout_seconds(self.config, adapter.name)
        deadline = time.monotonic() + verify_timeout
        _, first_after, _reason = self._poll_for_submission(session, typed_snapshot, timeout=verify_timeout)
        confirmed, after = self._poll_for_ack_evidence(session, typed_snapshot, first_after, adapter, expected_text,
                                                       deadline=deadline)
        composer_after = (self._read_composer(session) if adapter.submit_policy.uses_composer_evidence
                          else ComposerSnapshot(COMPOSER_UNKNOWN))
        result.update(self._composer_fields(composer_before, composer_after))
        if confirmed:
            result["evidence"] = ["ADAPTER_ACK"]
            if composer_before.has_draft and composer_after.is_empty:
                result["evidence"].append("COMPOSER_RELEASED")
            result["delivery_state"] = DELIVERY_SUBMIT_CONFIRMED
            result["submit_status"] = to_legacy_submit_status(DELIVERY_SUBMIT_CONFIRMED)
            result["submit_reason"] = "confirmed via adapter ack evidence"
        else:
            # PROVE_ACCEPTED: require real evidence -- composer cleared, busy/
            # thinking, a permission dialog, or adapter ack. Absent all four,
            # answer SUBMIT_STALLED, which says the prompt is still there and
            # nothing started, rather than UNKNOWN, which does not.
            # Deliberately a NEGATIVE classifier only. The adapter's own
            # acceptance rule is unchanged and still the only thing that can
            # produce SUBMIT_CONFIRMED: Claude requires the echo whenever the
            # target is busy, established by live testing (see ClaudeAdapter's
            # docstring), and the `never_echoes` fixture proves why -- it DOES
            # clear its composer and DOES show a busy footer while never
            # echoing, so "cleared" and "busy" are both present on a send that
            # genuinely failed. Treating either as acceptance would have turned
            # that real failure into a false SUBMIT_CONFIRMED.
            #
            # What this adds is a better answer in the NEGATIVE case: when the
            # pane never moved and the prompt is still sitting in the composer,
            # say SUBMIT_STALLED -- a specific, retryable fact -- instead of
            # DELIVERY_UNKNOWN, which cannot be acted on.
            still_typed = (submit_flow.extract_composer_text(after) == expected_text
                           and bool(expected_text))
            stalled = after == typed_snapshot and still_typed
            state = DELIVERY_STALLED if stalled else DELIVERY_UNKNOWN
            result["delivery_state"] = state
            result["submit_status"] = to_legacy_submit_status(state)
            result["submit_outcome"] = submit_flow.STALLED if stalled else None
            result["submit_reason"] = (
                "the prompt is still in the composer and the pane never moved: "
                "nothing started, so this submission may be retried"
                if stalled else
                ("pane changed but no adapter ack evidence found in time"
                 if after != typed_snapshot else
                 "the pane looked identical to its pre-send state throughout the "
                 "verification window"))
        return result

    def terminal_exit_copy_mode(self, *, session: str | None = None,
                                binding: str | None = None) -> dict[str, Any]:
        """Explicitly cancel tmux copy-mode for one authorized target.

        This is intentionally separate from terminal_send_text/send_keys:
        input remains blocked while an operator is scrolling/searching, and
        a caller must explicitly request this state-changing tmux operation.
        No key is ever written to the underlying pane PTY.
        """
        action = "exit_copy_mode"
        if (session is None) == (binding is None):
            response = {"error": "EXACTLY_ONE_TARGET_REQUIRED"}
            return self._audit_result(response, action=action, session=session, binding=binding)

        stored = None
        if binding is not None:
            stored, error = self._resolve_binding(binding)
            if error:
                return self._audit_result(error, action=action, session=error.get("session"), binding=binding)
            session = stored.session
            if not stored.input_enabled:
                response = {"error": "BINDING_INPUT_DISABLED", "binding": binding, "session": session}
                return self._audit_result(response, action=action, session=session, binding=binding)

        if (permission_error := require_input(self.config)) is not None:
            response = {"error": permission_error, "session": session}
            if binding is not None:
                response["binding"] = binding
            return self._audit_result(response, action=action, session=session, binding=binding)
        authorized, specific_error = self._input_authorized(session)
        if not authorized:
            response = {"error": specific_error or "ACCESS_DENIED", "session": session}
            if binding is not None:
                response["binding"] = binding
            return self._audit_result(response, action=action, session=session, binding=binding)

        try:
            info = self.tmux.get_session(session)
        except TmuxError as exc:
            response = {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
            return self._audit_result(response, action=action, session=session, binding=binding)
        if info is None:
            response = {"error": "SESSION_NOT_FOUND", "session": session}
            return self._audit_result(response, action=action, session=session, binding=binding)
        identity = SessionIdentity.from_session_info(info)

        if stored is not None and (identity_error := self._check_binding_identity(binding, stored)) is not None:
            return self._audit_result(identity_error, action=action, session=session, binding=binding)
        command = info.pane_current_command.casefold()
        allowed_sensitive = {item.casefold() for item in self.config.input_policy.allowed_sensitive_commands}
        if command in SENSITIVE_COMMANDS and command not in allowed_sensitive:
            response = {"error": "SENSITIVE_TARGET", "session": session, "current_command": command}
            return self._audit_result(response, action=action, session=session, binding=binding)
        if not info.pane_in_mode:
            response = {"session": session, "copy_mode_exited": False, "status": "NOT_IN_COPY_MODE"}
            if binding is not None:
                response["binding"] = binding
            self.audit.record(action=action, binding=binding, session=session, result="NOOP",
                              reason="NOT_IN_COPY_MODE", source_transport="mcp")
            return response

        lock_key = identity.lease_key
        correlation_id = uuid.uuid4().hex
        if not self._acquire_pane_lease(lock_key, correlation_id):
            response = {"error": "PANE_BUSY", "session": session, "correlation_id": correlation_id,
                        "reason": "another process is currently holding the send lease for this pane"}
            return self._audit_result(response, action=action, session=session, binding=binding)
        try:
            with self._pane_locks.get(lock_key):
                current = self.tmux.get_session(session)
                current_identity = None if current is None else SessionIdentity.from_session_info(current)
                if current_identity is None or not identity.matches(current_identity):
                    response = {"error": "IDENTITY_MISMATCH", "session": session,
                                "reason": "the session/pane changed before copy-mode could be cancelled",
                                "correlation_id": correlation_id}
                    return self._audit_result(response, action=action, session=session, binding=binding)
                if not current.pane_in_mode:
                    response = {"session": session, "copy_mode_exited": False,
                                "status": "NOT_IN_COPY_MODE", "correlation_id": correlation_id}
                    if binding is not None:
                        response["binding"] = binding
                    self.audit.record(action=action, binding=binding, session=session, result="NOOP",
                                      reason="NOT_IN_COPY_MODE", source_transport="mcp",
                                      correlation_id=correlation_id)
                    return response

                self.tmux.exit_copy_mode(session)
                after = self.tmux.get_session(session)
                after_identity = None if after is None else SessionIdentity.from_session_info(after)
                if after_identity is None or not identity.matches(after_identity):
                    response = {"error": "IDENTITY_MISMATCH", "session": session,
                                "reason": "the session/pane changed while copy-mode was being cancelled",
                                "correlation_id": correlation_id}
                    return self._audit_result(response, action=action, session=session, binding=binding)
                if after.pane_in_mode:
                    response = {"error": "COPY_MODE_EXIT_FAILED", "session": session,
                                "reason": "tmux accepted cancel but the pane remains in copy-mode",
                                "correlation_id": correlation_id}
                    return self._audit_result(response, action=action, session=session, binding=binding)
                response = {"session": session, "copy_mode_exited": True,
                            "status": "COPY_MODE_EXITED", "correlation_id": correlation_id}
                if binding is not None:
                    response["binding"] = binding
                self.audit.record(action=action, binding=binding, session=session, result="SUCCEEDED",
                                  reason="COPY_MODE_EXITED", source_transport="mcp",
                                  correlation_id=correlation_id)
                return response
        except TmuxError as exc:
            response = {"error": "COPY_MODE_EXIT_FAILED", "session": session,
                        "reason": str(exc), "correlation_id": correlation_id}
            return self._audit_result(response, action=action, session=session, binding=binding)
        finally:
            self.leases.release(lock_key, correlation_id)

    def _binding_result(self, binding: Binding) -> dict[str, Any]:
        # P0 HOTFIX: `allowed` here is bind-target authorization (static
        # whitelist OR an active read grant, via _bind_authorized) -- kept
        # under its pre-existing name for compatibility, same "derived
        # metadata, not an independent gate" posture as terminal_list_
        # sessions' own `allowed` field.
        allowed = self._bind_authorized(binding.session)
        try:
            exists = self.tmux.get_session(binding.session) is not None
        except TmuxError:
            exists = False
        return {
            "binding": binding.name, "session": binding.session,
            "session_exists": exists, "allowed": allowed,
            "read_enabled": binding.read_enabled, "input_enabled": binding.input_enabled,
            "effective_input": (self.config.permissions.terminal_input and binding.input_enabled
                                and self._input_authorized(binding.session)[0]),
            "created_at": binding.created_at, "updated_at": binding.updated_at,
        }

    def terminal_bind(self, binding: str, session: str, replace: bool = False,
                      read_enabled: bool = True, input_enabled: bool = False) -> dict[str, Any]:
        if not valid_binding_name(binding):
            return {"error": "INVALID_BINDING", "binding": binding}
        if not self._bind_authorized(session):
            return {"error": "ACCESS_DENIED", "binding": binding, "session": session}
        try:
            info = self.tmux.get_session(session)
            if info is None:
                return {"error": "SESSION_NOT_FOUND", "binding": binding, "session": session}
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "binding": binding, "session": session, "reason": str(exc)}
        # P0-2: pin identity at bind (and rebind) time -- a bind/rebind is
        # the explicit "pin to whatever this session is right now" action.
        stored, changed = self.bindings.put(
            binding, session, read_enabled=read_enabled,
            input_enabled=input_enabled, replace=replace,
            pinned_session_id=info.session_id, pinned_pane_id=info.pane_id,
            pinned_created_epoch=info.created_epoch,
            pinned_pane_pid=info.pane_pid,
        )
        if not changed:
            return {"error": "BINDING_EXISTS", "binding": binding, "session": stored.session}
        result = self._binding_result(stored)
        result["replaced"] = replace
        return result

    def terminal_get_binding(self, binding: str) -> dict[str, Any]:
        if not valid_binding_name(binding):
            return {"error": "INVALID_BINDING", "binding": binding}
        stored = self.bindings.get(binding)
        if stored is None:
            return {"error": "BINDING_NOT_FOUND", "binding": binding}
        return self._binding_result(stored)

    def terminal_list_bindings(self) -> list[dict[str, Any]]:
        results = []
        for binding in self.bindings.list():
            row = self._binding_result(binding)
            row["state"] = "RUNNING" if row["session_exists"] else "MISSING"
            results.append(row)
        return results

    def terminal_unbind(self, binding: str) -> dict[str, Any]:
        if not valid_binding_name(binding):
            return {"error": "INVALID_BINDING", "binding": binding}
        if not self.bindings.delete(binding):
            return {"error": "BINDING_NOT_FOUND", "binding": binding}
        return {"binding": binding, "unbound": True}

    def _resolve_binding(self, binding: str) -> tuple[Binding | None, dict[str, Any] | None]:
        if not valid_binding_name(binding):
            return None, {"error": "INVALID_BINDING", "binding": binding}
        stored = self.bindings.get(binding)
        if stored is None:
            return None, {"error": "BINDING_NOT_FOUND", "binding": binding}
        if not self._bind_authorized(stored.session):
            return None, {"error": "ACCESS_DENIED", "binding": binding, "session": stored.session}
        return stored, None

    def terminal_tail_bound(self, binding: str, lines: int = 200) -> dict[str, Any]:
        stored, error = self._resolve_binding(binding)
        if error:
            return error
        if not stored.read_enabled:
            return {"error": "READ_DISABLED", "binding": binding, "session": stored.session}
        return {"binding": binding, **self.terminal_tail(stored.session, lines)}

    def terminal_status_bound(self, binding: str) -> dict[str, Any]:
        stored, error = self._resolve_binding(binding)
        if error:
            return error
        if not stored.read_enabled:
            return {"error": "READ_DISABLED", "binding": binding, "session": stored.session}
        if (permission_error := require_read(self.config)) is not None:
            return {"error": permission_error, "binding": binding, "session": stored.session}
        try:
            if self.tmux.get_session(stored.session) is None:
                return {"binding": binding, "session": stored.session, "exists": False,
                        "allowed": True, "state": "MISSING", "input_required": False,
                        "reason": "session does not exist", "last_output": ""}
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "binding": binding, "session": stored.session, "reason": str(exc)}
        return {"binding": binding, **self.terminal_status(stored.session)}

    def _check_binding_identity(self, binding: str, stored: Binding) -> dict[str, Any] | None:
        """P0-2/P0 Part B.3: refuse to send through a binding whose pinned
        identity no longer matches what currently answers to its session
        name -- the name may have been recycled onto an unrelated tmux
        session, or its pane replaced. Returns None if the send may
        proceed.

        A binding with no pin yet (created before P0-2 existed, or whose
        identity couldn't be resolved at bind time) now fails closed for
        INPUT instead of lazily adopting whatever identity happens to be
        live at first-send time: silently trusting "whatever answers to
        this name right now" is exactly the unpinned-identity risk P0
        Part B's revalidation work exists to close, and grandfathering it
        in for input specifically was a real gap, not a defensible
        default. Read (terminal_tail_bound/terminal_status_bound) is
        unaffected -- neither calls this method, so an old, never-rebound
        binding stays fully readable; only *sending* through it now
        requires an explicit rebind (terminal_bind with replace=True, which
        pins the session's current identity) to migrate off the unpinned
        state, once, per binding."""
        current = self.resolve_identity(stored.session)
        if stored.pinned_session_id is None:
            return {
                "error": "BINDING_NOT_PINNED", "binding": binding, "session": stored.session,
                "reason": "this binding predates identity pinning and has never been rebound -- "
                          "input is refused until it is explicitly rebound (terminal_bind with "
                          "replace=True) to pin its current tmux identity; read is unaffected",
            }
        pinned = SessionIdentity(name=stored.session, session_id=stored.pinned_session_id,
                                 pane_id=stored.pinned_pane_id or "",
                                 created_epoch=stored.pinned_created_epoch or 0,
                                 pane_pid=stored.pinned_pane_pid or 0)
        if current is None or not pinned.matches(current):
            return {
                "error": "IDENTITY_MISMATCH", "binding": binding, "session": stored.session,
                "reason": "the session/pane this binding was created for no longer matches "
                          "what currently answers to that session name -- rebind explicitly "
                          "to accept the new target",
            }
        return None

    def terminal_send_bound(self, binding: str, text: str, press_enter: bool = False,
                            dry_run: bool = False, idempotency_key: str | None = None, *,
                            require_idle: bool = False) -> dict[str, Any]:
        action = "send_bound"
        stored, error = self._resolve_binding(binding)
        if error:
            return self._audit_result(error, action=action, session=error.get("session"), binding=binding,
                                      text=text, press_enter=press_enter)
        if not self.config.permissions.terminal_input:
            response = {"error": "INPUT_DISABLED", "binding": binding, "session": stored.session}
            return self._audit_result(response, action=action, session=stored.session, binding=binding,
                                      text=text, press_enter=press_enter)
        if not stored.input_enabled:
            response = {"error": "BINDING_INPUT_DISABLED", "binding": binding, "session": stored.session}
            return self._audit_result(response, action=action, session=stored.session, binding=binding,
                                      text=text, press_enter=press_enter)
        # Apply action/session/target validation here while recording exactly one bound event.
        if error := self._input_guard(stored.session):
            response = {"binding": binding, **error}
        elif not self.config.input_policy.allow_send_text:
            response = {"error": "ACTION_NOT_ALLOWED", "binding": binding, "session": stored.session}
        elif "\x00" in text:
            response = {"error": "INVALID_TEXT", "binding": binding, "session": stored.session}
        elif len(text) > self.config.input_policy.max_text_length:
            response = {"error": "INPUT_TOO_LARGE", "binding": binding, "session": stored.session,
                        "max_text_length": self.config.input_policy.max_text_length}
        elif dry_run:
            response = {"binding": binding, "session": stored.session, "would_send": True,
                        "dry_run": True, "characters": len(text), "press_enter": press_enter}
        elif (identity_error := self._check_binding_identity(binding, stored)) is not None:
            response = identity_error
        else:
            try:
                response = {"binding": binding, "session": stored.session,
                            **self._send_text_and_verify(stored.session, text, press_enter,
                                                         idempotency_key=idempotency_key,
                                                         require_idle=require_idle)}
            except TmuxError as exc:
                response = {"error": "SESSION_NOT_FOUND", "binding": binding,
                            "session": stored.session, "reason": str(exc)}
        return self._audit_result(response, action=action, session=stored.session, binding=binding,
                                  text=text, press_enter=press_enter)

    def terminal_list_input_audit(self, limit: int = 50, binding: str | None = None,
                                  session: str | None = None, *,
                                  at_or_before: str | None = None) -> dict[str, Any]:
        """Unchanged for every existing caller. `at_or_before` is the
        paging filter fleet_audit.py needs (see AuditStore.list) and is
        passed straight through -- this method stays the ONE place limit
        validation happens, so the fleet read inherits it rather than
        re-implementing a second, drifting copy."""
        if not 1 <= limit <= 500:
            return {"error": "INVALID_LIMIT", "events": []}
        return {"events": self.audit.list(limit, binding, session, at_or_before=at_or_before)}

    def terminal_input_context(self, session: str | None = None,
                               binding: str | None = None) -> dict[str, Any]:
        if (session is None) == (binding is None):
            return {"error": "EXACTLY_ONE_TARGET_REQUIRED"}
        stored = None
        if binding is not None:
            stored, error = self._resolve_binding(binding)
            if error:
                return error
            session = stored.session
        if error := self._guard(session):
            return error
        try:
            info = self.tmux.get_session(session)
            if info is None:
                return {"error": "SESSION_NOT_FOUND", "session": session}
            lines = self.tmux.capture_lines(session, 20)
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
        input_ok, input_specific_reason = self._input_authorized(session)
        effective = (self.config.permissions.terminal_input and input_ok
                     and (stored is None or stored.input_enabled)
                     and info.pane_current_command.casefold() not in SENSITIVE_COMMANDS
                     and not info.pane_in_mode)
        return {"binding": binding, "session": session, "current_command": info.pane_current_command,
                "status": "RUNNING" if not info.pane_dead else "DEAD",
                "last_output": _redacted_capture(lines), "effective_input": effective,
                # See terminal_list_sessions's own "P0 HOTFIX" note --
                # same additive, only-when-relevant reason field.
                "input_denied_reason": (input_specific_reason if (self.config.permissions.terminal_input
                                                                   and not effective) else None),
                "pane_in_mode": info.pane_in_mode}

    # -- dashboard-only per-session grants -----------------------------
    # GRANTING/REVOKING (grant_session_read/grant_session_input below,
    # and everything that reads/writes an actual grant) is still
    # deliberately NEVER exposed as an MCP tool (see mcp_app.py -- there
    # is no supervisor_grant_*/terminal_grant_* tool wrapper). DISCOVERY
    # is shared: terminal_list_sessions (above, the MCP tool surface) and
    # dashboard_list_sessions (below) both show the full tmux inventory
    # plus each session's grant/capability state -- an MCP client (Claude
    # Code, ChatGPT via the tunnel) can see the exact same sessions and
    # authorization state an operator sees on the dashboard, including a
    # session it cannot yet read or control. That is discovery only:
    # every content/control method (terminal_tail/terminal_status/
    # terminal_send_text/terminal_bind and the *_granted methods below)
    # still enforces session_allowed/input_session_allowed/the per-
    # session grant exactly as before -- seeing a session listed never
    # grants anything, only supervisor_watch/grant_session_read/
    # grant_session_input do, and only the latter two are dashboard-only.

    def dashboard_list_sessions(self) -> dict[str, Any]:
        """Same full-inventory discovery as terminal_list_sessions (the
        MCP tool surface) above, in the shape the dashboard's own JS
        already expects -- session NAME/attached/windows/created/activity
        are tmux metadata, not pane CONTENT, so surfacing them for a non-
        whitelisted session leaks nothing a viewer couldn't already see by
        running `tmux ls` themselves on this host. `allowed` is the
        existing static-whitelist result (unchanged meaning); `grant` is
        this session's current dashboard grant, if any; `effective_read`/
        `effective_input` fold both together -- a whitelisted session is
        unaffected (already true via `allowed`), a granted-but-not-
        whitelisted one becomes readable/sendable through the *_granted
        methods below, nothing else changes for it."""
        if (error := require_read(self.config)) is not None:
            return {"error": error, "sessions": []}
        try:
            items = self.tmux.list_sessions()
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "reason": str(exc), "sessions": []}
        grants_by_session = {grant.session: grant for grant in self.grants.list()}
        sessions = []
        for item in items:
            grant = grants_by_session.get(item.name)
            grant_read = bool(grant and grant.read_enabled)
            grant_input = bool(grant and grant.input_enabled)
            # DEPRECATED -- alias of the real read authorization, never the
            # name whitelist. See terminal_list_sessions for the full note.
            allowed = self._read_authorized_with_grant(item.name, grant)
            input_ok, input_identity_reason = self._input_authorized_with_grant(
                item.name, grant, current_identity=SessionIdentity.from_session_info(item))
            effective_input = bool(self.config.permissions.terminal_input and input_ok)
            row = {
                "name": item.name, "allowed": allowed, "attached": item.attached,
                "windows": item.windows, "created": iso_timestamp(item.created_epoch),
                "activity": iso_timestamp(item.activity_epoch),
                "grant": {"read_enabled": grant_read, "input_enabled": grant_input},
                "effective_read": self._read_authorized_with_grant(item.name, grant),
                "effective_input": effective_input,
                # P0 CONTROL-PLANE HOTFIX: same passthrough/meaning as
                # terminal_list_sessions' own resume_conversation_id --
                # see models.py's SessionInfo.resume_conversation_id.
                "resume_conversation_id": item.resume_conversation_id,
            }
            row.update(self._desktop_metadata_for(item.name))
            # UX gap fix: an operator needs to know WHY the input-grant
            # control is (or would be) blocked, not just that it is --
            # only computed when it's actually relevant (statically input-
            # whitelisted sessions are never grant-blocked; a session
            # already effectively input-capable has nothing to explain).
            # Reuses item.pane_current_command already fetched by this
            # same list_sessions() call -- no extra per-session tmux
            # round-trip, same N+1 discipline as the rest of this route.
            if not allowed and not effective_input:
                # P0 HOTFIX: an identity-mismatch reason (an active grant
                # exists but no longer matches this session's real
                # identity -- see _input_authorized_with_grant's own
                # "REAL BUG FIXED HERE" note) takes priority over
                # _input_grant_block_reason's plain eligibility check --
                # that check only asks "could a NEW grant be issued right
                # now", which would wrongly answer "nothing blocking"
                # for a session that already HAS an active grant that
                # just needs re-granting (the operator needs to be told
                # to re-grant, not left thinking there's no problem at
                # all, which is what a bare `null` here used to imply).
                row["input_block_reason"] = (
                    input_identity_reason if (self.config.permissions.terminal_input and input_identity_reason)
                    else self._input_grant_block_reason(item.name, pane_current_command=item.pane_current_command)
                )
            # Kill/Reopen UX (item 11 of the design this backs): a real,
            # currently-observed preview of whether a Kill of THIS session
            # would capture complete-enough metadata for an automatic
            # Reopen -- reuses the exact same classification
            # terminal_kill_session itself applies at kill time, so the
            # dashboard can warn BEFORE the (irreversible) kill rather than
            # only after. Only computed while session_lifecycle is even
            # enabled -- the one thing that ever makes this relevant.
            if self.config.session_lifecycle.enabled:
                row["kill_reopen_ready"] = self._reopen_would_be_complete(item)
            sessions.append(row)
        # Read-only convenience for the "Xóa session" UI (never the actual
        # enforcement -- terminal_delete_session's own protected_sessions
        # check is what actually refuses a delete, regardless of what a
        # client does or doesn't disable in its own UI based on this list).
        self._reconcile_session_registry(items, grants_by_session)
        self._capture_session_knowledge(items)
        return {"sessions": sessions,
               "session_lifecycle_enabled": self.config.session_lifecycle.enabled,
               "protected_sessions": list(self.config.session_lifecycle.protected_sessions),
               "web_terminal_enabled": self.config.dashboard.web_terminal_enabled,
               # Raw key sends (arrows/Tab/Escape) are their own capability,
               # separately switchable from text submission. Reported so the
               # dashboard can DISABLE those controls with a reason instead of
               # offering a button that silently fails at the API -- a
               # deployment with allow_send_keys off, or an allow_keys list
               # missing the arrows, is a configuration decision the operator
               # should see, not a dead control.
               "send_keys_enabled": self.config.permissions.allow_send_keys,
               "allowed_keys": sorted(set(self.config.input_policy.allow_keys)),
               "sensitive_keys": sorted(set(self.config.input_policy.sensitive_keys_require_confirmation))}

    def _reopen_would_be_complete(self, info: Any) -> bool:
        """Preview-only version of _capture_reopen_metadata's own
        completeness decision -- never mutates anything, never persisted;
        purely for the dashboard's pre-Kill warning (item 11)."""
        agent_type = self._classify_agent_type(info.pane_current_command)
        if agent_type is None:
            return False
        if agent_type == "shell":
            return True
        if not info.pane_current_path:
            return False
        _resolved, error = resolve_cwd(info.pane_current_path, self.config)
        return error is None

    def terminal_web_terminal_access(self, session: str) -> dict[str, Any]:
        """Authorization + existence resolution for the web terminal
        (xterm.js over a WebSocket, attaching a browser directly to an
        existing tmux session's real pty -- webterm.py). This is the ONE
        place that decision is made; both dashboard.py's /dashboard/ws/
        terminal and webauth_dashboard.py's /app/ws/terminal call this
        and nothing else to decide whether to spawn a WebTerminalProcess
        at all, and whether it opens read-only or interactive -- reuses
        the exact same canonical _read_authorized_with_grant/
        _input_authorized_with_grant every other read/input surface in
        this file already goes through, so "can this viewer open a web
        terminal, and can they type into it" can never diverge from what
        terminal_tail/terminal_send_text would themselves decide for the
        same caller and session.

        Returns either {"error": ...} (refuse outright -- the caller must
        never construct a WebTerminalProcess) or {"exists": True,
        "input": bool, "attached": bool} (open -- `input` decides
        interactive vs. tmux `-r` read-only; there is no separate "read"
        key because reaching this point at all already proves read access:
        ACCESS_DENIED is returned before existence is even checked).

        Never creates, mutates, or attaches to anything itself -- purely a
        decision, exactly like _guard/_input_guard themselves; unlike
        those, it also confirms the session currently EXISTS (SESSION_
        NOT_FOUND), which the caller cannot skip: the web terminal must
        fail closed on a since-deleted/renamed session rather than let
        tmux's own attach-session error surface as some generic pty
        failure."""
        if not self.config.dashboard.web_terminal_enabled:
            return {"error": "WEB_TERMINAL_DISABLED"}
        if (error := require_read(self.config)) is not None:
            return {"error": error}
        if not valid_session_name(session):
            return {"error": "INVALID_SESSION_NAME"}
        grant = self.grants.get(session)
        if not self._read_authorized_with_grant(session, grant):
            return {"error": "ACCESS_DENIED"}
        try:
            info = self.tmux.get_session(session)
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "reason": str(exc)}
        if info is None:
            return {"error": "SESSION_NOT_FOUND"}
        input_enabled = bool(
            self.config.permissions.terminal_input
            and self._input_authorized_with_grant(session, grant)[0]
        )
        return {"exists": True, "input": input_enabled, "attached": info.attached}

    # Grant rows written by the system itself, as bookkeeping rather than as
    # anyone's security decision. `system:session_deleted` is the teardown
    # record left when a session is removed; under a closed default it also
    # read as "deny", which is not what it ever meant.
    SYSTEM_AUTHORED_GRANT_PREFIX = "system:"
    # The retired whitelist migration also wrote rows nobody chose: a session
    # that matched a READ-only pattern got read=1/input=0, which under the
    # default-open model actively BLOCKS input that would otherwise be
    # allowed. Measured on this fleet, two sessions were stuck exactly that
    # way. These rows are bookkeeping too, and are cleared the same way.
    SYSTEM_AUTHORED_GRANT_MARKERS = ("system:", "whitelist-migration", "migration")

    def migrate_deny_records_to_default_open(self) -> dict[str, Any]:
        """Clear deny rows that were never a user's decision.

        Absence of a record now means ALLOW, so a leftover row reading
        read_enabled=0 is the only thing that can still block a session -- and
        most of those were written by the system, not by a person. Those are
        removed; a deny an actual actor authored is LEFT ALONE, because that is
        someone deliberately locking a session and this migration has no
        business overruling it.

        The distinction is `granted_by`: rows the system wrote are prefixed
        `system:`. Measured on this fleet before the change, every single deny
        row was `system:session_deleted` and not one was user-authored.

        Idempotent, additive in effect (it only ever widens access to the new
        default), and never fatal.
        """
        summary: dict[str, Any] = {"cleared": [], "preserved_user_denies": [], "errors": []}
        try:
            rows = self.grants.list()
        except Exception as exc:  # noqa: BLE001 -- never block startup on a migration
            summary["errors"].append(str(exc))
            return summary
        for grant in rows:
            if grant.read_enabled and grant.input_enabled:
                continue
            author = (grant.granted_by or "")
            if any(author.startswith(marker) for marker in self.SYSTEM_AUTHORED_GRANT_MARKERS):
                try:
                    self.grants.delete(grant.session)
                    summary["cleared"].append(grant.session)
                except Exception as exc:  # noqa: BLE001
                    summary["errors"].append(f"{grant.session}: {exc}")
            elif not grant.read_enabled:
                # A real person turned this off. Leave it.
                summary["preserved_user_denies"].append(
                    {"session": grant.session, "granted_by": grant.granted_by})
        return summary

    def migrate_whitelist_to_grants(self) -> dict[str, Any]:
        """One-time conversion of the retired session-name whitelist into real
        grants, so upgrading does not silently revoke access.

        The whitelist used to authorize by itself. Now only grants and the
        session_access defaults do -- which means every session that was
        readable ONLY because its name matched a glob would go dark on the
        first restart after this change. That is the "không làm mất quyền
        user đã setup" requirement, and it is why this runs at startup on
        every node type (controller and node agent alike).

        Strictly additive and idempotent:

        * a session that already has a grant is left completely alone, in
          either direction -- a user who deliberately REVOKED read on a
          still-whitelisted session must not have it handed back;
        * only sessions that actually exist right now are converted, because
          an input grant pins the session's current identity and there is
          nothing to pin for a name that is not running;
        * nothing is ever revoked here.

        Returns a summary for the caller to log. Never raises: a migration
        failure must not stop the service from starting, it just leaves the
        grants as they were.
        """
        summary: dict[str, Any] = {"read_granted": [], "input_granted": [], "skipped_existing": [], "errors": []}
        access = self.config.session_access
        if access.default_read and access.default_input:
            # Nothing to migrate: absence of a record already means allow, and
            # writing rows here would only ever NARROW access -- a read-only
            # whitelist match becomes read=1/input=0, which blocks input the
            # default would have permitted. That is the exact failure this
            # model exists to remove.
            summary["skipped"] = "defaults are open; a whitelist grant could only narrow access"
            return summary
        if not access.migrate_whitelist_on_start:
            summary["skipped"] = "disabled by session_access.migrate_whitelist_on_start"
            return summary
        patterns = tuple(self.config.allowed_session_patterns)
        input_patterns = tuple(self.config.input_policy.allowed_session_patterns)
        if not patterns and not input_patterns:
            return summary
        try:
            items = self.tmux.list_sessions()
        except TmuxError as exc:
            summary["errors"].append(f"list_sessions failed: {exc}")
            return summary
        existing = {grant.session for grant in self.grants.list()}
        for item in items:
            name = item.name
            if name in existing:
                summary["skipped_existing"].append(name)
                continue
            wants_read = session_allowed(name, self.config)
            wants_input = input_session_allowed(name, self.config) and not session_input_denied_by_pattern(
                name, self.config)
            if not wants_read and not wants_input:
                continue
            # Input implies read: the grant store refuses input without it.
            result = self.grant_session_read(name, True, granted_by="whitelist-migration")
            if "error" in result:
                summary["errors"].append(f"{name}: read grant failed: {result['error']}")
                continue
            summary["read_granted"].append(name)
            if wants_input:
                result = self.grant_session_input(name, True, granted_by="whitelist-migration")
                if "error" in result:
                    summary["errors"].append(f"{name}: input grant failed: {result['error']}")
                else:
                    summary["input_granted"].append(name)
        return summary

    # -- session permission management (MCP/API surface) --------------------
    #
    # The session-name whitelist is gone from every decision here. A session's
    # permissions come from an explicit user grant, or -- when none exists --
    # from the deployment's session_access default policy. `allowed` is still
    # reported for old callers but is a DEPRECATED alias of the effective read
    # decision and never an input to one.

    def describe_session_permissions(self, session: str) -> dict[str, Any]:
        """Everything a caller needs to decide what to change, and to change
        it safely: what was REQUESTED (the stored grant), what is EFFECTIVE
        right now, where each answer came from, and the revision to pass back.

        Reporting source is the part that stops guesswork: "false" means
        something very different when it comes from an explicit revoke than
        when it comes from a default policy nobody has overridden.
        """
        if not valid_session_name(session):
            return {"error": "INVALID_SESSION", "session": session}
        grant = self.grants.get(session)
        read_effective = self._read_authorized_with_grant(session, grant)
        input_ok, input_reason = self._input_authorized_with_grant(session, grant)
        input_effective = bool(self.config.permissions.terminal_input and input_ok)

        sensitive = any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS)
        denied_by_pattern = session_input_denied_by_pattern(session, self.config)
        # A grant can outlive the exact session it was issued for (tmux
        # server restarted, or the session moved to another node). It then
        # decides nothing -- the default policy does -- so say so, rather
        # than leaving a row that looks authoritative but is inert.
        stale_pin = self._grant_pin_is_stale(session, grant)
        if sensitive:
            source = "sensitive_name_floor"
        elif grant is not None:
            source = "explicit_grant"
        else:
            source = "default_policy"

        return {
            "session": session,
            # This service does not know its own node id (the controller
            # owns that mapping); a caller that needs it qualifies the name.
            "node_id": None,
            "requested": {
                "read": bool(grant.read_enabled) if grant else None,
                "input": bool(grant.input_enabled) if grant else None,
            },
            "effective": {"read": read_effective, "input": input_effective},
            "source": source,
            "stale_identity_pin": stale_pin,
            "inherited_from_default_policy": grant is None or stale_pin,
            "default_policy": {"read": bool(self.config.session_access.default_read),
                               "input": bool(self.config.session_access.default_input)},
            "floors": {
                "sensitive_name": sensitive,
                "input_denied_by_pattern": denied_by_pattern,
                "global_input_enabled": bool(self.config.permissions.terminal_input),
                "global_read_enabled": bool(self.config.permissions.terminal_read),
            },
            "input_block_reason": input_reason,
            "revision": grant.revision if grant else 0,
            "granted_by": grant.granted_by if grant else None,
            "updated_at": grant.updated_at if grant else None,
            # DEPRECATED. Alias of effective read, kept only so older callers
            # keep working; never consulted when deciding anything.
            "allowed": read_effective,
        }

    def set_session_permissions(self, session: str, *, read: bool | None = None,
                                input: bool | None = None, expected_revision: int | None = None,
                                actor: str | None = None) -> dict[str, Any]:
        """Set read/input for one session. Returns the same shape as
        describe_session_permissions, so a caller always sees what actually
        took effect rather than assuming its request did.

        `expected_revision` is optimistic concurrency: pass the revision you
        read, and a concurrent change makes this fail with REVISION_CONFLICT
        (plus the current state) instead of silently erasing that change.
        Omit it for an unconditional write.

        Idempotent: setting what is already set is a no-op that still returns
        the current state, so a retried call cannot double-apply.
        """
        if not valid_session_name(session):
            return {"error": "INVALID_SESSION", "session": session}
        if read is None and input is None:
            return {"error": "NOTHING_TO_CHANGE", "session": session}
        if any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS):
            # The one name-based floor kept on purpose: no grant and no policy
            # may open a session called "prod-database".
            return {"error": "SENSITIVE_SESSION_NOT_GRANTABLE", "session": session}

        current = self.grants.get(session)
        current_revision = current.revision if current else 0
        if expected_revision is not None and expected_revision != current_revision:
            return {"error": "REVISION_CONFLICT", "session": session,
                    "expected_revision": expected_revision,
                    "current_revision": current_revision,
                    "current": self.describe_session_permissions(session)}

        # Input implies read: the store refuses input without it, so asking
        # for input alone on an ungranted session is a request to grant both.
        want_read = read if read is not None else (current.read_enabled if current else
                                                   bool(self.config.session_access.default_read))
        if input:
            want_read = True

        result = self.grant_session_read(session, bool(want_read), granted_by=actor)
        if "error" in result:
            return {**result, "session": session}
        input_not_applied = None
        if input is not None and want_read:
            input_result = self.grant_session_input(session, bool(input), granted_by=actor)
            if "error" in input_result:
                # A FLOOR refusing input is not a failure of the whole call:
                # the read change already applied, and returning a bare error
                # would hide that while telling the caller nothing about what
                # is now true. Report it alongside the real state instead.
                if input_result["error"] in ("INPUT_DISABLED", "ACTION_NOT_ALLOWED",
                                             "SENSITIVE_TARGET", "ACCESS_DENIED"):
                    input_not_applied = input_result["error"]
                else:
                    return {**input_result, "session": session}
        described = self.describe_session_permissions(session)
        if input_not_applied:
            described["input_not_applied"] = input_not_applied
        return described

    def grant_session_read(self, session: str, enabled: bool, *, granted_by: str | None = None) -> dict[str, Any]:
        if (error := require_read(self.config)) is not None:
            return {"error": error, "session": session}
        if not valid_session_name(session):
            return {"error": "INVALID_SESSION", "session": session}
        if enabled:
            if any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS):
                return {"error": "SENSITIVE_SESSION_NOT_GRANTABLE", "session": session}
            try:
                exists = self.tmux.get_session(session) is not None
            except TmuxError as exc:
                return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
            if not exists:
                return {"error": "SESSION_NOT_FOUND", "session": session}
        grant = self.grants.set_read(session, enabled, granted_by=granted_by)
        self.session_registry.touch_grant(self.REGISTRY_LOCAL_NODE_ID, session,
                                          read_granted=grant.read_enabled, input_granted=grant.input_enabled)
        return {"session": session, "read_enabled": grant.read_enabled, "input_enabled": grant.input_enabled}

    def _input_grant_block_reason(self, session: str, *, pane_current_command: str | None = None) -> str | None:
        """Read-only superset of the eligibility checks grant_session_
        input's enable=True branch enforces before actually mutating --
        factored out so the dashboard can tell an operator WHY input
        can't (yet) be granted for a session, using the exact same
        decision grant_session_input itself would make, never a second,
        possibly-divergent copy of this logic (the "keep dashboard
        permission calculations consistent" requirement this exists for).
        Returns None if input could be granted for this session right now
        (independent of whether read is already granted -- callers that
        care about that ordering check it separately, same as
        grant_session_input does).

        `pane_current_command`: pass this to skip this call's own tmux
        round-trip when the caller already has fresh SessionInfo for
        every session in one listing pass (dashboard_list_sessions) --
        omit it (the default) to have this look the session up itself,
        which then also doubles as the SESSION_NOT_FOUND check a single-
        session caller (grant_session_input) needs anyway."""
        if (error := require_input(self.config)) is not None:
            return error
        if not valid_session_name(session):
            return "INVALID_SESSION"
        if any(word in session.casefold() for word in SENSITIVE_SESSION_WORDS):
            return "SENSITIVE_SESSION_NOT_GRANTABLE"
        if session_input_denied_by_pattern(session, self.config):
            return "ACCESS_DENIED"
        if pane_current_command is None:
            try:
                info = self.tmux.get_session(session)
            except TmuxError:
                return "SESSION_NOT_FOUND"
            if info is None:
                return "SESSION_NOT_FOUND"
            pane_current_command = info.pane_current_command
        command = pane_current_command.casefold()
        allowed_sensitive = {item.casefold() for item in self.config.input_policy.allowed_sensitive_commands}
        if command in SENSITIVE_COMMANDS and command not in allowed_sensitive:
            return "SENSITIVE_TARGET"
        return None

    def grant_session_input(self, session: str, enabled: bool, *, granted_by: str | None = None) -> dict[str, Any]:
        """Read must already be granted -- enforced by SessionGrantStore.
        set_input itself (returns None if not), not just checked here, so
        this can never race a concurrent read-revoke into granting input
        without read. Pins the session's CURRENT identity (session_id/
        pane_id/created_epoch) at the moment input is granted, exactly
        like terminal_bind already does for bindings -- re-checked at
        every send in terminal_send_text_granted, never silently carried
        forward to a same-named session that gets recreated later."""
        if (error := require_input(self.config)) is not None:
            return {"error": error, "session": session}
        if not valid_session_name(session):
            return {"error": "INVALID_SESSION", "session": session}
        existing = self.grants.get(session)
        if existing is None or not existing.read_enabled:
            return {"error": "READ_GRANT_REQUIRED", "session": session}
        if not enabled:
            grant = self.grants.set_input(session, False, granted_by=granted_by)
            self.session_registry.touch_grant(self.REGISTRY_LOCAL_NODE_ID, session,
                                              read_granted=grant.read_enabled, input_granted=grant.input_enabled)
            return {"session": session, "read_enabled": grant.read_enabled, "input_enabled": grant.input_enabled}
        if (reason := self._input_grant_block_reason(session)) is not None:
            return {"error": reason, "session": session}
        try:
            info = self.tmux.get_session(session)
        except TmuxError as exc:
            return {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
        if info is None:  # vanished between the check above and here
            return {"error": "SESSION_NOT_FOUND", "session": session}
        grant = self.grants.set_input(session, True, granted_by=granted_by,
                                      pinned_session_id=info.session_id, pinned_pane_id=info.pane_id,
                                      pinned_created_epoch=info.created_epoch,
                                      pinned_pane_pid=info.pane_pid)
        # Pin the process incarnation as well: tmux server restart can
        # recycle $0/%0 and session_created within one second.
        if grant is None:  # read was revoked concurrently between the check above and here
            return {"error": "READ_GRANT_REQUIRED", "session": session}
        self.session_registry.touch_grant(self.REGISTRY_LOCAL_NODE_ID, session,
                                          read_granted=grant.read_enabled, input_granted=grant.input_enabled)
        return {"session": session, "read_enabled": grant.read_enabled, "input_enabled": grant.input_enabled}

    def _require_read_grant(self, session: str) -> dict[str, Any] | None:
        if (error := require_read(self.config)) is not None:
            return {"error": error, "session": session}
        grant = self.grants.get(session)
        if grant is None or not grant.read_enabled:
            return {"error": "READ_RESTRICTED", "session": session}
        return None

    def terminal_status_granted(self, session: str) -> dict[str, Any]:
        if error := self._require_read_grant(session):
            return error
        return self._status_payload(session)

    def terminal_tail_granted(self, session: str, lines: int | None = None, *, ansi: bool = False) -> dict[str, Any]:
        if error := self._require_read_grant(session):
            return error
        return self._tail_payload(session, lines, ansi=ansi)

    def terminal_send_text_granted(self, session: str, text: str, press_enter: bool = False,
                                   dry_run: bool = False, idempotency_key: str | None = None, *,
                                   origin: str | None = None, trace_id: str | None = None,
                                   parent_turn_id: str | None = None, depth: int = 0) -> dict[str, Any]:
        """Parallel to terminal_send_text, for a dashboard-granted (not
        statically-whitelisted) session -- reuses the exact same guarded
        low-level send primitive (_send_text_and_verify: pane lock,
        idempotency, submit verification), only the authorization check
        differs. Re-verifies the grant's pinned identity against the
        session's CURRENT tmux identity right now, at send time, not just
        at grant time -- a session destroyed and recreated under the same
        name since the grant was issued gets IDENTITY_MISMATCH, never a
        silent send to the new, unvetted pane. Unlike a binding, this does
        NOT lazily adopt an unpinned identity: input grants are always
        pinned at grant time (grant_session_input requires the session to
        exist then), so a missing pin here would only mean the grant row
        is stale/corrupt -- treated as a mismatch, never guessed past."""
        action = "send_text_granted"
        if depth > self.config.max_agent_bridge_depth:
            response = {"error": "AGENT_BRIDGE_DEPTH_EXCEEDED", "session": session, "depth": depth,
                        "max_agent_bridge_depth": self.config.max_agent_bridge_depth}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter,
                                      origin=origin, trace_id=trace_id, parent_turn_id=parent_turn_id, depth=depth)
        if (error := require_input(self.config)) is not None:
            return self._audit_result({**error, "session": session}, action=action, session=session,
                                      text=text, press_enter=press_enter)
        grant = self.grants.get(session)
        if grant is None or not grant.read_enabled or not grant.input_enabled:
            response = {"error": "GRANT_REQUIRED", "session": session}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if not self.config.input_policy.allow_send_text:
            response = {"error": "ACTION_NOT_ALLOWED", "session": session}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if "\x00" in text:
            response = {"error": "INVALID_TEXT", "session": session}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if len(text) > self.config.input_policy.max_text_length:
            response = {"error": "INPUT_TOO_LARGE", "session": session, "max_text_length": self.config.input_policy.max_text_length}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        # P0 HOTFIX: reuses the canonical _input_authorized_with_grant
        # (the same identity-revalidation this method always did inline)
        # instead of duplicating the pin-comparison here -- GRANT_REQUIRED
        # above already covers "no grant at all", so by this point the
        # only way this can fail is the identity mismatch case.
        authorized, specific_error = self._input_authorized_with_grant(session, grant)
        if not authorized:
            response = {
                "error": specific_error or "ACCESS_DENIED", "session": session,
                "reason": "the session this input grant was issued for no longer matches what "
                          "currently answers to that session name -- re-grant explicitly to accept "
                          "the new target",
            }
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        try:
            info = self.tmux.get_session(session)
        except TmuxError as exc:
            response = {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if info is None:
            response = {"error": "SESSION_NOT_FOUND", "session": session}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        # P0 audit finding #14: same copy-mode refusal as _input_guard --
        # this path (grant-based send) doesn't route through _input_guard
        # at all, so it needs its own check to get the same guarantee.
        if info.pane_in_mode:
            response = {"error": "PANE_IN_COPY_MODE", "session": session,
                       "reason": "the target pane is in tmux copy-mode (scrollback/search/selection) -- "
                                 "every keystroke would be intercepted by tmux itself and never reach the "
                                 "underlying program; an operator must exit copy-mode out of band (e.g. "
                                 "attach and press 'q', or run `tmux send-keys -t <session> -X cancel` "
                                 "directly) before input can proceed again"}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        command = info.pane_current_command.casefold()
        allowed_sensitive = {item.casefold() for item in self.config.input_policy.allowed_sensitive_commands}
        if command in SENSITIVE_COMMANDS and command not in allowed_sensitive:
            response = {"error": "SENSITIVE_TARGET", "session": session, "current_command": command}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        if dry_run:
            response = {"session": session, "would_send": True, "dry_run": True,
                        "characters": len(text), "press_enter": press_enter}
            return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter)
        try:
            response = {"session": session,
                        **self._send_text_and_verify(session, text, press_enter, idempotency_key=idempotency_key)}
        except TmuxError as exc:
            response = {"error": "SESSION_NOT_FOUND", "session": session, "reason": str(exc)}
        return self._audit_result(response, action=action, session=session, text=text, press_enter=press_enter,
                                  origin=origin, trace_id=trace_id, parent_turn_id=parent_turn_id, depth=depth)

    # -- Session lifecycle: create/detach/delete -------------------------
    # The ONE implementation shared by the dashboard's "Tạo session"/
    # "Tách"/"Xóa session" routes (dashboard.py, webauth_dashboard.py) and
    # the terminal_create_session/_detach_session/_delete_session MCP
    # tools (mcp_app.py) -- see lifecycle.py's module docstring. This
    # layer owns permission-gating (require_session_lifecycle), audit
    # logging, and the optional grant/binding/initial_prompt composition
    # a create call may ask for; SessionLifecycleService.create/detach/
    # delete own the actual tmux decisions and never audit or authorize
    # anything themselves.

    def _idle_reap_candidates(self, now_epoch: float | None = None) -> list[Any]:
        """Sessions safe to kill to make room, oldest-idle first.

        Deliberately narrow. A pane sitting at a bash prompt is the ONLY
        thing treated as idle here, because a pane running claude/codex
        can be quiet for a long time while the agent thinks -- reaping on
        "no output recently" alone would kill live work. Measured on
        dell-linux 2026-09-21: 99 of 110 sessions looked abandoned by
        activity timestamp while the registry called every one ACTIVE, so
        timestamps alone are not evidence.

        A dead pane is always a candidate regardless of age: nothing is
        running in it and nothing can.
        """
        import time as _time
        lifecycle = self.config.session_lifecycle
        now = _time.time() if now_epoch is None else now_epoch
        cutoff = now - lifecycle.reap_idle_hours * 3600
        idle_commands = {c.lower() for c in lifecycle.reap_idle_commands}
        protected = set(lifecycle.protected_sessions)
        try:
            sessions = self.tmux.list_sessions()
        except TmuxError:
            return []
        candidates = []
        for item in sessions:
            if item.name in protected or getattr(item, "attached", False):
                continue
            if getattr(item, "pane_dead", False):
                candidates.append(item)
                continue
            if (getattr(item, "pane_current_command", "") or "").lower() not in idle_commands:
                continue
            if getattr(item, "activity_epoch", 0) > cutoff:
                continue
            candidates.append(item)
        candidates.sort(key=lambda i: getattr(i, "activity_epoch", 0))
        return candidates

    def _reclaim_idle_sessions(self, needed: int) -> dict[str, Any]:
        """Kill at most `needed` idle sessions, through the same
        terminal_delete_session every manual delete uses -- so the
        protected set, binding/grant cleanup, registry bookkeeping and
        audit trail all behave identically to an operator pressing
        delete. Never kills more than the shortfall."""
        reclaimed: list[str] = []
        if needed <= 0 or not self.config.session_lifecycle.reap_idle_sessions:
            return {"reclaimed": reclaimed, "enabled": self.config.session_lifecycle.reap_idle_sessions}
        for item in self._idle_reap_candidates():
            if len(reclaimed) >= needed:
                break
            # An internal, policy-authorized delete: the confirmation is
            # supplied here, while every runtime blocker still applies.
            result = self.terminal_delete_session(item.name, confirm=True, requested_by="idle-reaper")
            if "error" not in result:
                reclaimed.append(item.name)
                self.audit.record(action="reap_idle_session", session=item.name,
                                  result="DELETED", reason="NODE_AT_SESSION_CAPACITY")
        return {"reclaimed": reclaimed, "enabled": True}

    def _is_maintenance_session(self, name: str) -> bool:
        lifecycle = self.config.session_lifecycle
        return lifecycle.maintenance_reserve_sessions > 0 and any(
            name.startswith(prefix) for prefix in lifecycle.maintenance_session_prefixes)

    def _maintenance_session_count(self) -> int:
        try:
            return sum(1 for item in self.tmux.list_sessions() if self._is_maintenance_session(item.name))
        except TmuxError:
            return 0

    def _session_capacity(self) -> tuple[int, int]:
        """(limit, current) session counts for admission control.

        A limit of 0 means "no ceiling" and is returned only when the
        machine's RAM cannot be read -- never as a silent default, because
        an unbounded node is exactly the failure this guard exists to
        prevent. config.session_lifecycle.max_sessions pins the number
        explicitly; left at 0 it is derived from this machine (total RAM /
        max_session_ram_mb), so a small node and a big node each get a
        limit that fits without per-host hand-tuning.

        Counting uses the raw tmux inventory rather than
        terminal_list_sessions: capacity is a property of the host, not of
        what the calling identity happens to be allowed to see, and this
        must not be skewed by read permissions or grant joins.
        """
        lifecycle = self.config.session_lifecycle
        try:
            current = len(self.tmux.list_sessions())
            headless = getattr(self, "headless_store", None)
            if headless is not None:
                current += sum(row["state"] != "RELEASED" for row in headless.rows())
        except TmuxError:
            # Cannot count -> cannot honestly enforce. Allow, rather than
            # refuse real work on a number we do not have.
            return (0, 0)
        if lifecycle.max_sessions > 0:
            return (lifecycle.max_sessions, current)
        try:
            with open("/proc/meminfo", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        total_mb = int(line.split()[1]) // 1024
                        break
                else:
                    return (0, current)
        except OSError:
            return (0, current)
        derived = total_mb // max(lifecycle.max_session_ram_mb, 1)
        return (max(derived, 1), current)

    def terminal_put_file(self, path: str, content_b64: str, *, overwrite: bool = False,
                          mode: str | None = None,
                          requested_by: str | None = None) -> dict[str, Any]:
        """Write ONE caller-supplied file onto this node, decoded from base64.

        Exists because the only payload carrier on the MCP surface is a text
        argument, so the alternative is pushing base64 through a tmux pane one
        chunk at a time. Measured 2026-09-21: that tops out around 43 KB/s and
        one "Called tool" row per 18 KB, and -- worse -- a chunk much over
        24,000 characters is TRUNCATED BY TMUX SILENTLY while `base64 -d` still
        exits 0, producing a valid file with the wrong contents. This path
        never touches a pane, so neither limit applies and the returned sha256
        lets the caller prove the bytes landed.

        Safety, in order:
        - OFF unless this host opts in: `session_lifecycle.allow_put_file`
          where that field exists, else TERMINAL_MCP_ALLOW_PUT_FILE=1.
        - The PARENT directory goes through lifecycle.resolve_cwd, the same
          allowed_cwd_roots gate (symlinks resolved BEFORE containment) that
          governs session creation. The final segment must be a plain file
          name, so `..` cannot walk out after the gate has run.
        - An existing symlink at the destination is refused outright rather
          than followed, or an attacker-planted link would redirect the write
          past a gate that has already passed.
        - base64 is decoded with validate=True: a payload containing anything
          outside the alphabet is an error, never silently skipped -- that is
          the exact shape of the tmux truncation bug above.
        - The write is atomic (temp file in the same directory + os.replace),
          so a reader never sees a half-written file and a failure cannot
          destroy an existing one.
        """
        action = "put_file"
        lifecycle = self.config.session_lifecycle
        # Read through getattr + environment rather than a hard config field.
        # The three deployments of this repo have DIVERGED (dell, hp and m910
        # each carry a different SessionLifecycleConfig), so a new dataclass
        # field cannot be patched in uniformly -- anchoring on neighbouring
        # lines applied on some hosts and not others, which is exactly how a
        # partial, inconsistent rollout happens. A host that HAS the field
        # wins; one that does not falls back to its own unit environment,
        # which is per-host and explicit either way.
        allow = getattr(lifecycle, "allow_put_file", None)
        if allow is None:
            allow = os.environ.get("TERMINAL_MCP_ALLOW_PUT_FILE", "") == "1"
        max_bytes = getattr(lifecycle, "max_put_file_bytes", None)
        if max_bytes is None:
            try:
                max_bytes = int(os.environ.get("TERMINAL_MCP_MAX_PUT_FILE_BYTES", "") or 8 * 1024 * 1024)
            except ValueError:
                max_bytes = 8 * 1024 * 1024
        max_bytes = max(1, min(int(max_bytes), 256 * 1024 * 1024))

        def blocked(error: str, **extra: Any) -> dict[str, Any]:
            self.audit.record(action=action, session=None, result="BLOCKED", reason=error,
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": error, **extra}

        if not allow:
            return blocked("PUT_FILE_DISABLED")
        if not isinstance(path, str) or not path.strip():
            return blocked("INVALID_PATH")
        if mode is not None and (not isinstance(mode, str) or not re.fullmatch(r"[0-7]{3,4}", mode)):
            return blocked("INVALID_MODE", detail="mode must be an octal string such as '644'")

        candidate = Path(path.strip()).expanduser()
        if not candidate.is_absolute():
            return blocked("INVALID_PATH", detail="path must be absolute")
        name = candidate.name
        if not name or name in (".", "..") or "\x00" in name:
            return blocked("INVALID_PATH", detail="the last path segment must be a plain file name")

        parent, error = resolve_cwd(str(candidate.parent), self.config)
        if error is not None:
            self.audit.record(action=action, session=None, result="BLOCKED",
                              reason=str(error.get("error")), actor=requested_by,
                              node_id=self.REGISTRY_LOCAL_NODE_ID)
            return error
        target = parent / name

        if not isinstance(content_b64, str) or not content_b64.strip():
            return blocked("INVALID_BASE64", detail="content_b64 must be a non-empty string")
        packed = "".join(content_b64.split())
        # Bound the ENCODED length first so an oversized payload is refused
        # without decoding it into memory. 4/3 is base64's inflation.
        if len(packed) > (max_bytes * 4 // 3) + 8:
            return blocked("FILE_TOO_LARGE", max_bytes=max_bytes)
        try:
            blob = base64.b64decode(packed, validate=True)
        except (binascii.Error, ValueError):
            return blocked("INVALID_BASE64")
        if len(blob) > max_bytes:
            return blocked("FILE_TOO_LARGE", bytes=len(blob),
                           max_bytes=max_bytes)

        if target.is_symlink():
            return blocked("PATH_IS_SYMLINK", path=str(target))
        if target.is_dir():
            return blocked("PATH_IS_DIRECTORY", path=str(target))
        existed = target.exists()
        if existed and not overwrite:
            return blocked("FILE_EXISTS", path=str(target))

        digest = hashlib.sha256(blob).hexdigest()
        temporary = target.with_name(f".{name}.tmcp-put-{uuid.uuid4().hex}")
        try:
            with open(temporary, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, int(mode, 8) if mode is not None else 0o644)
            os.replace(temporary, target)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return blocked("WRITE_FAILED", detail=type(exc).__name__)

        self.audit.record(action=action, session=None, result="OK", actor=requested_by,
                          node_id=self.REGISTRY_LOCAL_NODE_ID)
        return {"path": str(target), "bytes": len(blob), "sha256": digest,
                "overwritten": existed, "node_id": self.REGISTRY_LOCAL_NODE_ID}

    @serialized_admission
    def terminal_create_session(self, name: str, agent_type: str = "shell", cwd: str | None = None, *,
                                initial_prompt: str | None = None, grant_mode: str = "none",
                                binding: str | None = None, requested_by: str | None = None,
                                show_on_desktop: bool = False,
                                resume_session_id: str | None = None) -> dict[str, Any]:
        """Create a new detached tmux session running a plain shell, or
        Claude/Codex via a server-side-only launcher (config.session_
        lifecycle.launch_commands -- agent_type never becomes a command
        line, only a lookup key). Never auto-grants read/input just
        because creation succeeded: grant_mode is an explicit, separate
        opt-in ("none" the default -- caller gets a session, nothing more;
        "read"/"read_send" additionally call the exact same grant_session_
        read/grant_session_input this class always used, so a grant here
        is refused exactly when a manual dashboard grant would be, e.g. a
        sensitive-worded name or a denied input pattern). initial_prompt,
        when given, is sent ONLY after the agent composer passes preflight,
        through terminal_send_text -- the same pane-locked, idempotency-
        aware, adapter-verified submission path every other prompt in
        this project goes through, never a raw send-keys shortcut; if the
        caller's own effective permission doesn't yet cover this session
        (no static whitelist match and grant_mode left at "none"), that
        send comes back ACCESS_DENIED same as it would for any other
        ungranted session -- creating a session never silently bypasses
        that. binding, when given, calls terminal_bind (fails closed on a
        name collision exactly like terminal_bind always has, never
        remaps an existing binding out from under it).

        Conversation-continuity follow-up (2026-09-07): for an agent_type
        in config.session_lifecycle.resume_capable_agent_types (verified-
        only allowlist -- see its own docstring), this ALWAYS launches
        with an explicit, project-assigned conversation id --
        `--session-id <uuid>` for a genuinely new conversation (`uuid4()`,
        generated here, never left to the launcher's own default), or
        `--resume <resume_session_id>` when the caller (terminal_
        registry_reopen) is continuing a specific prior one. Either way
        the id is persisted into the Persistent Session Registry
        immediately (session_registry.py's own `conversation_id` column)
        so a LATER registry_reopen -- even after this process's own
        node-agent restarts -- can find it. A non-resume-capable
        agent_type (including "shell") is completely unaffected: no extra
        args, no conversation_id recorded, exactly today's behavior. Codex is
        an explicit exception when a caller supplies resume_session_id:
        Codex 0.153.4 requires `--ask-for-approval never --sandbox
        workspace-write resume <id>`, and recovery must not use the normal
        new-session YOLO flag."""
        action = "create_session"
        headless = getattr(self, "headless_store", None)
        if headless is not None and any(row["target"] == name and row["state"] != "RELEASED"
                                        for row in headless.rows()):
            return {"error": "SESSION_HAS_HEADLESS_WORK", "session": name}
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=error)
            return {"error": error, "session": name}
        if grant_mode not in ("none", "read", "read_send"):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_GRANT_MODE")
            return {"error": "INVALID_GRANT_MODE", "session": name}
        from .fleet_readiness import FleetReadinessError, prepare_launch, selected_entry, release_dispatch_gate
        fleet_config = self.config.session_lifecycle.fleet_readiness
        try:
            fleet_entry = selected_entry(fleet_config, cwd) if agent_type != 'shell' else None
        except (FleetReadinessError, OSError, KeyError, ValueError):
            return {'error': 'TRUST_REQUIRED', 'session': name, 'state': 'BLOCKED'}
        # Admission control, checked before anything is created. Without
        # it a node has no ceiling and does not fail loudly when it runs
        # out of room -- it degrades. On dell-linux (2026-09-21) the
        # session count grew unattended until the node agent's own cgroup
        # was exhausted and EVERY request, including reads of healthy
        # sessions, answered HTTP 500 `can't start new thread`; the
        # controller reported that as flaky connectivity and the real
        # cause stayed hidden for a long time. Refusing one create with a
        # named error is strictly better than breaking every session that
        # already works.
        limit, current = self._session_capacity()
        lifecycle_cfg = self.config.session_lifecycle
        maintenance = self._is_maintenance_session(name)
        if limit and maintenance:
            # Reserved maintenance capacity: never touches the user limit
            # and never reclaims anyone's session to make room.
            in_reserve = self._maintenance_session_count()
            reserve = lifecycle_cfg.maintenance_reserve_sessions
            if in_reserve >= reserve:
                self.audit.record(action=action, session=name, result="BLOCKED",
                                  reason="MAINTENANCE_RESERVE_FULL")
                return {"error": "MAINTENANCE_RESERVE_FULL", "session": name,
                        "maintenance_sessions": in_reserve, "reserve": reserve,
                        "detail": "every reserved maintenance slot is in use -- delete a finished "
                                  "maintenance session first"}
            limit = 0  # admitted from the reserve
        elif limit:
            current -= self._maintenance_session_count()  # the reserve is not user capacity
        reclaimed: list[str] = []
        if limit and current >= limit and fleet_entry is None:
            # Reclaim before refusing: an idle shell holding a slot should
            # lose it to real work, not block it. Only ever frees the
            # shortfall, never a blanket sweep.
            reclaimed = self._reclaim_idle_sessions(current - limit + 1)["reclaimed"]
            if reclaimed:
                limit, current = self._session_capacity()
                current -= self._maintenance_session_count()
        if limit and current >= limit:
            self.audit.record(action=action, session=name, result="BLOCKED",
                              reason="NODE_AT_SESSION_CAPACITY")
            return {"error": "NODE_AT_SESSION_CAPACITY", "session": name,
                    "sessions": current, "limit": limit, "reclaimed": reclaimed,
                    "detail": (f"node is holding {current} sessions (limit {limit}); "
                               f"{len(reclaimed)} idle session(s) reclaimed and it is "
                               "still full -- delete a session, or raise "
                               "session_lifecycle.max_sessions")}
        # Exact server-selected trusted tasks use the shared PF contract. Check
        # the existing grant/binding guards BEFORE any unattended prompt starts.
        fleet_launch = None
        try:
            if fleet_entry is not None:
                guard = (require_read(self.config) or
                         self._input_grant_block_reason(name, pane_current_command=agent_type))
                if not self.config.input_policy.allow_send_text:
                    guard = 'ACTION_NOT_ALLOWED'
                elif initial_prompt and ('\x00' in initial_prompt or len(initial_prompt) > self.config.input_policy.max_text_length):
                    guard = 'INVALID_TEXT' if '\x00' in initial_prompt else 'INPUT_TOO_LARGE'
                if guard or grant_mode != 'read_send':
                    return {'error': guard or 'READ_SEND_REQUIRED', 'session': name, 'state': 'BLOCKED'}
                if not binding or not valid_binding_name(binding):
                    return {'error': 'BINDING_REQUIRED', 'session': name, 'state': 'BLOCKED'}
                if self.bindings.get(binding) is not None:
                    return {'error': 'BINDING_EXISTS', 'session': name, 'state': 'BLOCKED'}
                if resume_session_id:
                    return {'error': 'TRUSTED_RESUME_CHECKPOINT_REQUIRED', 'session': name, 'state': 'BLOCKED'}
                fleet_launch = prepare_launch(fleet_config, cwd=cwd, agent=agent_type,
                    prompt=initial_prompt, session=name, binding=binding,
                    allowed_roots=lifecycle_cfg.allowed_cwd_roots)
                if fleet_launch is None:
                    # A selected trusted workspace must never fall through to
                    # the ordinary typed-prompt launch path.
                    return {'error': 'TRUST_REQUIRED', 'session': name, 'state': 'BLOCKED'}
                if not fleet_launch.argv:
                    return {**fleet_launch.receipt, 'session': name}
        except (FleetReadinessError, OSError, KeyError, ValueError) as exc:
            code = str(exc) if isinstance(exc, FleetReadinessError) else 'TRUST_REQUIRED'
            return {'error': code, 'session': name, 'state': 'BLOCKED'}
        conversation_id: str | None = None
        extra_args: tuple[str, ...] = ()
        if agent_type == "codex" and resume_session_id:
            # Keep every value as a separate argv token; no shell parsing or
            # interpolation is involved. Recovery is explicitly bounded to
            # the workspace and approval policy requested by the caller.
            conversation_id = resume_session_id
            extra_args = ("--ask-for-approval", "never", "--sandbox", "workspace-write",
                          "resume", resume_session_id)
        elif agent_type == "codex" and self.config.session_lifecycle.codex_yolo:
            # Audited against Codex CLI --help on local and Windows 0.153.4:
            # one argv token, never shell-concatenated or duplicated.
            extra_args += ("--dangerously-bypass-approvals-and-sandbox",)
        if agent_type in self.config.session_lifecycle.resume_capable_agent_types and not (
                agent_type == "codex" and resume_session_id):
            if resume_session_id:
                conversation_id = resume_session_id
                extra_args = ("--resume", resume_session_id)
            else:
                conversation_id = str(uuid.uuid4())
                extra_args = ("--session-id", conversation_id)
        if fleet_launch:
            result = self.lifecycle.create(name, agent_type, cwd, show_on_desktop=show_on_desktop,
                                           prepared_fleet=fleet_launch)
            conversation_id = None
        else:
            result = self.lifecycle.create(name, agent_type, cwd, show_on_desktop=show_on_desktop,
                                           extra_args=extra_args)
        ok = "error" not in result
        self.audit.record(action=action, session=name, result="CREATED" if ok else "BLOCKED",
                          reason=result.get("error") or f"agent_type={agent_type}")
        if not ok:
            return result
        if conversation_id:
            result["conversation_id"] = conversation_id
            result["resumed_from"] = resume_session_id
        # Registry row may not exist yet at all (this is often the very FIRST
        # time this session name is ever seen) -- upsert_seen is an INSERT-or-
        # update, same call shape terminal_registry_reopen already uses right
        # after its own create.
        #
        # Runs for EVERY successful create, not only a resume-capable one:
        # `created_by_controller` is the only record of who launched this
        # session, and auto-recovery may recreate nothing it cannot attribute.
        # `launch_command` cannot stand in for it -- the discovery pass infers
        # one from whatever the pane is running (see _sync_registry below).
        self.session_registry.upsert_seen(
            self.REGISTRY_LOCAL_NODE_ID, name, backend_type=self._registry_backend_type(),
            cwd=result.get("cwd"), agent_type=agent_type, conversation_id=conversation_id,
            # The launcher we ACTUALLY ran, from the same lookup that ran it --
            # now the only place a launch_command is ever written, which is
            # what its docstring always claimed.
            launch_command=(fleet_launch.argv[0] if fleet_launch else self.lifecycle.launch_command_for(agent_type)),
            launcher_type=agent_type,
            # A session started inside a linked worktree owns that worktree;
            # the lifecycle reconciler reads this instead of guessing from a
            # shared checkout's state.
            worktree_path=linked_worktree_root(result.get("cwd")),
            created_by_controller=True,
        )

        # Session Knowledge Store: start capture IMMEDIATELY, before
        # anything else below (in particular, before initial_prompt is
        # ever sent) -- real bug caught live: capture previously only
        # started lazily on the first terminal_list_sessions/dashboard_
        # list_sessions reconcile pass, so any output produced between
        # creation and that first poll (an initial_prompt's own echoed
        # command chief among them) was silently, permanently lost --
        # tmux's pipe-pane never captures retroactively, only from the
        # moment it's actually started. Never blocks/fails the create
        # itself if this has a problem.
        try:
            self._start_knowledge_capture_for_new_session(name)
        except Exception:  # noqa: BLE001
            pass

        grant_result: dict[str, Any] | None = None
        if grant_mode != "none":
            read_result = self.grant_session_read(name, True, granted_by=requested_by)
            if "error" not in read_result and grant_mode == "read_send":
                input_result = self.grant_session_input(name, True, granted_by=requested_by)
                grant_result = {"read": read_result, "input": input_result}
            else:
                grant_result = {"read": read_result}
        result["grant"] = grant_result

        binding_result: dict[str, Any] | None = None
        if binding:
            binding_result = self.terminal_bind(binding, name)
        result["binding"] = binding_result

        if fleet_launch:
            # Runner is waiting at its private bounded gate. A failed grant or
            # binding must never result in a prompt executing independently.
            granted = (grant_result and grant_result.get('read', {}).get('read_enabled') is True
                       and grant_result.get('input', {}).get('input_enabled') is True
                       and binding_result and not binding_result.get('error')
                       and binding_result.get('binding') == binding
                       and binding_result.get('session') == name
                       and self._input_authorized(name)[0])
            if not granted:
                result.update(error='GRANT_HANDOFF_DENIED', state='BLOCKED', execution_confirmed=False)
                result['initial_prompt_result'] = {'sent': False, 'execution_confirmed': False}
                return result
            try:
                release_dispatch_gate(fleet_launch, workspace=cwd, session=name, binding=binding)
            except (OSError, FleetReadinessError):
                result.update(error='GRANT_HANDOFF_DENIED', state='BLOCKED', execution_confirmed=False)
                return result
            result['fleet_readiness'] = fleet_launch.receipt
            result['initial_prompt_result'] = {'status': 'SUBMITTED', 'execution_confirmed': False,
                'request_key': fleet_launch.request_key, 'transport': 'shared_fleet_runner'}
        elif initial_prompt:
            may_preflight = (result.get("state") == "READY" or
                             (agent_type in {"codex", "claude"} and result.get("state") == "CREATED"
                              and (result.get("agent_process_ready") is True or
                                   result.get("composer_ready") is True)))
            boot = self._await_agent_composer_ready(name) if may_preflight else None
            if boot is not None and boot.get("error"):
                # Issue #52: never type into a booting TUI or a boot dialog
                # (Codex startup/trust prompts, Claude folder trust). The hooks
                # menu is a security prompt for a human; answering it with the
                # prompt's Enter would bypass it. Nothing was typed.
                result.update(state=boot.get("state", "UNKNOWN"),
                              input_required=boot.get("state") == "WAITING_INPUT",
                              composer_ready=False, tool_ready=False)
                result["initial_prompt_result"] = {**boot, "session": name, "sent": False}
            elif may_preflight:
                sent = self.terminal_send_text(name, initial_prompt, press_enter=True)
                if isinstance(sent, dict):
                    # A submit receipt is not proof the agent started work.
                    sent.setdefault("execution_confirmed", False)
                result["initial_prompt_result"] = sent
            else:
                result["initial_prompt_result"] = {
                    "error": "SESSION_NOT_READY", "session": name, "state": result.get("state"),
                }
        return result

    def _await_agent_composer_ready(self, name: str) -> dict[str, Any] | None:
        """Bounded wait until a freshly created AGENT pane shows a settled,
        idle composer, before an initial prompt is typed into it.

        This second check protects the first prompt against a startup race
        after lifecycle's settled-composer receipt. Codex/Claude can still
        draw a boot dialog between the two observations. Typing earlier is
        how a create_session receipt said ADAPTER_ACK while
        the prompt sat unsent with context 0% (issue #52). Returns None for
        non-agent panes or once ready, else an error dict -- nothing typed.
        """
        try:
            info = self.tmux.get_session(name)
        except TmuxError:
            return None
        command = normalize_command((info.pane_current_command or "") if info else "")
        if command not in {"claude", "codex"}:
            return None
        adapter = select_adapter(command)
        deadline = time.monotonic() + AGENT_BOOT_READY_TIMEOUT_SECONDS
        streak = 0
        last_state = "unknown"
        previous: str | None = None
        while True:
            try:
                lines = self.tmux.capture_lines(name, SEND_VERIFY_LINES)
            except TmuxError:
                lines = []
            text = "\n".join(lines)
            bottom = "\n".join([line for line in lines if line.strip()][-15:])
            last_state = adapter.identify_target_state(lines)
            waiting, waiting_reason = detect_waiting_input(text)
            if BOOT_DIALOG_PATTERN.search(bottom) or waiting or last_state == TARGET_WAITING:
                return {"status": "NOT_SENT", "error": "BOOT_DIALOG_WAITING_INPUT",
                        "state": "WAITING_INPUT", "agent": command,
                        "reason": (f"{command} is showing a boot dialog that needs a human "
                                   f"({waiting_reason}); the initial prompt was not typed"),
                        "next_action": ("answer the dialog in the session (hooks review is a "
                                        "security prompt -- never auto-trust), then use "
                                        "terminal_turn action=supervise to dispatch the task")}
            # Codex may leave an early "model: loading" header in scrollback
            # and draw a fresh one; only the LAST header line decides.
            headers = BOOT_HEADER_PATTERN.findall(text)
            booting = bool(headers) and headers[-1].lower() == "loading"
            # Ready = an idle composer on a pane that has stopped redrawing
            # (identical consecutive captures), seen on 3 polls in a row.
            settled = last_state == TARGET_COMPOSER and not booting and text == previous
            streak = streak + 1 if settled else 0
            previous = text
            if streak >= 2:
                return None
            if time.monotonic() >= deadline:
                return {"status": "NOT_SENT", "error": "AGENT_NOT_READY", "state": "UNKNOWN",
                        "agent": command,
                        "reason": (f"{command} did not show a settled idle composer within "
                                   f"{AGENT_BOOT_READY_TIMEOUT_SECONDS:.0f}s (last adapter state "
                                   f"{last_state!r}); the initial prompt was not typed"),
                        "next_action": "inspect the session, then terminal_turn action=supervise"}
            time.sleep(AGENT_BOOT_READY_POLL_SECONDS)

    def terminal_detach_session(self, name: str) -> dict[str, Any]:
        """Detach any attached tmux client from `name` -- never kills the
        session/process, never loses output/state. Idempotent: a session
        that isn't currently attached returns its current state, not an
        error."""
        action = "detach_session"
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=error)
            return {"error": error, "session": name}
        if not valid_session_name(name):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_SESSION_NAME")
            return {"error": "INVALID_SESSION_NAME", "session": name}
        result = self.lifecycle.detach(name)
        ok = "error" not in result
        self.audit.record(action=action, session=name, result="DETACHED" if ok else "BLOCKED",
                          reason=result.get("error") or result.get("action"))
        return result

    def _session_delete_runtime_blocker(self, name: str, info: Any) -> str | None:
        """Fail closed while a session is observably in use.

        Queue/journal ownership is checked at the controller wiring layer,
        where those fleet-wide stores live.  These checks deliberately live
        beside the actual backend kill so direct node-agent callers cannot
        bypass attachment, pane-lease, or recovery protection.
        """
        guard = getattr(self, "durable_deletion_guard", None)
        if guard is not None:
            try:
                result = guard(name)
            except Exception:
                return "TASK_OWNERSHIP_UNAVAILABLE"
            if result.get("error"):
                return result["error"]
        if info.attached:
            return "SESSION_ATTACHED"
        record = self.session_registry.get(self.REGISTRY_LOCAL_NODE_ID, name)
        if record is not None and record.recovery_state == "RESTORING":
            return "SESSION_RECOVERING"
        identity = SessionIdentity.from_session_info(info)
        lease_keys = (identity.lease_key, f"{identity.session_id}:{identity.pane_id}",
                      f"recovery:{self.REGISTRY_LOCAL_NODE_ID}/{name}")
        now = datetime.now(timezone.utc)
        for lease_key in lease_keys:
            holder = self.leases.holder(lease_key)
            if holder is None:
                continue
            try:
                expires_at = datetime.fromisoformat(holder["expires_at"])
            except (KeyError, TypeError, ValueError):
                return "SESSION_LEASED"
            if expires_at > now:
                return "SESSION_LEASED"
        return None

    def _session_delete_local_references(self, name: str) -> dict[str, Any]:
        grant = self.grants.get(name)
        return {
            "bindings": [binding.name for binding in self.bindings.list() if binding.session == name],
            "active_grant": bool(grant and (grant.read_enabled or grant.input_enabled)),
            "attached": False,
            "active_lease": False,
            "recovery_state": None,
        }

    def _delete_confirmations(self):
        store = getattr(self, "_delete_confirmation_store", None)
        if store is None:
            from .delete_confirmation import DeleteConfirmationStore
            store = self._delete_confirmation_store = DeleteConfirmationStore()
        return store

    def _session_delete_lifecycle_check(self, name: str, *,
                                        expected_identity: Any = ...) -> dict[str, Any]:
        """Everything that must be true of the LIVE instance right before a
        kill. Shared by the request step (a token is issued only for a
        deletable instance) and the confirm step (re-checked beside the
        kill). Returns {"info", "identity", "checks"} or {"error", ...}."""
        from .delete_confirmation import active_child_processes
        try:
            info = self.tmux.get_session(name)
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "reason": str(exc)}
        if info is None:
            if expected_identity is not ... and expected_identity is not None:
                return {"error": "SESSION_GENERATION_CHANGED", "identity": None}
            return {"info": None, "identity": None, "checks": {"present": False}}
        identity = instance_identity(getattr(info, "session_id", None), getattr(info, "created_epoch", None))
        if identity is not None and getattr(info, "pane_pid", 0):
            # session_id@created_epoch alone collides when the tmux server
            # restarts within one second ($0 again, same epoch); the pane's
            # live pid cannot be shared by the old and the new instance.
            identity = f"{identity}#pid{info.pane_pid}"
        if expected_identity is not ... and identity != expected_identity:
            # Checked first: a recreated instance is refused as such, before
            # any of its own state is looked at.
            return {"error": "SESSION_GENERATION_CHANGED", "identity": identity}
        if (blocker := self._session_delete_runtime_blocker(name, info)) is not None:
            return {"error": blocker, "identity": identity}
        checks: dict[str, Any] = {"present": True, "attached": False, "lease": None,
                                  "durable_tasks": "none" if getattr(self, "durable_deletion_guard", None)
                                  else "not_on_this_node"}
        try:
            output = "\n".join(self.tmux.capture_lines(name, 80))
            state, _, _ = classify_status(info, output)
        except TmuxError as exc:
            return {"error": "TMUX_ERROR", "reason": str(exc), "identity": identity}
        checks["state"] = state
        from .delete_confirmation import SHELL_NAMES
        pane_command = os.path.basename(getattr(info, "pane_current_command", "") or "").lstrip("-").lower()
        # Agent in the foreground (codex, claude, ...): RUNNING is read from
        # its own working indicator. With a shell in the foreground RUNNING
        # is only a quiet-time timer; the process tree below is the evidence
        # (and catches a shell's foreground job, whatever its name).
        if state == "RUNNING" and pane_command not in SHELL_NAMES:
            return {"error": "SESSION_RUNNING", "identity": identity, "checks": checks}
        if os.name == "nt":
            checks["active_children"] = "unsupported_platform"
        else:
            lister = getattr(self.tmux, "list_pane_processes", None)
            try:
                panes = lister(name) if lister is not None else []
            except TmuxError as exc:
                return {"error": "TMUX_ERROR", "reason": str(exc), "identity": identity}
            if not panes:
                if getattr(info, "windows", 1) != 1 or not getattr(info, "pane_pid", 0):
                    return {"error": "SESSION_PANES_UNVERIFIED", "identity": identity, "checks": checks}
                panes = [(info.pane_pid, info.pane_current_command)]
            children: list[dict[str, Any]] = []
            for pane_pid, command in panes:
                found = active_child_processes(pane_pid, command)
                if found is None:
                    return {"error": "PROCESS_TABLE_UNAVAILABLE", "identity": identity, "checks": checks}
                children.extend(found)
            checks["panes"] = len(panes)
            if children:
                checks["active_children"] = children[:10]
                return {"error": "SESSION_HAS_ACTIVE_CHILD", "identity": identity, "checks": checks}
            checks["active_children"] = []
        return {"info": info, "identity": identity, "checks": checks}

    def terminal_delete_session(self, name: str, *, confirm: bool = False,
                                requested_by: str | None = None,
                                confirm_token: str | None = None) -> dict[str, Any]:
        """Terminate and remove exactly one tmux session (`kill-session`,
        never `kill-server`) -- the protected set (config.session_
        lifecycle.protected_sessions, always including "terminal-mcp")
        can never be deleted through this path. Idempotent: a session
        already gone returns a success-shaped result, not an error. On an
        actual (or already-confirmed) deletion, cleans up any binding
        pointing at this session (deleted -- a binding to a session that
        no longer exists is never left dangling) and any active grant
        (revoked via the same grant_session_read(False) path a manual
        dashboard revoke uses, which keeps the grant ROW as history but
        marks it disabled, rather than deleting it outright)."""
        action = "delete_session"
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=error,
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": error, "session": name}
        if not valid_session_name(name):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_SESSION_NAME",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "INVALID_SESSION_NAME", "session": name}
        if session_input_denied_by_pattern(name, self.config):
            self.audit.record(action=action, session=None, result="BLOCKED", reason="ACCESS_DENIED",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "ACCESS_DENIED"}
        node_id = self.REGISTRY_LOCAL_NODE_ID
        not_attempted = {"node_id": node_id, "tmux_kill": "not_attempted", "registry_tombstone": None}
        if name in self.config.session_lifecycle.protected_sessions:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="SESSION_PROTECTED",
                              actor=requested_by, node_id=node_id)
            return {"error": "SESSION_PROTECTED", "session": name, "deleted": False, "receipt": not_attempted}

        def refuse(code: str, fingerprint: str | None = None, **extra: Any) -> dict[str, Any]:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=code,
                              actor=requested_by, node_id=node_id, correlation_id=fingerprint)
            return {"error": code, "session": name, "deleted": False, "receipt": not_attempted, **extra}

        scope: dict[str, Any] | None = None
        if confirm_token is not None:
            error, scope = self._delete_confirmations().redeem(
                confirm_token, node_id=node_id, session=name, actor=requested_by)
            if error is not None:
                return refuse(error, scope.get("fingerprint"), confirmation=scope,
                              next_action="request a new confirmation: delete_session without confirm")
        if confirm is not True and scope is None:
            # Request step. Run every check first so a token is only ever
            # issued for an instance that is deletable right now.
            checked = self._session_delete_lifecycle_check(name)
            if "error" in checked:
                return refuse(checked["error"], **{k: v for k, v in checked.items()
                                                   if k in ("reason", "checks", "identity")})
            challenge = self._delete_confirmations().issue(
                node_id=node_id, session=name, identity=checked["identity"], actor=requested_by)
            # `deleted: false` + receipt: nothing was killed and nothing was
            # tombstoned. Callers that skimmed past `error` used to report
            # these refusals as successful deletes.
            result = refuse("CONFIRMATION_REQUIRED", challenge["fingerprint"],
                            confirmation=challenge, checks=checked["checks"])
            result["next_action"] = (
                "the owner confirms THIS instance within %ds: terminal_turn(action='delete_session', "
                "target='%s', confirm=true, confirm_token='%s')" % (
                    challenge["ttl_seconds"], name, challenge["confirm_token"]))
            return result
        checked = self._session_delete_lifecycle_check(
            name, **({"expected_identity": scope.get("identity")} if scope is not None else {}))
        fingerprint = scope.get("fingerprint") if scope else None
        if checked.get("error") == "SESSION_GENERATION_CHANGED":
            return refuse("SESSION_GENERATION_CHANGED", fingerprint, confirmation=scope,
                          identity=checked["identity"],
                          next_action="the session was recreated or replaced; request a new confirmation")
        if "error" in checked:
            return refuse(checked["error"], fingerprint, **{k: v for k, v in checked.items()
                                                            if k in ("reason", "checks", "identity")})
        info = checked["info"]
        references = self._session_delete_local_references(name)
        result = self.lifecycle.delete(
            name, protected_sessions=self.config.session_lifecycle.protected_sessions,
            expected_instance={key: getattr(info, key, None) or None
                               for key in ("session_id", "created_epoch", "pane_pid")}
            if scope is not None and info is not None else None)
        ok = "error" not in result
        if ok:
            self._cleanup_after_session_gone(name)
            identity = instance_identity(getattr(info, "session_id", None),
                                         getattr(info, "created_epoch", None)) if info is not None else None
            result["receipt"] = self._delete_tombstone(name, identity, result,
                                                       actor=requested_by or "dashboard:delete")
            result["receipt"]["confirmation"] = ({"scoped": True, **scope} if scope is not None
                                                 else {"scoped": False})
            result["receipt"]["checks"] = checked["checks"]
            result["references"] = references
        self.audit.record(action=action, session=name, result="DELETED" if ok else "BLOCKED",
                          reason=result.get("error") or result.get("action"), actor=requested_by,
                          node_id=self.REGISTRY_LOCAL_NODE_ID, correlation_id=fingerprint)
        return result

    def _delete_tombstone(self, name: str, identity: str | None, result: dict[str, Any], *,
                          actor: str) -> dict[str, Any]:
        """Make an explicit delete durable, and say exactly what happened.

        The tmux kill alone is not enough: the registry row must become a
        KILLED tombstone naming the removed instance (so a stale inventory
        cannot revive it), and the lifecycle row must stop advertising a
        RECOVERY_REQUIRED state for a session the operator ended. Checkpoint
        refs and patch files are archival and deliberately left alone.
        """
        receipt: dict[str, Any] = {
            "node_id": self.REGISTRY_LOCAL_NODE_ID,
            "tmux_kill": "killed" if result.get("deleted") else "already_gone",
            "instance": identity,
        }
        try:
            still_there = self.tmux.get_session(name)
        except TmuxError:
            still_there = None
        # A same-named session that exists now is a different instance only
        # if its identity differs; the deleted one must be gone.
        receipt["tmux_absent_verified"] = still_there is None or (
            identity is not None and instance_identity(getattr(still_there, "session_id", None),
                                                       getattr(still_there, "created_epoch", None)) != identity)
        try:
            record = self.session_registry.mark_killed(self.REGISTRY_LOCAL_NODE_ID, name,
                                                       killed_by=actor, identity=identity)
            receipt["registry_tombstone"] = {
                "status": record.status if record else None,
                "generation": record.generation if record else None,
                "tombstone_identity": record.tombstone_identity if record else None,
            }
        except Exception as exc:  # noqa: BLE001 -- the kill already happened; report, never raise
            receipt["registry_tombstone"] = {"error": f"{type(exc).__name__}: {exc}"}
        receipt["lifecycle"] = self._mark_lifecycle_deleted(name, actor=actor)
        return receipt

    def _mark_lifecycle_deleted(self, name: str, *, actor: str) -> str | None:
        """Close this host's session_lifecycle row for an operator-ended
        session. Only an existing row is touched (the reconciler owns
        creating them). Returns the stored state, or None if there was no row
        or the store is unavailable. Never raises."""
        try:
            from .session_reconciler import CLOSED, LifecycleStore
            store = self.lifecycle_store or LifecycleStore()
            self.lifecycle_store = store
            record = store.get(name)
            if record is None:
                return None
            if record.get("state") != CLOSED:
                now = time.time()
                record.update(state=CLOSED, closed_at=now, updated_at=now,
                              first_uncontrolled_at=None, grace_expires_at=None,
                              reason=f"deleted explicitly by {actor}")
                store.put(record)
            return CLOSED
        except Exception:  # noqa: BLE001 -- lifecycle bookkeeping must never fail a delete
            _log.warning("lifecycle tombstone failed for %s", name, exc_info=True)
            return None

    def _cleanup_after_session_gone(self, session: str) -> None:
        """Called once terminal_delete_session has confirmed `session` no
        longer exists (whether this call killed it or it was already
        gone) -- never leaves a binding pointing at a vanished session,
        and never leaves an active grant for one either. Supervisor watch
        cleanup lives one layer up (mcp_app.py/dashboard.py, which are the
        callers that actually have a SupervisorService reference -- the
        same "coordinate across two composed services at the wiring
        layer" pattern supervisor_watch/supervisor_unwatch already use in
        mcp_app.py for v1/v2 policy purge, not a new precedent)."""
        for binding in self.bindings.list():
            if binding.session == session:
                self.bindings.delete(binding.name)
        grant = self.grants.get(session)
        if grant is not None and (grant.read_enabled or grant.input_enabled):
            self.grants.set_read(session, False, granted_by="system:session_deleted")

    # -- Kill (destructive, with reopen metadata) / Reopen ---------------

    def _classify_agent_type(self, pane_current_command: str) -> str | None:
        command = (pane_current_command or "").casefold()
        for agent_type, launcher in self.config.session_lifecycle.launch_commands:
            if command == Path(launcher).name.casefold():
                return agent_type
        if command in SHELL_COMMAND_NAMES:
            return "shell"
        return None

    def _capture_reopen_metadata(self, info: Any) -> dict[str, Any]:
        """Real, observed pane state at the moment BEFORE a kill -- never
        a guess. `working_directory` is only kept if it re-validates
        against config.session_lifecycle.allowed_cwd_roots (the exact
        same resolve_cwd lifecycle.create() itself uses for a caller-
        supplied cwd) -- an observed path outside the allowed roots
        (a session opened directly on the host outside this project's own
        controls) is simply dropped, not silently trusted."""
        agent_type = self._classify_agent_type(info.pane_current_command)
        working_directory = None
        if info.pane_current_path:
            resolved, error = resolve_cwd(info.pane_current_path, self.config)
            if error is None:
                working_directory = str(resolved)
        return {"agent_type": agent_type, "working_directory": working_directory,
               "observed_command": info.pane_current_command}

    def terminal_kill_session(self, name: str, confirm_name: str, *,
                              requested_by: str | None = None) -> dict[str, Any]:
        """Terminate exactly one tmux session (kill-session, never kill-
        server) -- same protected_sessions refusal and idempotent-already-
        gone shape as terminal_delete_session, which this calls for the
        actual tmux mechanics and binding/grant cleanup. Two things this
        adds on top of a plain delete:

          1. `confirm_name` must exactly equal `name` -- a SECOND,
             server-side-enforced confirmation for a destructive action,
             never trusting a client-side confirm() dialog alone.
          2. On an actual kill (never on an already-gone no-op), captures
             the pane's real, currently-observed command/cwd immediately
             BEFORE killing it, classifies that into a safe agent_type +
             validated working_directory, and persists it
             (killed_sessions.py) so a later terminal_reopen_session can
             recreate a NEW session under the same name without ever
             guessing. `metadata_complete` in the response tells the
             caller (the dashboard) whether that will actually be
             possible, so it can warn BEFORE the kill if not."""
        action = "kill_session"
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=error,
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": error, "session": name}
        if not valid_session_name(name):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_SESSION_NAME",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "INVALID_SESSION_NAME", "session": name}
        if session_input_denied_by_pattern(name, self.config):
            self.audit.record(action=action, session=None, result="BLOCKED", reason="ACCESS_DENIED",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "ACCESS_DENIED"}
        if confirm_name != name:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="CONFIRMATION_MISMATCH",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "CONFIRMATION_MISMATCH", "session": name}
        # Protected check is also lifecycle.delete()'s own first move (see
        # its docstring) -- repeated here only so this can short-circuit
        # BEFORE ever querying tmux for metadata to capture, not because
        # the refusal itself would otherwise be missed.
        if name in self.config.session_lifecycle.protected_sessions:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="SESSION_PROTECTED",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "SESSION_PROTECTED", "session": name}
        try:
            info = self.tmux.get_session(name)
        except TmuxError as exc:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="TMUX_ERROR",
                              actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
            return {"error": "TMUX_ERROR", "reason": str(exc), "session": name}
        metadata = self._capture_reopen_metadata(info) if info is not None else None
        if info is not None:
            if blocker := self._session_delete_runtime_blocker(name, info):
                self.audit.record(action=action, session=name, result="BLOCKED", reason=blocker,
                                  actor=requested_by, node_id=self.REGISTRY_LOCAL_NODE_ID)
                return {"error": blocker, "session": name}
            # Final flush + an automatic checkpoint BEFORE the process is
            # actually gone -- captures whatever output happened since
            # the last reconcile pass, and leaves an explicit marker in
            # the timeline that this is where the session ended (task
            # item 7's own "Restore context" reads this checkpoint first).
            try:
                self._capture_session_knowledge([info])
                identity = SessionIdentity.from_session_info(info)
                instance_id = make_instance_id(session_id=identity.session_id or "-",
                                               pane_id=identity.pane_id or "-",
                                               created_epoch=identity.created_epoch)
                self.session_knowledge.add_checkpoint(
                    self.REGISTRY_LOCAL_NODE_ID, name, instance_id, kind="pre_kill",
                    summary=f"session killed by {requested_by or 'unknown'}")
                if hasattr(self.tmux, "binary"):
                    self.tmux.stop_output_capture(name)
            except Exception:  # noqa: BLE001 -- knowledge capture must never block or fail an actual kill
                pass
        references = self._session_delete_local_references(name)
        result = self.lifecycle.delete(name, protected_sessions=self.config.session_lifecycle.protected_sessions)
        ok = "error" not in result
        if ok:
            self._cleanup_after_session_gone(name)
            if result.get("action") == "deleted" and metadata is not None:
                record = self.killed_sessions.record(
                    name, agent_type=metadata["agent_type"], working_directory=metadata["working_directory"],
                    observed_command=metadata["observed_command"], killed_by=requested_by,
                )
                result["reopen_metadata"] = {
                    "agent_type": record.agent_type, "working_directory": record.working_directory,
                    "metadata_complete": record.metadata_complete,
                }
            else:
                result["reopen_metadata"] = None
            # Registry: KILLED, never removed -- see session_registry.py's
            # own docstring on why Kill/Delete only ever change `status`.
            # cwd/agent_type reuse the SAME pane-state capture just above
            # (metadata) rather than re-deriving it -- also means a
            # session killed before any reconcile pass ever ran for it
            # (no registry row yet) still gets a real, complete record,
            # not an empty one (see mark_killed's own upsert docstring).
            self.session_registry.mark_killed(
                self.REGISTRY_LOCAL_NODE_ID, name, killed_by=requested_by,
                reopen_metadata=result.get("reopen_metadata"),
                cwd=metadata["working_directory"] if metadata else None,
                agent_type=metadata["agent_type"] if metadata else None,
                backend_type=self._registry_backend_type(),
                identity=(instance_identity(getattr(info, "session_id", None),
                                            getattr(info, "created_epoch", None))
                          if info is not None else None),
            )
            self._mark_lifecycle_deleted(name, actor=requested_by or "kill")
            result["references"] = references
        self.audit.record(action=action, session=name, result="KILLED" if ok else "BLOCKED",
                          reason=result.get("error") or result.get("action"), actor=requested_by,
                          node_id=self.REGISTRY_LOCAL_NODE_ID)
        return result

    def terminal_rename_session(self, name: str, new_name: str, *,
                                requested_by: str | None = None) -> dict[str, Any]:
        """Rename Session feature (task: "bổ sung tính năng Rename Session
        trực tiếp trên Dashboard"): the session's REAL identity -- its
        process/PID, tmux's own internal $N/%N ids, all history --
        is never lost; only the human-readable NAME every store keys on
        changes, in place, everywhere. On Linux this is a real `tmux
        rename-session` (the pane/process is completely untouched); on
        the Windows backend it's an in-process dict re-key (see
        WindowsSessionBackend.rename_session) -- either way this method
        itself never knows or cares which backend it's talking to,
        exactly like every other call on self.tmux.

        Propagates to every LOCAL, per-node store that keys on session
        name (bindings, dashboard grants, the session registry) so a
        rename never silently orphans a binding/grant or resets this
        session's registry history -- see each store's own
        rename/rename_session_references docstring for exactly what
        "never lost" means there. Fleet-wide, CENTRAL stores that also
        key on session name (queue_store.py, integration_store.py) are
        NOT reachable from here (TerminalService has no reference to
        them -- they're composed one layer up, at the controller/MCP
        wiring level) -- mcp_app.py's terminal_rename_session tool calls
        this first, then renames those too, in the same tool call."""
        action = "rename_session"
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=error)
            return {"error": error, "session": name}
        if not valid_session_name(name):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_SESSION_NAME")
            return {"error": "INVALID_SESSION_NAME", "session": name}
        if not valid_new_session_name(new_name):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_NEW_SESSION_NAME")
            return {"error": "INVALID_NEW_SESSION_NAME", "session": name, "new_name": new_name}
        if new_name == name:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="SAME_NAME")
            return {"error": "SAME_NAME", "session": name}
        if name in self.config.session_lifecycle.protected_sessions:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="SESSION_PROTECTED")
            return {"error": "SESSION_PROTECTED", "session": name}
        if new_name in self.config.session_lifecycle.protected_sessions:
            # A rename must never let a session ASSUME a protected name
            # either -- symmetric with the check above.
            self.audit.record(action=action, session=name, result="BLOCKED", reason="TARGET_NAME_PROTECTED")
            return {"error": "TARGET_NAME_PROTECTED", "session": name, "new_name": new_name}
        if (not valid_session_name(new_name)
                or any(word in new_name.casefold() for word in SENSITIVE_SESSION_WORDS)):
            # The name whitelist is gone, but the reason THIS check existed
            # is not: a rename must never be a back door into a
            # SENSITIVE_SESSION_WORDS name ("prod-database", "ssh-tunnel"),
            # which _read_authorized_with_grant refuses outright and which no
            # grant or default policy can open. Renaming into one would
            # otherwise strand the session as permanently unreadable, or --
            # worse, if that floor ever regressed -- quietly relabel a
            # granted session as a sensitive one.
            self.audit.record(action=action, session=name, result="BLOCKED", reason="TARGET_NAME_NOT_ALLOWED")
            return {"error": "TARGET_NAME_NOT_ALLOWED", "session": name, "new_name": new_name}
        try:
            info = self.tmux.get_session(name)
        except TmuxError as exc:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="TMUX_ERROR")
            return {"error": "TMUX_ERROR", "reason": str(exc), "session": name}
        if info is None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="SESSION_NOT_FOUND")
            return {"error": "SESSION_NOT_FOUND", "session": name}
        try:
            existing_new = self.tmux.get_session(new_name)
        except TmuxError:
            existing_new = None
        if existing_new is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="NAME_COLLISION")
            return {"error": "NAME_COLLISION", "session": name, "new_name": new_name}
        try:
            self.tmux.rename_session(name, new_name)
        except TmuxError as exc:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="TMUX_ERROR")
            return {"error": "TMUX_ERROR", "reason": str(exc), "session": name, "new_name": new_name}
        # From here on the REAL rename already happened -- every
        # propagation step below is best-effort bookkeeping on top of an
        # already-successful rename, never something that could leave
        # the caller thinking the rename itself failed. A failure in any
        # one of these is recorded as a warning, not returned as
        # {"error": ...} (see warnings below).
        warnings: list[str] = []
        try:
            bindings_updated = self.bindings.rename_session_references(name, new_name)
        except Exception as exc:  # noqa: BLE001
            bindings_updated = 0
            warnings.append(f"bindings: {exc}")
        try:
            grant_renamed = self.grants.rename_session(name, new_name)
        except Exception as exc:  # noqa: BLE001
            grant_renamed = False
            warnings.append(f"grants: {exc}")
        try:
            self.session_registry.rename(self.REGISTRY_LOCAL_NODE_ID, name, new_name)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"session_registry: {exc}")
        self.audit.record(action=action, session=name, result="RENAMED",
                          reason=f"-> {new_name}" + (f" (requested_by={requested_by})" if requested_by else ""))
        return {"old_name": name, "new_name": new_name, "bindings_updated": bindings_updated,
               "grant_renamed": grant_renamed, "warnings": warnings}

    def terminal_reopen_session(self, name: str, *, agent_type: str | None = None, cwd: str | None = None,
                                grant_mode: str = "none", requested_by: str | None = None) -> dict[str, Any]:
        """Recreates a NEW tmux session/process under `name` from saved
        Kill metadata (killed_sessions.py) via the exact same
        terminal_create_session this project's Create action already
        uses -- explicitly NOT a resurrection of the killed process's own
        RAM/state; a fresh process, same name/cwd/launcher.

        `agent_type`/`cwd`, when explicitly supplied, OVERRIDE the saved
        metadata field-by-field (never merged/guessed) -- the intended way
        to proceed when saved metadata is incomplete, letting a caller
        pick a safe agent/cwd explicitly rather than this method ever
        inventing one. Refuses with REOPEN_METADATA_INCOMPLETE, naming
        exactly what's still missing, if the effective agent_type is
        unknown, or (for a non-"shell" agent_type) the effective cwd is."""
        action = "reopen_session"
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason=error)
            return {"error": error, "session": name}
        if not valid_session_name(name):
            self.audit.record(action=action, session=name, result="BLOCKED", reason="INVALID_SESSION_NAME")
            return {"error": "INVALID_SESSION_NAME", "session": name}
        record = self.killed_sessions.get(name)
        effective_agent_type = agent_type or (record.agent_type if record else None)
        effective_cwd = cwd or (record.working_directory if record else None)
        if effective_agent_type is None:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="AGENT_TYPE_UNKNOWN")
            return {"error": "REOPEN_METADATA_INCOMPLETE", "session": name, "missing": ["agent_type"]}
        if effective_agent_type != "shell" and not effective_cwd:
            self.audit.record(action=action, session=name, result="BLOCKED", reason="CWD_UNKNOWN")
            return {"error": "REOPEN_METADATA_INCOMPLETE", "session": name, "missing": ["working_directory"]}
        used_saved_metadata_only = record is not None and agent_type is None and cwd is None
        result = self.terminal_create_session(name, effective_agent_type, effective_cwd,
                                              grant_mode=grant_mode, requested_by=requested_by)
        result["reopened_from_metadata"] = used_saved_metadata_only
        if "error" not in result:
            self.killed_sessions.clear(name)
        self.audit.record(action=action, session=name, result="REOPENED" if "error" not in result else "BLOCKED",
                          reason=result.get("error"))
        return result

    # -- Persistent Session Registry (recovery, independent of killed_
    # sessions.py -- see session_registry.py's own module docstring) -----

    @staticmethod
    def _registry_record_dict(record: Any) -> dict[str, Any]:
        return {
            "node_id": record.node_id, "session_name": record.session_name, "key": record.key(),
            "display_name": record.display_name, "node_name": record.node_name,
            "backend_type": record.backend_type, "cwd": record.cwd, "repo_root": record.repo_root,
            "git_remote": record.git_remote, "git_branch": record.git_branch, "last_commit": record.last_commit,
            "agent_type": record.agent_type, "launch_command": record.launch_command,
            "launcher_type": record.launcher_type, "created_at": record.created_at,
            "last_seen_at": record.last_seen_at, "last_activity_at": record.last_activity_at,
            "last_known_state": record.last_known_state, "status": record.status,
            "killed_at": record.killed_at, "deleted_at": record.deleted_at, "offline_at": record.offline_at,
            "metadata_complete": record.metadata_complete, "recoverable": record.recoverable,
            "read_granted": record.read_granted, "input_granted": record.input_granted,
            "grant_updated_at": record.grant_updated_at, "binding_names": list(record.binding_names),
            "notes": record.notes, "tags": list(record.tags),
            # Conversation-continuity follow-up (2026-09-07): `resumable`
            # (recoverable AND a real conversation_id is on record) is
            # the honest, stronger signal a caller/UI should use to
            # decide whether Restore can offer genuine conversation
            # continuity vs. only an honest metadata-only recreate --
            # never inferred client-side from conversation_id alone
            # (this property already encodes the full, correct logic,
            # see session_registry.py's own docstring).
            "conversation_id": record.conversation_id, "resumable": record.resumable,
            "recovery_state": record.recovery_state, "recovery_detail": record.recovery_detail,
            "recovery_updated_at": record.recovery_updated_at,
            # Auto Recovery follow-up (2026-09-07) -- see session_registry.
            # py's own migration docstring for what each of these means.
            "stable_session_id": record.stable_session_id, "worktree_path": record.worktree_path,
            "auto_recovery_enabled": record.auto_recovery_enabled,
            "last_checkpoint_at": record.last_checkpoint_at,
            "last_checkpoint_detail": record.last_checkpoint_detail,
            "recovery_generation": record.recovery_generation, "recovery_attempts": record.recovery_attempts,
        }

    def terminal_registry_list(self, *, recoverable_only: bool = False) -> dict[str, Any]:
        """Every session this process has ever discovered/created, active
        or not -- task item 4's "Active và Recoverable/History" dashboard
        section is this list, split client-side (or via recoverable_only)
        on `status`/`recoverable`, never a second, separately-maintained
        list. A fresh reconcile pass runs first (same as listing sessions
        itself would) so this is never staler than the live session list
        happens to be."""
        self.terminal_list_sessions()  # side effect: reconciles the registry (see _reconcile_session_registry)
        from .session_registry import RECOVERABLE_STATUSES
        statuses = RECOVERABLE_STATUSES if recoverable_only else None
        records = self.session_registry.list(node_id=self.REGISTRY_LOCAL_NODE_ID, statuses=statuses)
        if recoverable_only:
            records = [r for r in records if r.recoverable]
        return {"records": [self._registry_record_dict(r) for r in records]}

    def terminal_registry_get(self, session_name: str) -> dict[str, Any]:
        record = self.session_registry.get(self.REGISTRY_LOCAL_NODE_ID, session_name)
        if record is None:
            return {"error": "REGISTRY_RECORD_NOT_FOUND", "session": session_name}
        return self._registry_record_dict(record)

    def terminal_registry_search(self, query: str) -> dict[str, Any]:
        """Task item 9's own explicit scenario: find a project by name/
        path/repo even when the session that was working on it is gone
        or renamed (the "quan_ly_ban_hang" case this feature was built
        for)."""
        if not query or not query.strip():
            return {"records": []}
        records = self.session_registry.search(query.strip())
        return {"records": [self._registry_record_dict(r) for r in records]}

    def terminal_registry_reopen(self, session_name: str, *, agent_type: str | None = None,
                                 cwd: str | None = None, grant_mode: str = "none",
                                 requested_by: str | None = None) -> dict[str, Any]:
        """Recreate a session FROM REGISTRY METADATA -- explicitly a fresh
        process, never a resurrection of whatever RAM/state the original
        had (task item 5's own explicit requirement: "Không giả khôi phục
        RAM/process cũ; ghi rõ đây là recreate from metadata"). Reuses
        terminal_create_session exactly like terminal_reopen_session
        (killed_sessions.py-backed) already does -- the only difference
        is WHERE the agent_type/cwd come from: this registry (which has
        an entry for any session ever reconciled here, not only ones
        explicitly Kill'd through the dashboard -- e.g. mesflow/
        promptflow/quan_ly_ban_hang after this host's tmux server itself
        restarted, none of which killed_sessions.db has any record of at
        all since nothing ever called terminal_kill_session for them).

        Conversation-continuity follow-up (2026-09-07): when `record.
        agent_type` is in config.session_lifecycle.resume_capable_
        agent_types AND the record carries a `conversation_id` (i.e.
        `record.resumable`), this ALSO passes `--resume <id>` (real,
        live-verified Claude Code flag -- see config.py's own docstring)
        so the NEW process continues the SAME conversation, then
        VERIFIES it actually did before ever reporting success --
        `_verify_resume_or_fail` reads the real pane content for Claude
        Code's own explicit failure text ("No conversation found with
        session ID: ...", confirmed live) or the process exiting, and
        ONLY returns success once the pane shows real content with
        neither signal. A verification failure returns `error:
        "RECOVERY_FAILED"` with a `recovery_detail` explaining exactly
        why -- this method NEVER silently falls back to a plain fresh
        session and calls that success; a caller that explicitly wants
        a fresh session instead can still get one via terminal_create_
        session directly. `recovery_state` (RESTORING while in flight,
        RESUMED_OK/RECOVERY_FAILED once resolved) is persisted onto the
        registry row itself (session_registry.py's own `set_recovery_
        state`) for any other caller/dashboard poll to see, not only the
        one that made this specific call.

        A record with no conversation_id (a plain shell, an agent_type
        never declared resume_capable, or a claude/codex session created
        before this feature existed) reopens exactly as before -- an
        honest, metadata-only recreate, never a claim of conversation
        continuity it can't back up."""
        action = "registry_reopen"
        if (error := require_session_lifecycle(self.config)) is not None:
            self.audit.record(action=action, session=session_name, result="BLOCKED", reason=error)
            return {"error": error, "session": session_name}
        if not valid_session_name(session_name):
            return {"error": "INVALID_SESSION_NAME", "session": session_name}
        record = self.session_registry.get(self.REGISTRY_LOCAL_NODE_ID, session_name)
        if record is None:
            return {"error": "REGISTRY_RECORD_NOT_FOUND", "session": session_name}
        effective_agent_type = agent_type or record.agent_type
        effective_cwd = cwd or record.cwd
        if effective_agent_type is None:
            return {"error": "REOPEN_METADATA_INCOMPLETE", "session": session_name, "missing": ["agent_type"]}
        if effective_agent_type != "shell" and not effective_cwd:
            return {"error": "REOPEN_METADATA_INCOMPLETE", "session": session_name, "missing": ["cwd"]}
        resume_target = (record.conversation_id
                        if (effective_agent_type in self.config.session_lifecycle.resume_capable_agent_types
                            and record.conversation_id) else None)
        if resume_target:
            self.session_registry.set_recovery_state(
                self.REGISTRY_LOCAL_NODE_ID, session_name, RECOVERY_STATE_RESTORING,
                detail=f"resuming conversation {resume_target}")
        result = self.terminal_create_session(session_name, effective_agent_type, effective_cwd,
                                              grant_mode=grant_mode, requested_by=requested_by,
                                              resume_session_id=resume_target)
        result["recreated_from_registry"] = True
        if "error" in result:
            if resume_target:
                self.session_registry.set_recovery_state(
                    self.REGISTRY_LOCAL_NODE_ID, session_name, RECOVERY_STATE_FAILED,
                    detail=f"create failed: {result.get('error')}")
            self.audit.record(action=action, session=session_name, result="BLOCKED", reason=result.get("error"))
            return result
        # Reflects ACTIVE immediately rather than waiting for the next
        # ordinary poll's own reconcile pass to notice.
        self.session_registry.upsert_seen(
            self.REGISTRY_LOCAL_NODE_ID, session_name, backend_type=self._registry_backend_type(),
            cwd=effective_cwd, agent_type=effective_agent_type, conversation_id=resume_target,
        )
        # Same watchdog close-out _reconcile_session_registry's own
        # ordinary ACTIVE path already does -- without this, a drop event
        # this exact reopen just resolved would otherwise sit
        # unrecovered until whatever LATER call happens to run a normal
        # reconcile pass (list_sessions), which may be much later.
        self.session_registry.mark_drop_events_recovered_for(self.REGISTRY_LOCAL_NODE_ID, session_name)
        if resume_target:
            verified, detail = self._verify_resume_or_fail(session_name, resume_target)
            result["resume_verified"] = verified
            result["resume_detail"] = detail
            if verified:
                self.session_registry.set_recovery_state(
                    self.REGISTRY_LOCAL_NODE_ID, session_name, RECOVERY_STATE_RESUMED_OK, detail=detail)
            else:
                self.session_registry.set_recovery_state(
                    self.REGISTRY_LOCAL_NODE_ID, session_name, RECOVERY_STATE_FAILED, detail=detail)
                result["error"] = "RECOVERY_FAILED"
                result["recovery_detail"] = detail
                self.audit.record(action=action, session=session_name, result="RECOVERY_FAILED", reason=detail)
                return result
        self.audit.record(action=action, session=session_name, result="REOPENED",
                          reason=f"resumed={resume_target!r}" if resume_target else "metadata_only")
        return result

    def _verify_resume_or_fail(self, session_name: str, conversation_id: str) -> tuple[bool, str]:
        """Real, bounded (RESUME_VERIFY_TIMEOUT_SECONDS) verification that
        a `--resume <conversation_id>` launch actually continued that
        conversation -- never trusts "the process started" alone. Real
        signals, live-verified against Claude Code 2.1.258 on a real
        Windows node (2026-09-07):
          - Claude Code prints the literal text "No conversation found
            with session ID: <id>" and EXITS when the id doesn't resolve
            -- this is Claude Code's OWN refusal to silently start fresh,
            not a fallback this project has to build; it just has to be
            detected and reported honestly.
          - A workspace-trust confirmation dialog ("Quick safety check...
            trust this folder?") can reappear even on resume for a cwd
            Claude Code hasn't independently trust-recorded -- this is
            NEVER auto-dismissed here (auto-approving a security prompt
            on the operator's behalf would be exactly the kind of silent
            bypass this project's own permission model exists to
            prevent); it is reported as an unresolved, alive-but-
            unconfirmed outcome instead, same as a genuine timeout.
          - Otherwise: the pane rendering real, non-empty content with
            neither signal present is treated as resumed -- best-effort
            (never a byte-for-byte transcript comparison), same
            disclosed-heuristic posture as classify_status elsewhere in
            this project."""
        deadline = time.monotonic() + RESUME_VERIFY_TIMEOUT_SECONDS
        last_output = ""
        while time.monotonic() < deadline:
            try:
                info = self.tmux.get_session(session_name)
            except TmuxError:
                info = None
            if info is None:
                return False, "session vanished during resume verification"
            try:
                last_output = "\n".join(self.tmux.capture_lines(session_name, 30))
            except TmuxError:
                last_output = ""
            if RESUME_FAILURE_PATTERN.search(last_output):
                return False, f"Claude Code reported no conversation found for id {conversation_id}"
            if info.pane_dead:
                return False, f"process exited during resume verification -- last output: {last_output[-500:]!r}"
            if last_output.strip() and not TRUST_DIALOG_PATTERN.search(last_output):
                return True, "resume launched and rendered real content with no failure signal observed"
            time.sleep(RESUME_VERIFY_POLL_INTERVAL_SECONDS)
        if TRUST_DIALOG_PATTERN.search(last_output):
            return False, ("resume is alive but awaiting a workspace-trust confirmation this project never "
                           "auto-dismisses -- resolve manually (attach/Open Terminal), then retry if needed")
        return False, (f"resume verification timed out after {RESUME_VERIFY_TIMEOUT_SECONDS}s with no clear "
                       f"signal -- last output: {last_output[-500:]!r}")

    def terminal_registry_purge(self, session_name: str, *, purged_by: str | None = None) -> dict[str, Any]:
        """The ONE hard-delete path for a registry row (task item 6) --
        separate from Kill/Delete of the runtime session, which never
        touches the registry row's existence, only its `status`. Refuses
        an ACTIVE record outright (purging a currently-live session's own
        history makes no sense and almost certainly indicates the caller
        meant Kill, not this)."""
        record = self.session_registry.get(self.REGISTRY_LOCAL_NODE_ID, session_name)
        if record is None:
            return {"error": "REGISTRY_RECORD_NOT_FOUND", "session": session_name}
        if record.status == "ACTIVE":
            return {"error": "SESSION_STILL_ACTIVE", "session": session_name}
        self.session_registry.purge(self.REGISTRY_LOCAL_NODE_ID, session_name, purged_by=purged_by)
        self.audit.record(action="registry_purge", session=session_name, result="PURGED", reason=purged_by)
        return {"session": session_name, "purged": True}

    def terminal_watchdog_events(self, *, unacknowledged_only: bool = False, limit: int = 50) -> dict[str, Any]:
        """This node's own "session dropped unexpectedly" events (task:
        "theo dõi và noti session nào bị rớt đột ngột") -- recorded by
        _reconcile_session_registry the moment mark_missing sees a
        session vanish with no prior Kill. Node-level (whole node went
        offline) events live in NodeRegistry instead -- controller.py's
        own terminal_watchdog_node_events -- since this store only ever
        knows about ITS OWN node's sessions."""
        events = self.session_registry.list_drop_events(unacknowledged_only=unacknowledged_only, limit=limit)
        return {"events": events}

    def terminal_watchdog_acknowledge(self, event_id: int, *, by: str | None = None) -> dict[str, Any]:
        ok = self.session_registry.acknowledge_drop_event(event_id, by=by)
        if not ok:
            return {"error": "EVENT_NOT_FOUND", "event_id": event_id}
        return {"event_id": event_id, "acknowledged": True}

    def terminal_list_killed_sessions(self) -> dict[str, Any]:
        """Sessions Kill has recorded reopen metadata for, most recent
        first -- self-healing: a record whose name now belongs to a real,
        live session again (created some other way since the kill) is
        cleared here rather than ever listed as still reopenable."""
        if (error := require_session_lifecycle(self.config)) is not None:
            return {"error": error, "killed_sessions": []}
        entries = []
        for item in self.killed_sessions.list():
            try:
                exists = self.tmux.get_session(item.name) is not None
            except TmuxError:
                exists = False
            if exists:
                self.killed_sessions.clear(item.name)
                continue
            entries.append({
                "name": item.name, "agent_type": item.agent_type, "working_directory": item.working_directory,
                "metadata_complete": item.metadata_complete, "killed_at": item.killed_at, "killed_by": item.killed_by,
            })
        return {"killed_sessions": entries}



def _settle_seconds(config: Any, agent_type: str) -> float:
    """Per-agent settle delay (seconds) between the text write and Enter --
    config submit.<agent>.settle_ms, falling back to the historical
    tmux.SEND_TEXT_ENTER_SETTLE_SECONDS for any config predating it."""
    profile = _submit_profile_for(config, agent_type)
    settle_ms = getattr(profile, "settle_ms", None)
    return (settle_ms / 1000.0) if settle_ms else SEND_TEXT_ENTER_SETTLE_SECONDS


def _verify_timeout_seconds(config: Any, agent_type: str) -> float:
    """Per-agent BOUNDED grace window for submit verification. Keeps the
    pre-existing shape exactly -- the wider window only ever applied to
    WIDE_VERIFY_ADAPTERS, since an LLM-backed CLI genuinely takes longer
    to visibly respond than a plain shell -- and only makes that window's
    length configurable (submit.<agent>.composer_grace_ms). A longer
    window can never cause an extra keystroke: nothing in the Claude path
    sends one, it only delays an honest "uncertain" verdict."""
    if agent_type not in WIDE_VERIFY_ADAPTERS:
        return SEND_VERIFY_TIMEOUT_SECONDS
    profile = _submit_profile_for(config, agent_type)
    grace_ms = getattr(profile, "composer_grace_ms", None)
    return (grace_ms / 1000.0) if grace_ms else RECOVERY_VERIFY_TIMEOUT_SECONDS


def _submit_profile_for(config: Any, agent_type: str) -> Any:
    """The submit profile governing ONE agent type: an explicit per-agent
    profile when config defines one, else the `default` profile. Claude and
    unknown agents deliberately land on a single-Enter default -- only Codex
    ships with a retry profile, matching submit_watchdog.retry_agent_types."""
    submit = getattr(config, "submit", None)
    if submit is None:
        return None
    return getattr(submit, agent_type, None) or submit.default
