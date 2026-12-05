"""Typed diagnosis and bounded recovery when the one-task follower hits its TTL.

Flag: `queue.follower_expiry_evidence` (default OFF). Without it nothing here runs.

On expiry the follower asks for ONE bounded diagnosis of the task's session:
- a status probe with a deadline;
- a short tail, used only to look for provider auth prompts, and never stored.

It then records a durable, typed result through `QueueStore.record_follower_expiry`.

Rules:
- **No dispatch.** Recovery is a bounded *re-follow*: ticking an already
  dispatched task (RUNNING/VERIFYING), which only observes and completes. A task
  that is not confirmed dispatched (QUEUED/PRECHECK/READY/DISPATCHING/
  WAITING_SESSION) is never re-followed automatically. A DISPATCH_UNCERTAIN task
  is never retried: it is a typed blocker that needs a human. A re-follow window
  steps through `QueueEngine.observe_task(session, task_id)`, never the lane-wide
  `tick`: it acts only while that task is the lane's current RUNNING/VERIFYING
  task, never claims/reviews/dispatches, and never sends (#169 Codex P1).
- **Equivalent diagnoses only are deduplicated.** A changed cause, status, node,
  error code or auth pattern records a new typed blocker carrying
  `blocker_changed_from` (#169 Codex P2).
- **Typed causes.** STATUS_PROBE_TIMEOUT, CONNECTION_LOST, SESSION_LOST,
  AUTH_EXPIRED (including a Claude pane that reads IDLE while asking for
  /login), DISPATCH_UNCERTAIN, WAITING_INPUT, IDLE_NO_COMPLETION, STILL_RUNNING,
  UNKNOWN.
- **Checkpoint, not content.** The checkpoint keeps the status, observed state,
  error code, node, the auth pattern *name* and a SHA-256 of the inspected tail.
  Raw pane text is never persisted.
- **Bounded.** The number of automatic re-follows per task is counted durably in
  the store, inside the same transaction as the status re-read, so a restart
  cannot reset it.
"""
from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable
from typing import Any

#: Statuses after a confirmed dispatch. Ticking them only observes/completes.
REFOLLOW_STATUSES = frozenset({"RUNNING", "VERIFYING"})
#: Causes where waiting longer can help and needs no human.
REFOLLOW_CAUSES = frozenset({"STILL_RUNNING", "STATUS_PROBE_TIMEOUT", "CONNECTION_LOST"})

DEFAULT_MAX_REFOLLOWS = 2
MAX_REFOLLOWS_CEILING = 5
DIAGNOSE_TIMEOUT_SECONDS = 8.0
TAIL_LINES = 40

_CONNECTION_MARKERS = ("NODE_UNREACHABLE", "OFFLINE", "TUNNEL", "CONNECT", "BACKEND_UNAVAILABLE",
                       "REMOTE", "UNREACHABLE")
_SESSION_LOST = frozenset({"SESSION_NOT_FOUND", "AMBIGUOUS_SESSION"})

# Provider sign-in prompts. Specific phrases only: scrollback that merely
# mentions "login" must not turn a running task into AUTH_EXPIRED.
AUTH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("claude_run_login", re.compile(r"\bplease run /login\b", re.IGNORECASE)),
    ("claude_invalid_api_key", re.compile(r"\binvalid api key\b", re.IGNORECASE)),
    ("oauth_token_expired", re.compile(r"\boauth token (?:has )?expired\b", re.IGNORECASE)),
    ("api_401_authentication_error", re.compile(r"\b401\b.*\bauthentication_error\b", re.IGNORECASE)),
    ("not_logged_in", re.compile(r"\bnot logged in\b", re.IGNORECASE)),
    ("codex_sign_in_again", re.compile(r"\b(?:please )?sign in again\b", re.IGNORECASE)),
    ("codex_token_refresh_failed", re.compile(r"\baccess token could not be refreshed\b", re.IGNORECASE)),
    ("login_required", re.compile(r"\blogin required\b", re.IGNORECASE)),
)

ADMIN_ACTIONS = {
    "AUTH_EXPIRED": ("RELOGIN_PROVIDER",
                     "Re-authenticate the agent CLI in this session on its node (Claude: /login). "
                     "Then an operator re-follows or completes the task. Nothing is retried automatically."),
    "DISPATCH_UNCERTAIN": ("CONFIRM_DISPATCH_OUTCOME",
                           "Inspect the pane. If the prompt ran, let the queue verify it; otherwise "
                           "cancel. Never resend the prompt automatically."),
    "STATUS_PROBE_TIMEOUT": ("CHECK_NODE_HEALTH",
                             "The status probe timed out. Check the node and session health before "
                             "re-following."),
    "CONNECTION_LOST": ("RESTORE_CONNECTIVITY",
                        "The node or tunnel is unreachable. Restore connectivity, then re-follow."),
    "SESSION_LOST": ("INSPECT_SESSION",
                     "The session is gone or ambiguous. Inspect it, then complete or cancel the task."),
    "WAITING_INPUT": ("ANSWER_PROMPT",
                      "The pane waits for input or approval. A human answers it; it is never auto-answered."),
    "IDLE_NO_COMPLETION": ("REVIEW_IDLE_TASK",
                           "The agent turn ended without completion evidence. Review it, then complete, "
                           "continue or cancel."),
    "STILL_RUNNING": ("WAIT_OR_REVIEW",
                      "The agent is still running past the follower TTL. Review progress."),
    "UNKNOWN": ("INSPECT_TASK", "The state could not be classified. Inspect the task."),
}


def _auth_pattern(tail_text: str) -> str | None:
    for name, pattern in AUTH_PATTERNS:
        if pattern.search(tail_text):
            return name
    return None


def classify_expiry(task_status: str | None, observed: dict[str, Any] | None,
                    tail_text: str | None) -> dict[str, Any]:
    """Pure classification. `observed` is a status payload, or `{"error": ...}`."""
    observed = observed if isinstance(observed, dict) else {"error": "STATUS_PROBE_TIMEOUT"}
    error = str(observed.get("error") or "")
    state = str(observed.get("state") or "").upper() or None
    tail_text = tail_text or ""
    auth = _auth_pattern(tail_text) if tail_text else None
    if task_status == "DISPATCH_UNCERTAIN":
        cause = "DISPATCH_UNCERTAIN"
    elif error == "STATUS_PROBE_TIMEOUT":
        cause = "STATUS_PROBE_TIMEOUT"
    elif error in _SESSION_LOST or observed.get("exists") is False:
        cause = "SESSION_LOST"
    elif error and any(marker in error.upper() for marker in _CONNECTION_MARKERS):
        cause = "CONNECTION_LOST"
    elif auth is not None:
        # Before the state checks: Claude reads IDLE while it asks for /login.
        cause = "AUTH_EXPIRED"
    elif error:
        cause = "UNKNOWN"
    elif state in {"WAITING_INPUT", "WAITING_APPROVAL", "PERMISSION_REQUEST"} or observed.get("input_required"):
        cause = "WAITING_INPUT"
    elif state == "RUNNING":
        cause = "STILL_RUNNING"
    elif state == "IDLE":
        cause = "IDLE_NO_COMPLETION"
    else:
        cause = "UNKNOWN"
    action, guidance = ADMIN_ACTIONS[cause]
    return {
        "cause": cause,
        "admin_action": action,
        "guidance": guidance,
        "refollow_eligible": cause in REFOLLOW_CAUSES and task_status in REFOLLOW_STATUSES,
        "checkpoint": {
            "task_status": task_status,
            "observed_state": state,
            "observed_error": error or None,
            "node_id": observed.get("node_id"),
            "auth_pattern": auth,
            "tail_sha256": hashlib.sha256(tail_text.encode("utf-8", "replace")).hexdigest() if tail_text else None,
        },
    }


def bounded_call(fn: Callable[[], Any], seconds: float) -> tuple[bool, Any]:
    """Run `fn` on a daemon thread. Returns (finished, result). Never raises."""
    box: dict[str, Any] = {}

    def run():
        try:
            box["result"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True, name="follower-diagnose")
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        return False, None
    if "error" in box:
        return True, {"error": type(box["error"]).__name__}
    return True, box.get("result")


def make_diagnose(status: Callable[[str], dict[str, Any]], tail: Callable[[str], dict[str, Any]] | None,
                  *, timeout_seconds: float = DIAGNOSE_TIMEOUT_SECONDS
                  ) -> Callable[[str], tuple[dict[str, Any], str]]:
    """Build `diagnose(session) -> (observed, tail_text)`. It is read-only and bounded."""

    def diagnose(session: str) -> tuple[dict[str, Any], str]:
        finished, observed = bounded_call(lambda: status(session), timeout_seconds)
        if not finished:
            return {"error": "STATUS_PROBE_TIMEOUT"}, ""
        if not isinstance(observed, dict):
            observed = {"error": "STATUS_UNREADABLE"}
        text = ""
        if tail is not None and not observed.get("error"):
            done, tailed = bounded_call(lambda: tail(session), timeout_seconds)
            if done and isinstance(tailed, dict) and not tailed.get("error"):
                raw = tailed.get("output", tailed.get("lines", ""))
                text = "\n".join(raw) if isinstance(raw, list) else str(raw or "")
                text = "\n".join(text.splitlines()[-TAIL_LINES:])
        return observed, text

    return diagnose
