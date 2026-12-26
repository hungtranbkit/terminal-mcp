"""Compact, high-level terminal operations built from existing guarded APIs."""
from __future__ import annotations

import logging
import math
import hashlib
import json
import os
import re
import time
import threading
from concurrent.futures import Future, TimeoutError as FutureTimeout
import uuid
from collections.abc import Callable
from typing import Any

from .redaction import redact_text
from .task_labels import title_from
from .queue_policy import QUEUE_SUBMISSION_ACTIONS, queue_disabled_response, queue_submission_enabled


MAX_TARGETS = 25
MAX_TAIL_LINES = 20
MAX_TAIL_CHARS_PER_TARGET = 1_000
MAX_TOTAL_TAIL_CHARS = 16_000
MAX_REASON_CHARS = 500
# start's pre/post observation budget. A cold bare-name status read (location-cache
# miss -> fleet scan) measured 2.9-4.1 s on live HP 591b411 on 2026-12-02; the old fixed
# 2.0 s wait turned every first start into STATUS_PROBE_TIMEOUT dispatched=false. The same
# value is handed to the status read itself so its own deadline matches the wait.
DIRECT_START_PREFLIGHT_SECONDS = 6.0
# send_wait baseline probe cap. The probe shares the send_wait sync budget
# (at most half of what remains, so send + first wait slice still fit) and
# never exceeds the direct-start preflight budget a cold bare-name status
# read was measured to need.
SEND_WAIT_BASELINE_MAX_SECONDS = DIRECT_START_PREFLIGHT_SECONDS
# States that can prove a send executed -- but only as a transition from the
# pre-send baseline (see _wait_slice), never as a pre-existing condition.
_EXECUTION_EVIDENCE_STATES = frozenset({"RUNNING", "WAITING_INPUT"})
# Errors a pre-send probe may retry inside its own budget: nothing was sent,
# and a node that missed one health beat is not a failed start.
DIRECT_START_TRANSIENT_ERRORS = frozenset({"STATUS_PROBE_TIMEOUT", "NODE_UNREACHABLE"})
# A PREFLIGHT record older than this belongs to a crashed call (nothing sent).
DIRECT_START_PREFLIGHT_STALE_SECONDS = 60.0
DIRECT_START_DELEGATED = "DELEGATED_TO_LEGACY"
# A bare NULL claim (AuditStore.claim_idempotency_key, written only by older
# versions for this key namespace) younger than this is an in-flight writer.
# Older ones are HELD: no per-record evidence says whether it sent anything.
DIRECT_START_LEGACY_NULL_FRESH_SECONDS = 30.0
# An ACTIVE ownership row is a routing hint only while freshly confirmed.
# ACTIVE otherwise never expires (only a complete listing from the owner
# marks MISSING; an offline owner never reconciles), so a stale row must
# fall back to bare-name resolution with its AMBIGUOUS_SESSION check.
OWNER_HINT_FRESH_SECONDS = 120.0
OWNER_HINT_CLOCK_SKEW_SECONDS = 60.0
SYNC_WAIT_BUDGET_SECONDS = min(15, max(1, int(os.environ.get("MCP_LONG_CALL_MAX_SEC", "10"))))
DEFAULT_WAIT_SECONDS = 20
MAX_SEND_WAIT_SECONDS = 20
# Compatibility field retained for existing clients. New clients should use
# retry_after_ms below, which deliberately reduces polling pressure.
NEXT_POLL_MIN_MS = 1_000
RECOMMENDED_RETRY_AFTER_MS = 5_000
_RESUME_TOKEN = re.compile(r"^wait_[0-9a-f]{32}$")
_MAX_TARGET_CHARS = 512

# --------------------------------------------------------------------------
# `turn`'s action vocabulary.
#
# WHY IT IS THIS WIDE. The compact ChatGPT surface advertises ONE tool, so
# every normal orchestration step has to be reachable as an action here --
# otherwise the connector needs a second advertised tool and the user is back
# to a wall of "Called tool" rows. The five pane actions below are implemented
# in this module; the rest are routed to handlers injected by mcp_app (see
# CompactTerminalTools.handlers), because re-implementing session lifecycle or
# durable queueing here would be a second source of truth for authorization
# and idempotency. This table is the single place the vocabulary is defined --
# the MCP tool layer validates nothing of its own.
# --------------------------------------------------------------------------
TURN_PANE_ACTIONS = ("inspect", "send", "send_wait", "wait", "resume", "start",
                     # Supervised direct tasks (direct_task.py): an agent turn
                     # ending (IDLE) is not the task ending.
                     "supervise", "supervise_status", "supervise_complete",
                     "supervise_cancel")
# How many QueueEngine ticks one `start` call may spend driving the lane from
# QUEUED to actually dispatched. The engine makes at most ONE transition per
# tick on purpose (claim -> coordinator gate -> dispatch), so a handful is the
# whole start sequence with room for one reconcile; it is a bound on the
# CALLER'S wait, not on the task, which is durable from the first step and is
# carried the rest of the way server-side.
MAX_START_TICKS = 6

# A tick count is not a bound on time, and MAX_START_TICKS above claims to be
# one ("a bound on the CALLER'S wait"). It only bounds TRANSITIONS: when the
# lane is quiet six ticks are a couple of seconds, and when it is busy the same
# six become minutes. Measured on hp-linux 2026-09-21 over 12 real calls:
# `turn action=start` ran p50 92s, p90 179s, max 244s, while every other turn
# action stayed under 10s (send_wait p50 2.5s) and the durable queue path
# answered in 2ms.
#
# The cost is not the waiting itself -- the task is durable from step 1 and the
# follower carries it either way -- it is that a four-minute MCP call cannot
# share a client turn with anything else, which is why one conversation
# accumulated hundreds of separate tool blocks.
#
# So the caller's wait gets a real clock. This is a budget, not a hard ceiling:
# a tick already in flight still finishes, so the worst case is the budget plus
# one tick. Bounding it exactly would mean interrupting a transition mid-way,
# which is precisely what persist-before-dispatch exists to avoid.
# 0 = do not drive the lane on the caller's thread at all: enqueue, hand to
# the follower, return the task_id. The receipt already tells the truth in
# that case (durably queued, execution not yet confirmed),
# because the task is durable from step 1 and the follower carries it whether
# or not the caller stays -- driving ticks here only ever bought an earlier
# `dispatched: True`, and 2026-09-21 measurement priced that convenience at a
# p50 of 92 seconds and a worst case of 244.
#
# The client already works this way: terminal_task_status answers in 2ms and
# ChatGPT calls it 55 times an hour. It does not need this call to block to
# learn the outcome; it needs this call to return so the turn can hold more
# than one thing.
#
# Raise it to re-enable in-call driving (the loop below still honours both
# this budget and MAX_START_TICKS); the fast path is preserved, not deleted.
START_WAIT_BUDGET_SECONDS = 0.0
#: The task is genuinely UNDER WAY -- the only states that may be reported as
#: `dispatched: True`. Found live (hp-linux, 2026-09-19): a single "settled"
#: set conflated these with the refusal states below, so a task the coordinator
#: had just BLOCKED would have come back `dispatched: True`.
START_UNDERWAY_STATUSES = frozenset({
    "DISPATCHING", "RUNNING", "VERIFYING", "COMPLETED", "SKIPPED",
})
#: Stopped, and only a human can move it. `start` must NOT tell the client to
#: stop watching as though work were progressing -- also found live: the
#: coordinator gate paused the lane ("session X is already actively working in
#: the same repo/worktree") and the receipt still read "work is started and
#: tracked server-side", which is how an orchestrator silently drops a task.
START_NEEDS_HUMAN_STATUSES = frozenset({
    "PAUSED", "BLOCKED", "NEEDS_HUMAN", "NEEDS_REWORK", "FAILED", "CANCELLED",
})
#: Waiting on something the server itself will retry -- neither under way nor
#: a human's problem yet.
START_SERVER_PENDING_STATUSES = frozenset({"WAITING_SESSION", "DISPATCH_UNCERTAIN"})
#: `start` stops ticking at any of these: one more tick in this call would tell
#: the caller nothing the server will not handle (or nothing a human has not
#: already been asked for).
START_SETTLED_STATUSES = (START_UNDERWAY_STATUSES | START_NEEDS_HUMAN_STATUSES
                          | START_SERVER_PENDING_STATUSES)

NODE_SSH_FAILURE_STATUSES = frozenset({
    "error", "offline", "auth_failed", "unsupported", "needs_admin",
    "host_key_mismatch", "timeout", "port_closed", "not_configured",
    "command_failed", "route_collision", "route_banner_mismatch",
    "route_unreachable",
})
# action -> handler key in CompactTerminalTools.handlers
# `compact=True` is terminal_turn's DEFAULT, but until 2026-09-21 only
# batch_inspect honoured it -- list_nodes and list_sessions were dispatched as
# `lambda: handler()`, dropping the flag entirely. Measured that day on hp:
# list_nodes returned 6 nodes x 57 fields = 13,655 characters and
# list_sessions 54 sessions x 21 fields = 34,104, almost all of it
# disk byte counts, probe timestamps and contract capability lists. A caller
# that cannot find `status` in that wall asks again, which is precisely the
# "many Called tool rows, no information" complaint. Projected here rather
# than upstream so the FULL endpoint keeps returning everything, and
# compact=False remains a complete escape hatch on this surface too.
_NODE_COMPACT_FIELDS = (
    "id", "status", "platform", "capacity_status", "draining",
    "tmux_session_count", "cpu_percent", "ram_percent",
    "claude_available", "codex_available", "last_error", "capabilities",
)
_SESSION_COMPACT_FIELDS = (
    "name", "node_id", "attached", "activity", "allowed",
    "effective_read", "effective_input",
)


def _slim(row: Any, fields: tuple[str, ...]) -> Any:
    """`row` reduced to `fields`, dropping keys it does not have and any
    null-valued extra. Percentages are rounded: `cpu_percent:
    19.801976426529997` spends 16 characters saying nothing a caller acts on."""
    if not isinstance(row, dict):
        return row
    out: dict[str, Any] = {}
    for key in fields:
        if key not in row:
            continue
        value = row[key]
        if isinstance(value, float):
            value = round(value, 1)
        out[key] = value
    # Keep a refusal reason only when there IS one -- it changes what the
    # caller may do next, so dropping it would force another call.
    reason = row.get("input_denied_reason")
    if reason:
        out["input_denied_reason"] = reason
    # A whitelist that matched NOTHING means this is a shape it does not
    # recognise -- a different projection upstream, a synthetic row, a future
    # field rename. Returning {} there would destroy the caller's data to save
    # bytes, which is strictly worse than not projecting at all, so hand the
    # row back untouched and let the caller see what is really there.
    if not out:
        return row
    return out


def _project_nodes(result: Any, compact: bool) -> Any:
    if not compact or not isinstance(result, list):
        return result
    return [_slim(node, _NODE_COMPACT_FIELDS) for node in result]


def _project_sessions(result: Any, compact: bool) -> Any:
    if not compact or not isinstance(result, dict):
        return result
    sessions = result.get("sessions")
    if not isinstance(sessions, list):
        return result
    projected = dict(result)
    projected["sessions"] = [_slim_session(row) for row in sessions]
    return projected


def _slim_session(row: Any) -> Any:
    slim = _slim(row, _SESSION_COMPACT_FIELDS)
    # Agent-session lifecycle (session_reconciler.py): the state alone is
    # what a caller acts on; the full record is on compact=false/session_lifecycle.
    lifecycle = row.get("lifecycle") if isinstance(row, dict) else None
    if isinstance(slim, dict) and isinstance(lifecycle, dict) and lifecycle.get("state"):
        slim["lifecycle_state"] = lifecycle["state"]
    return slim


# ProjectFlow #97 B06: `required_tools` is a placement requirement, so it is
# only accepted where a placement happens. Elsewhere it would be silently
# ignored, which is exactly the defect it exists to prevent.
MAX_REQUIRED_TOOLS = 16
REQUIRED_TOOL_NAME = re.compile(r"[a-z0-9][a-z0-9._+-]{0,63}")
REQUIRED_TOOLS_ACTIONS = frozenset({"create_session"})


def _validated_required_tools(value: Any) -> tuple[tuple[str, ...] | None, str | None]:
    """Strict shape check for the public `required_tools` argument.

    Names are the node capability names reported by capability_probe
    (`git`, `python`, `docker`, ... plus operator-added probes). Whether a
    name is actually available is decided by the scheduler from the fresh
    node snapshot, never here: an unknown or unavailable name is denied
    there (NO_ELIGIBLE_NODE / REQUIRED_TOOL_UNAVAILABLE)."""
    if value is None:
        return (), None
    if not isinstance(value, (list, tuple)):
        return None, "required_tools must be a list of capability names"
    if len(value) > MAX_REQUIRED_TOOLS:
        return None, f"at most {MAX_REQUIRED_TOOLS} required_tools"
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not REQUIRED_TOOL_NAME.fullmatch(item):
            return None, ("each required_tools entry must be a lowercase capability name "
                          "matching [a-z0-9][a-z0-9._+-]{0,63}")
        if item not in names:
            names.append(item)
    return tuple(names), None


TURN_HANDLER_ACTIONS: dict[str, str] = {
    "put_file": "put_file",
    "list_sessions": "list_sessions",
    "list_nodes": "list_nodes",
    "node_ssh": "node_ssh",
    "create_session": "create_session",
    "delete_session": "delete_session",
    "enqueue_task": "enqueue_task",
    "queue_resume": "queue_resume",
    "queue_run_once": "queue_run_once",
    # TMCP-TASK-ROUTER-001. `start` needs a target; this one finds it. The
    # two are deliberately separate actions rather than one action with an
    # optional target: `start(target=...)` is HARD AFFINITY and must never
    # silently reroute, so a caller that omitted a target by mistake should
    # get TARGET_REQUIRED, not a different session than it expected.
    "route_start": "route_start",
    # TMCP-AGENT-RUNTIME-001 Phase B. The Agent/Skill runtime has to be
    # reachable from the ONE advertised tool, or a connector needs a second
    # control plane to use it -- the exact thing this surface exists to avoid.
    "agent_start": "agent_start",
    "list_agents": "list_agents",
    "get_agent": "get_agent",
    "create_agent": "create_agent",
    "update_agent": "update_agent",
    "list_skills": "list_skills",
    "register_skill": "register_skill",
    "bind_agent_skill": "bind_agent_skill",
    # Read-only: proposes, never deletes. See stale_sessions.py.
    "cleanup_candidates": "cleanup_candidates",
    # Agent-session lifecycle (session_reconciler.py): classification is
    # read-only; reconcile is a dry run unless args.dry_run=false and
    # args.confirm=true.
    "session_lifecycle": "session_lifecycle",
    "session_reconcile": "session_reconcile",
    # TMCP-PROJECT-BOOTSTRAP-001. One logical operation, one turn call.
    "project_plan": "project_plan",
    "project_bootstrap": "project_bootstrap",
    "project_list": "project_list",
    "project_get": "project_get",
    "project_update": "project_update",
    "project_archive": "project_archive",
    "project_phase_status": "project_phase_status",
    "project_advance": "project_advance",
    "project_reconcile_team": "project_reconcile_team",
    "project_start": "project_start",
    "project_recover": "project_recover",
    "task_status": "task_status",
    "task_batch_status": "task_batch_status",
    "task_checkpoint": "task_checkpoint",
    # TMCP-HARNESS-001. The harness is reachable ONLY from here. There is
    # deliberately no standalone harness_* tool: a second surface would be a
    # second place for "may this write the task status" to be decided, and
    # the entire feature is about that question having one answer. Every
    # value below is the same HarnessService method the dashboard routes
    # call, so the one-tool path is never weaker than any other.
    "harness_start": "harness_start",
    "harness_status": "harness_status",
    "harness_resume": "harness_resume",
    "harness_cancel": "harness_cancel",
    "harness_review": "harness_review",
    # Browser gateway (TMCP-BROWSER-GATEWAY-001). The browser has to be
    # reachable from the ONE-tool ChatGPT surface, or ChatGPT would need a
    # second control plane to use it -- which is the exact thing this
    # feature exists to avoid. Same rule as every other routed action: the
    # value is the SAME function the standalone tool is registered from.
    "browser_status": "browser_status",
    "browser_verify": "browser_verify",
    "browser_screenshot": "browser_screenshot",
    "browser_run_task": "browser_run_task",
    "browser_stop": "browser_stop",
}
#: Handler keys `start` composes. They are injected exactly like the ones in
#: TURN_HANDLER_ACTIONS (mcp_app wires them to the very same implementations
#: the standalone tools use) but they are not actions of their own -- a caller
#: never asks for "tick"; it asks for `start` and the server decides how many
#: steps that takes.
START_HANDLER_KEYS = ("enqueue_task", "task_status", "dispatch_tick", "follow_task")
# Short spellings a caller reaches for first. Resolved before dispatch so the
# canonical name is the only thing the routing below has to know about.
TURN_ACTION_ALIASES: dict[str, str] = {
    "list": "list_sessions",
    "sessions": "list_sessions",
    "nodes": "list_nodes",
    "create": "create_session",
    "delete": "delete_session",
    "kill": "delete_session",
    "enqueue": "enqueue_task",
    "task": "task_status",
    "tasks": "task_batch_status",
    "browser": "browser_status",
    "verify": "browser_verify",
    "screenshot": "browser_screenshot",
    "start_auto": "route_start",
    "agent": "get_agent",
    "agents": "list_agents",
    "skills": "list_skills",
    "skill": "register_skill",
    "bind": "bind_agent_skill",
    "bind_skill": "bind_agent_skill",
    "run_agent": "agent_start",
    "cleanup": "cleanup_candidates",
    "projects": "project_list",
    "project": "project_get",
    "plan": "project_plan",
    "bootstrap": "project_bootstrap",
    "phase": "project_phase_status",
    "advance": "project_advance",
    "reconcile": "project_reconcile_team",
    "recover": "project_recover",
    "pm_recover": "project_recover",
    "new_project": "project_bootstrap",
    "stale_sessions": "cleanup_candidates",
    "auto": "route_start",
    "route": "route_start",
    # Short spellings for the harness. `harness` alone reads the status,
    # because asking about a run is overwhelmingly the common case and a
    # bare noun should never be the one that STARTS something.
    "harness": "harness_status",
    "harness_runs": "harness_status",
    "review": "harness_review",
    "start_task": "start",
    "supervised": "supervise",
    "supervise_start": "supervise",
    "long_send": "supervise",
    "dispatch": "start",
    "run": "start",
}
HEADLESS_ACTIONS = ("headless_start", "headless_status", "headless_checkpoint", "headless_cleanup", "headless_cancel", "headless_list")
# Code Mode (code_mode.py): typed read batches, delta, filtering, discovery and
# durable named workflows -- all executed back through `turn` itself.
from .code_mode import CODE_MODE_ACTIONS  # noqa: E402 -- grouped with the action tables
TURN_ACTIONS = (*TURN_PANE_ACTIONS, *TURN_HANDLER_ACTIONS, *HEADLESS_ACTIONS, *CODE_MODE_ACTIONS)

BROWSER_ARGS: dict[str, frozenset[str]] = {
    "browser_verify": frozenset({"url", "assertions", "viewport_width", "viewport_height",
                                   "timeout_seconds", "screenshot", "wait_for"}),
    "browser_run_task": frozenset({"task", "url", "viewport_width", "viewport_height",
                                     "timeout_seconds", "screenshot", "session_id",
                                     "allow_mutations"}),
    "browser_status": frozenset({"probe"}),
    "browser_screenshot": frozenset({"url", "viewport_width", "viewport_height",
                                       "timeout_seconds", "full_page"}),
    # Takes nothing: it releases whatever this gateway has in flight.
    "browser_stop": frozenset(),
}

#: Phase B action -> the argument names it accepts through `turn(args=...)`.
#: Mirrors BROWSER_ARGS exactly: one table, checked before the call, so an
#: unknown key is an error here rather than a TypeError inside a handler.
AGENT_ARGS: dict[str, frozenset[str]] = {
    "agent_start": frozenset({"agent_id", "prompt", "title", "priority", "metadata",
                                "request_key", "skill_ids", "include_task_skills", "target"}),
    "list_agents": frozenset({"project_id", "state"}),
    "get_agent": frozenset({"agent_id"}),
    "create_agent": frozenset({"agent_id", "name", "project_id", "description", "runtime",
                                 "max_sessions", "repo", "workspace", "model", "metadata"}),
    "update_agent": frozenset({"agent_id", "name", "project_id", "description", "runtime",
                                 "max_sessions", "repo", "workspace", "model", "metadata",
                                 "state"}),
    "list_skills": frozenset({"latest_only"}),
    "register_skill": frozenset({"skill_id", "version", "body", "name", "summary", "metadata"}),
    "bind_agent_skill": frozenset({"agent_id", "skill_id", "kind", "version"}),
    "cleanup_candidates": frozenset({"limit"}),
    "session_lifecycle": frozenset({"session"}),
    "session_reconcile": frozenset({"dry_run", "confirm"}),
    "project_plan": frozenset({"name", "description", "repo_root", "project_id",
                                 "complexity", "runtime", "max_agents"}),
    "project_bootstrap": frozenset({"name", "description", "repo_root", "project_id",
                                      "complexity", "runtime", "max_agents", "policy",
                                      "roles", "request_key"}),
    "project_list": frozenset({"status"}),
    "project_get": frozenset({"project_id"}),
    "project_update": frozenset({"project_id", "name", "description", "policy", "complexity"}),
    "project_archive": frozenset({"project_id"}),
    "project_phase_status": frozenset({"project_id"}),
    "project_advance": frozenset({"project_id", "to_phase", "reason", "gate_evidence",
                                    "handoff"}),
    "project_reconcile_team": frozenset({"project_id"}),
    "project_start": frozenset({"project_id", "prompt", "title", "capabilities", "approval",
                                  "agent_id", "priority", "metadata", "request_key", "target"}),
    # TMCP-HARNESS-001. `task_id` is the positional for every one of these:
    # a harness action is always ABOUT a task, and a run id is the optional
    # narrower way to name the same thing.
    "harness_start": frozenset({"task_id", "prompt", "title", "project_id", "acceptance",
                                  "checks", "changed_paths", "mode", "write_authority",
                                  "node_id", "actor", "steps"}),
    "harness_status": frozenset({"run_id", "task_id", "project_id", "limit"}),
    "harness_resume": frozenset({"run_id", "task_id", "actor", "steps"}),
    "harness_cancel": frozenset({"run_id", "task_id", "reason", "actor"}),
    "harness_review": frozenset({"run_id", "task_id", "project_id", "decision_id",
                                   "resolution", "approve_merge", "actor"}),
    # No required argument: the PM sweeps the whole fleet when no project is
    # named, which is what an operator asking "is anything stuck?" means.
    "project_recover": frozenset({"project_id", "limit", "dry_run"}),
}

#: Arguments without which the action cannot mean anything. Checked here so
#: the refusal names the missing field instead of surfacing as a TypeError.
AGENT_REQUIRED: dict[str, tuple[str, ...]] = {
    "agent_start": ("agent_id", "prompt"),
    "get_agent": ("agent_id",),
    "create_agent": ("agent_id",),
    "update_agent": ("agent_id",),
    "register_skill": ("skill_id",),
    "bind_agent_skill": ("agent_id", "skill_id"),
    "project_plan": ("name",),
    "project_bootstrap": ("name",),
    "project_get": ("project_id",),
    "project_update": ("project_id",),
    "project_archive": ("project_id",),
    "project_phase_status": ("project_id",),
    "project_advance": ("project_id",),
    "project_reconcile_team": ("project_id",),
    "project_start": ("project_id", "prompt"),
    # Only harness_start is required to name a task. status/resume/cancel/
    # review all accept EITHER a run_id or a task_id, which a fixed
    # positional list cannot express -- HarnessService refuses the empty
    # case itself, with a message that names both ways to fix it.
    "harness_start": ("task_id",),
}

_BLOCKED_ERRORS = {
    "ACCESS_DENIED", "ACTION_NOT_ALLOWED", "BINDING_INPUT_DISABLED",
    "BINDING_NOT_PINNED", "GRANT_REQUIRED", "IDENTITY_MISMATCH",
    "INPUT_DISABLED", "PANE_IN_COPY_MODE", "TARGET_AWAITING_APPROVAL",
}


def _bounded(value: Any, limit: int) -> tuple[str, bool]:
    text = str(value or "")
    if len(text) <= limit:
        return text, False
    if limit <= 0:
        return "", True
    return text[:max(0, limit - 1)] + "…", True


class CompactTerminalTools:
    """Composition layer; all authorization and submission stays downstream."""

    def __init__(self, terminal: Any, controller: Any, *,
                 run_journal: Any = None,
                 handlers: dict[str, Callable[..., Any]] | None = None,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self.terminal = terminal
        self.controller = controller
        self.run_journal = run_journal
        # DirectTaskSupervisor, injected by mcp_app. None disables supervise*.
        self.direct_tasks: Any = None
        # SessionReconciler.lifecycle_for, injected by mcp_app. Annotates
        # inspect rows with the agent-session lifecycle state.
        self.lifecycle_lookup: Callable[[str], Any] | None = None
        # task_labels.TaskLabeler, injected by mcp_app. Records the session's
        # "current task" label for the Live Session Monitor; None = off.
        self.task_labels: Any = None
        # code_mode.WorkflowStore, or a factory for one injected by mcp_app
        # (built on first workflow_* call, so a bad DB never stops startup).
        # Both None disables workflow_* (batch/describe need no store).
        self.workflows: Any = None
        self.workflow_factory: Callable[[], Any] | None = None
        # TokenGuard compact delta (args.since_etag): bounded, in memory.
        from .code_mode import DeltaCache
        self.delta_cache: Any = DeltaCache()
        # spec_steward.SpecSteward, injected by mcp_app when enabled. Records
        # each delegated intent (advisory only, never refuses); None = off.
        self.spec_steward: Any = None
        # Late-bound implementations for the discovery/lifecycle/queue actions
        # `turn` routes but does not own (see TURN_HANDLER_ACTIONS). They are
        # the very same functions the individual MCP tools are registered
        # from, injected by mcp_app once those are defined -- so a single-tool
        # surface reuses one implementation instead of growing a second one
        # here, and the wrapper-layer side effects those tools already carry
        # (heartbeat refresh, supervisor-watch cleanup on delete) still run.
        self.handlers: dict[str, Callable[..., Any]] = dict(handlers or {})
        self.node_ssh: Any = None
        from .context_pack import RepoContextCache
        self._repo_context_cache = RepoContextCache()
        self.monotonic = monotonic
        self.sleep = sleep
        self.wall_clock = wall_clock
        self._read_lock = threading.Lock()
        self._reads: dict[tuple, Future] = {}
        self._dispatch_lock = threading.Lock()
        self._dispatches: dict[str, Future] = {}
        self._dispatch_targets: dict[str, Future] = {}

    def _bounded_read(self, key: tuple, read: Callable, seconds: float, *,
                      owner: object = None) -> dict[str, Any]:
        """Bound read-only I/O without cancelling or duplicating an in-flight probe.

        A stalled node may ignore its transport timeout. Keep at most 32 daemon
        readers and one per operation/target; never run a mutation here. A result
        left over from an earlier timed-out call is discarded before a fresh
        probe, since a stale IDLE observation must not complete new work.

        `owner` identifies the request that started a reader. The SAME request
        may wait on its own in-flight reader again (it began inside this
        request, so its answer is not stale); any other caller is still refused.
        Without this, a request whose first wait expired could never observe
        the target again until that reader finished -- the "inspect says IDLE
        but start says STATUS_PROBE_TIMEOUT" symptom.
        """
        if seconds <= 0:
            return {"error": "STATUS_PROBE_TIMEOUT"}
        with self._read_lock:
            self._reads = {k: f for k, f in self._reads.items() if not f.done()}
            future = self._reads.get(key)
            if future is not None and (owner is None or getattr(future, "tmcp_owner", None) is not owner):
                # Do not reuse an observation begun before this request.
                return {"error": "STATUS_PROBE_TIMEOUT"}
            if future is None:
                if len(self._reads) >= 32:
                    return {"error": "STATUS_PROBE_TIMEOUT"}
                future = Future()
                future.tmcp_owner = owner  # type: ignore[attr-defined]
                self._reads[key] = future
                def run():
                    try:
                        future.set_result(read())
                    except Exception as exc:
                        future.set_exception(exc)
                threading.Thread(target=run, daemon=True, name="terminal-bounded-read").start()
        try:
            return future.result(timeout=seconds)
        except FutureTimeout:
            return {"error": "STATUS_PROBE_TIMEOUT"}

    def _fence_key(self, target: str) -> str | None:
        """Canonical per-pane fence key for any target spelling.

        Resolves through `_resolve` so `binding:alias` and a bare binding
        name map to the binding's session, `session:name` maps to `name`,
        and whitespace/prefix variants collapse. Falls back to lexical
        normalization if resolution itself fails -- over-fencing is safe,
        under-fencing is the bug."""
        if not isinstance(target, str) or not target.strip():
            return None
        name = target.strip()
        try:
            kind, value = self._resolve(name)
        except Exception:  # noqa: BLE001 -- fence must never break dispatch
            kind, value = None, name
        if kind is not None:
            name = str(value).strip()
            if kind == "binding":
                try:
                    bound = self.terminal.terminal_get_binding(name)
                except Exception:  # noqa: BLE001
                    bound = None
                if isinstance(bound, dict) and isinstance(bound.get("session"), str) \
                        and bound["session"].strip():
                    name = bound["session"].strip()
        # Lexical cleanup for spellings _resolve leaves nested/unstripped
        # (e.g. "binding: codex", "session: node/codex").
        changed = True
        while changed:
            changed = False
            name = name.strip()
            for prefix in ("binding:", "session:"):
                if name.startswith(prefix):
                    name = name.removeprefix(prefix).strip()
                    changed = True
        name = name.rsplit("/", 1)[-1].strip()
        return name or None

    def _bounded_dispatch(self, key: str, dispatch: Callable[[], dict[str, Any]],
                          seconds: float, *, target: str | None = None,
                          deadline: float | None = None,
                          on_late_result: Callable[[dict[str, Any]], None] | None = None,
                          ) -> dict[str, Any]:
        """Bound the caller wait for a mutation without ever replaying it.

        Rescoped from #139. A timeout or an exception from the dispatch
        itself is AMBIGUOUS: the input may or may not have reached the
        pane, so the caller must not assert dispatched or not, and must
        never auto-replay. NOT_STARTED means nothing was attempted.

        Per-target fence + deadline gate (P1): the fence is keyed by the
        bare session name, not only the idempotency key, and is held by
        the dispatch thread until it actually finishes -- a caller timeout
        does NOT release it. A second dispatch to the same target (any
        key) while one is in flight is TARGET_FENCED (nothing attempted
        by that caller), never a concurrent/late interleave. The thread
        re-checks `deadline` immediately before invoking the mutation:
        if the deadline already passed, it must not type at all. Once the
        mutation has been entered before the deadline it cannot be
        recalled, so a result that lands after the caller timed out is
        handed to `on_late_result` to truthfully update the stored
        receipt instead of leaving TASK_SUBMIT_UNCERTAIN forever.
        """
        if seconds <= 0:
            return {"_dispatch_state": "NOT_STARTED", "error": "DIRECT_START_DEADLINE_EXCEEDED"}
        # Canonical fence key: every spelling of the same pane must fence
        # together -- bare `name`, `node/name`, `session:name`,
        # `binding:alias` (and a bare binding name), with stray
        # whitespace. Keying on the raw spelling let `binding:alias`
        # type concurrently with `name` into the same pane. Same bare
        # name on two nodes over-fences while a dispatch is in flight;
        # that fails closed (retryable) rather than typing into the wrong
        # session, which is the safe direction for a name collision.
        fence = self._fence_key(target) if target else None
        with self._dispatch_lock:
            self._dispatches = {k: f for k, f in self._dispatches.items() if not f.done()}
            self._dispatch_targets = {k: f for k, f in self._dispatch_targets.items()
                                      if not f.done()}
            if key in self._dispatches:
                return {"_dispatch_state": "IN_PROGRESS", "error": "DIRECT_SUBMIT_IN_PROGRESS"}
            if fence is not None and fence in self._dispatch_targets:
                return {"_dispatch_state": "TARGET_FENCED",
                        "error": "DIRECT_TARGET_DISPATCH_IN_PROGRESS"}
            if len(self._dispatches) >= 32:
                return {"_dispatch_state": "NOT_STARTED", "error": "DIRECT_SUBMIT_CAPACITY"}
            future: Future = Future()
            self._dispatches[key] = future
            if fence is not None:
                self._dispatch_targets[fence] = future

        timed_out = threading.Event()
        late_lock = threading.Lock()
        late_fired = {"value": False}

        def fire_late(result: dict[str, Any]) -> None:
            if on_late_result is None:
                return
            with late_lock:
                if late_fired["value"]:
                    return
                late_fired["value"] = True
            try:
                on_late_result(result)
            except Exception:  # noqa: BLE001 -- receipt update must not kill the thread
                pass

        def run() -> None:
            try:
                if deadline is not None and self.monotonic() >= deadline:
                    # Deadline gate: the caller is about to (or already
                    # did) answer TASK_SUBMIT_UNCERTAIN. Typing now would
                    # land after that receipt with no truthful update
                    # path for the caller, so do not type at all.
                    result = {"_dispatch_state": "NOT_STARTED",
                              "error": "DIRECT_START_DEADLINE_EXCEEDED"}
                else:
                    result = dispatch()
            except BaseException as exc:  # noqa: BLE001 -- re-raised to the caller below
                future.set_exception(exc)
                return
            future.set_result(result)
            if timed_out.is_set():
                fire_late(result)

        threading.Thread(target=run, daemon=True, name="terminal-bounded-dispatch").start()
        try:
            return future.result(timeout=seconds)
        except FutureTimeout:
            timed_out.set()
            # Completed between the timeout and the flag: the thread may
            # have missed the late path, so fire it here (exactly once).
            if future.done() and not future.cancelled() and future.exception() is None:
                fire_late(future.result())
            return {"_dispatch_state": "AMBIGUOUS", "error": "DIRECT_SUBMIT_TIMEOUT"}
        except Exception:  # noqa: BLE001 -- send may have happened; never claim it did not
            return {"_dispatch_state": "AMBIGUOUS", "error": "DIRECT_SUBMIT_UNCERTAIN"}

    def _resolve(self, target: str) -> tuple[str, str] | tuple[None, dict[str, Any]]:
        if (not isinstance(target, str) or not target.strip()
                or len(target) > _MAX_TARGET_CHARS):
            return None, {"error": "INVALID_TARGET"}
        target = target.strip()
        if target.startswith("binding:"):
            name = target.removeprefix("binding:")
            if not name:
                return None, {"error": "INVALID_TARGET", "target": target}
            return "binding", name
        if target.startswith("session:"):
            name = target.removeprefix("session:")
            if not name:
                return None, {"error": "INVALID_TARGET", "target": target}
            return "session", name
        binding = self.terminal.terminal_get_binding(target)
        if isinstance(binding, dict) and "error" not in binding:
            return "binding", target
        return "session", target

    def _status(self, target: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        kind, value = self._resolve(target)
        if kind is None:
            return value
        if kind == "binding":
            result = self.terminal.terminal_status_bound(value)
        elif timeout_seconds is not None and hasattr(self.controller, "terminal_status_bounded"):
            result = self.controller.terminal_status_bounded(value, timeout_seconds)
        else:
            result = self.controller.terminal_status(value)
        return {"target": target, "target_type": kind, **result}

    def _first_dispatch_disk_reason(self, target: str, observed: dict) -> str | None:
        """Disk admission for the FIRST dispatch into an existing session.

        Early controller admission using the observed target's registry row
        (status is derived from heartbeat age at registry read time, so an
        "online" row is a fresh sample). Not a substitute for the fresh
        path-specific target-side admission #136 added to session creation.
        Fail closed: unknown node, missing/offline registry row, unknown or
        invalid counters, or any probe error blocks new agent work.

        Recovery-shell exemption, consistent with #136
        (``agent_disk_block_reason`` / lifecycle: shell is never disk-gated,
        so cleanup on a full disk stays possible): only a STRUCTURED shell
        identity exempts. A textual status reason is not evidence of a
        recovery shell -- ``agent_of`` also classifies arbitrary foreground
        commands as shell -- and any structured codex/claude identity wins
        over a shell claim.
        """
        from .direct_task import agent_of
        from .scheduler import agent_disk_block_reason
        try:
            if not isinstance(observed, dict):
                return "target node capacity unknown"
            resource = observed.get("resource")
            identities = [observed.get("agent"), observed.get("agent_type")]
            if isinstance(resource, dict):
                identities.append(resource.get("agent"))
            commands = [observed.get("pane_current_command"),
                        observed.get("current_command")]
            identities = {str(value or "").strip().lower() for value in identities}
            commands = {str(value or "").strip().lower().replace("\\", "/")
                        .rsplit("/", 1)[-1] for value in commands}
            explicit_shell = "shell" in identities or bool(commands & {
                "bash", "sh", "dash", "zsh", "fish", "ksh",
                "pwsh", "powershell", "cmd", "cmd.exe"})
            if (explicit_shell and not ((identities | commands) & {"codex", "claude"})
                    and agent_of(observed) not in {"codex", "claude"}):
                return None
            node_id = observed.get("node_id")
            if not node_id and (
                    str(target or "").strip().startswith("binding:")
                    or observed.get("target_type") == "binding"):
                # Bindings are local-node-scoped and their status payload
                # carries no node_id; the local registry row is the
                # authoritative capacity evidence for that target. A bare
                # binding name resolves to target_type="binding" in
                # _status, so it must get the same local fallback as the
                # literal binding: spelling -- otherwise it is permanently
                # disk-blocked despite a healthy local node.
                node_id = getattr(self.controller, "local_node_id", None)
            registry = getattr(self.controller, "registry", None)
            if not isinstance(node_id, str) or not node_id or registry is None:
                return "target node capacity unknown"
            # A qualified target names its node: capacity evidence for a
            # different node never admits work on this one.
            qualified = str(target or "").strip().removeprefix("session:")
            if "/" in qualified and qualified.partition("/")[0] != node_id:
                return "target node capacity unknown"
            node = registry.get(node_id)
            if node is None or getattr(node, "status", None) != "online":
                return "target node capacity unavailable or stale"
            return agent_disk_block_reason(node, required_agent_type="agent")
        except Exception:  # noqa: BLE001 -- unknown capacity never admits
            return "target node capacity unknown"

    def _tail(self, target: str, lines: int) -> dict[str, Any]:
        kind, value = self._resolve(target)
        if kind is None:
            return value
        result = (self.terminal.terminal_tail_bound(value, lines) if kind == "binding"
                  else self.controller.terminal_tail(value, lines))
        return {"target": target, "target_type": kind, **result}

    @staticmethod
    def _validate_tail_lines(tail_lines: int) -> dict[str, Any] | None:
        if isinstance(tail_lines, bool) or not isinstance(tail_lines, int) or not 1 <= tail_lines <= MAX_TAIL_LINES:
            return {"error": "INVALID_TAIL_LINES", "allowed": "1..20"}
        return None

    @staticmethod
    def _clamp_tail_lines(tail_lines: Any) -> tuple[Any, bool]:
        """Issue #52: a client asking tail_lines=100 got INVALID_TAIL_LINES and
        no status at all. An integer outside 1..20 is clamped (and reported);
        a non-integer is still rejected by _validate_tail_lines."""
        if isinstance(tail_lines, int) and not isinstance(tail_lines, bool):
            clamped = min(MAX_TAIL_LINES, max(1, tail_lines))
            return clamped, clamped != tail_lines
        return tail_lines, False

    def batch_inspect(self, targets: list[str], tail_lines: int = 20,
                      compact: bool = True,

                      mode: str | None = None) -> dict[str, Any]:
        if (not isinstance(targets, list) or not targets or len(targets) > MAX_TARGETS
                or any(not isinstance(target, str) or not target.strip()
                       or len(target) > _MAX_TARGET_CHARS for target in targets)):
            return {"error": "INVALID_TARGETS", "max_targets": MAX_TARGETS}
        if error := self._validate_tail_lines(tail_lines):
            return error
        remaining = MAX_TOTAL_TAIL_CHARS
        rows: list[dict[str, Any]] = []
        response_truncated = False
        for target in targets:
            status = self._status(target)
            if "error" in status:
                reason, clipped = _bounded(status.get("reason") or status["error"], MAX_REASON_CHARS)
                rows.append({"target": target, "error": status["error"], "reason": reason})
                response_truncated |= clipped
                continue
            tail = self._tail(target, tail_lines)
            raw_tail = tail.get("output", "") if "error" not in tail else ""
            allowed = min(MAX_TAIL_CHARS_PER_TARGET, max(0, remaining))
            rendered, clipped = _bounded(raw_tail, allowed)
            remaining -= len(rendered)
            reason, reason_clipped = _bounded(status.get("reason"), MAX_REASON_CHARS)
            row = {
                "target": target,
                "target_type": status.get("target_type"),
                "session": status.get("session"),
                "state": status.get("state", "UNKNOWN"),
                "input_required": bool(status.get("input_required", False)),
            }
            # TMCP-SESSION-HEALTH-001: pass the canonical status payload's
            # own `resource` block straight through, in BOTH compact and
            # full mode. It is the field a dispatcher needs precisely when
            # it is asking about many sessions at once, and it is small
            # (fixed keys, numbers and short enum strings -- no pane text),
            # so it does not compete with the tail budget. Absent whenever
            # the status payload had none, so no existing response changes.
            if isinstance(status.get("resource"), dict):
                row["resource"] = status["resource"]
            if not compact:
                row["reason"] = reason
                row["tail"] = rendered
                row["tail_truncated"] = bool(clipped or tail.get("truncated", False))
                row["exists"] = status.get("exists")
                row["cwd"] = status.get("cwd")
            else:
                # Compact inspect v2 is a decision surface. Keep the fields
                # that help route or act. Preserve established keys so older
                # clients can keep using the same row shape.
                row["reason"] = reason or ""
                row["tail"] = rendered
                row["tail_truncated"] = bool(clipped or tail.get("truncated", False))
                for key, value in (
                    ("node", status.get("node_id")),
                    ("cwd", status.get("cwd")),
                    ("last_activity_s", status.get("last_activity_s")),
                ):
                    if value is not None and value != "":
                        row[key] = value
                resource = status.get("resource")
                git = resource.get("git") if isinstance(resource, dict) else None
                if isinstance(git, dict):
                    if git.get("branch") not in (None, ""):
                        row["branch"] = git["branch"]
                    if git.get("dirty") is not None:
                        row["dirty"] = git["dirty"]
                if status.get("state") == "UNKNOWN" and reason:
                    row["reason"] = reason
            if "error" in tail:
                row["tail_error"] = tail["error"]
            rows.append(row)
            response_truncated |= bool(row.get("tail_truncated")) or reason_clipped
        return {
            "version": 2 if compact else 1,
            "targets": rows,
            "count": len(rows),
            "response_truncated": response_truncated,
            "limits": {"max_targets": MAX_TARGETS, "tail_lines": MAX_TAIL_LINES,
                       "per_target_chars": MAX_TAIL_CHARS_PER_TARGET,
                       "total_tail_chars": MAX_TOTAL_TAIL_CHARS},
            "untrusted_output": True,
            "untrusted_fields": ["targets[].tail"],
        }

    def send_task(self, target: str, text: str, wait_for_accept: bool = True,
                  timeout: float = 20, idempotency_key: str | None = None, *,
                  require_idle: bool = False) -> dict[str, Any]:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_SEND_WAIT_SECONDS:
            return {"status": "FAILED", "error": "INVALID_TIMEOUT", "allowed": "0 < timeout <= 20"}
        kind, value = self._resolve(target)
        if kind is None:
            return {"status": "FAILED", **value}
        # One guarded send call owns WRITE + ACTIVATE + PROVE_ACCEPTED.
        # It sends Enter at most once (or uses the existing Codex watchdog),
        # applies menu/identity guards, and persists the idempotent receipt.
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or
                                            not idempotency_key or len(idempotency_key) > 200 or
                                            "\x00" in idempotency_key):
            return {"status": "FAILED", "error": "INVALID_IDEMPOTENCY_KEY"}
        effective_key = idempotency_key or f"compact-task:{uuid.uuid4()}"
        idle_guard = {"require_idle": True} if require_idle else {}
        result = (self.terminal.terminal_send_bound(
                    value, text, True, False, effective_key, **idle_guard)
                  if kind == "binding" else
                  self.controller.terminal_send_text(
                    value, text, True, False, idempotency_key=effective_key, **idle_guard))
        delivery = result.get("delivery_state") or result.get("submit_status")
        contradictory_confirm = (
            delivery == "SUBMIT_CONFIRMED"
            and result.get("press_enter") is True
            and result.get("enter_sent") is False
        )
        if contradictory_confirm:
            status = "FAILED"
        elif delivery == "SUBMIT_CONFIRMED":
            status = "SUBMIT_CONFIRMED"
        elif delivery == "BLOCKED" or result.get("error") in _BLOCKED_ERRORS:
            status = "BLOCKED"
        else:
            status = "FAILED"
        raw_reason = result.get("submit_reason") or result.get("reason") or result.get("error")
        if contradictory_confirm:
            raw_reason = (
                "receipt invariant violation: SUBMIT_CONFIRMED cannot be trusted because "
                "press_enter=True but enter_sent=False"
            )
        reason, clipped = _bounded(raw_reason, MAX_REASON_CHARS)
        evidence = {
            key: result[key] for key in
            ("delivery_state", "submit_status", "agent_type", "enter_count", "attempts", "enter_sent")
            if key in result
        }
        return {
            "status": status,
            "target": target,
            "target_type": kind,
            "session": result.get("session"),
            "node_id": result.get("node_id"),
            "correlation_id": result.get("correlation_id"),
            "submission_id": result.get("submission_id") or result.get("correlation_id"),
            "reason": reason,
            "evidence": evidence,
            "evidence_truncated": clipped,
            "wait_for_accept": bool(wait_for_accept),
            "timeout": timeout,
        }

    @staticmethod
    def _validate_wait(timeout: float, poll_interval: float) -> dict[str, Any] | None:
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            return {"status": "FAILED", "error": "INVALID_TIMEOUT", "allowed": "timeout > 0"}
        if (isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float))
                or not math.isfinite(poll_interval) or poll_interval < 1):
            return {"status": "FAILED", "error": "INVALID_POLL_INTERVAL", "minimum": 1}
        return None

    @staticmethod
    def _validate_resume_token(resume_token: str) -> bool:
        return isinstance(resume_token, str) and bool(_RESUME_TOKEN.fullmatch(resume_token))

    @staticmethod
    def _checkpoint_id(wait: dict[str, Any]) -> str:
        return f"{wait['run_id']}:{wait['checkpoint_version']}"

    def _durable_result(self, wait: dict[str, Any], *, waited_ms: int = 0,
                        polls: int = 0, tail: str = "", tail_truncated: bool = False) -> dict[str, Any]:
        status = wait["status"]
        result = {
            # MATCHED is retained for existing clients. continuation_status is
            # the durable contract's terminal/pending vocabulary.
            "status": status,
            "continuation_status": "COMPLETE" if status == "MATCHED" else status,
            "target": wait["target"],
            "target_type": wait["target_type"],
            "run_id": wait["run_id"],
            "task_id": wait["run_id"],
            "resume_token": wait["resume_token"],
            "checkpoint_id": self._checkpoint_id(wait),
            "desired_states": wait["desired_states"],
            "execution_required": wait.get("require_execution", False),
            "execution_observed": wait.get("execution_observed", False),
            # Pre-send baseline for send_wait (None for a plain wait / legacy
            # row); execution_armed records that a post-send IDLE (or an IDLE
            # baseline) makes the next active state count as new evidence.
            "baseline_state": wait.get("baseline_state"),
            "execution_armed": bool(wait.get("execution_armed", False)),
            "last_observed_state": wait["last_observed_state"] or "UNKNOWN",
            # Compatibility aliases from the original response.
            "state": wait["last_observed_state"] or "UNKNOWN",
            "input_required": bool(wait["input_required"]),
            "reason": wait["reason"],
            "polls": polls,
            "total_polls": wait["polls"],
            "waited_ms": waited_ms,
            "elapsed_ms": wait["waited_ms"],
            "elapsed_seconds": round(wait["waited_ms"] / 1000, 3),
            "sync_wait_budget_ms": SYNC_WAIT_BUDGET_SECONDS * 1000,
            "requested_timeout_seconds": wait["requested_timeout_seconds"],
            "pending_return_count": wait["pending_return_count"],
            "tail": tail,
            "tail_truncated": tail_truncated,
            "untrusted_output": True,
            "untrusted_fields": ["tail"],
        }
        if status in {"SUPERSEDED", "EXPIRED", "CANCELLED"}:
            result["next_action"] = (
                "This wait is closed and will not be polled again; start a new wait "
                "only if you still need to observe the target")
        if status == "PENDING":
            result.update({
                "next_poll_after_ms": NEXT_POLL_MIN_MS,
                "retry_after_ms": RECOMMENDED_RETRY_AFTER_MS,
                "pending_reason": "SYNC_WAIT_BUDGET_EXHAUSTED",
                "next_action": "Call terminal_turn action=resume with resume_token; do not resend the command",
                "command_cancelled": False,
            })
        return result

    def _wait_slice(self, wait: dict[str, Any], *, timeout: float,
                    poll_interval: float, deadline: float | None = None) -> dict[str, Any]:
        # Terminal results are immutable and returned from SQLite without
        # consulting or redispatching the underlying target.
        if wait["status"] != "PENDING":
            return self._durable_result(wait)

        slice_seconds = min(float(timeout), float(SYNC_WAIT_BUDGET_SECONDS))
        started = self.monotonic()
        deadline = min(started + slice_seconds, deadline) if deadline is not None else started + slice_seconds
        polls = 0
        final: dict[str, Any] = {}
        matched = False
        execution_observed = bool(wait.get("execution_observed"))
        execution_armed = bool(wait.get("execution_armed"))
        baseline_state = str(wait.get("baseline_state") or "").upper() or None
        probe_timed_out = False
        while True:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            polls += 1
            final = self._bounded_read(
                ("status", wait["target"]),
                lambda: self._status(wait["target"], timeout_seconds=max(0.001, remaining)),
                remaining)
            if final.get("error") == "STATUS_PROBE_TIMEOUT":
                probe_timed_out = True
                final = {"state": wait.get("last_observed_state") or "UNKNOWN",
                         "reason": "status probe exhausted synchronous wait budget"}
                break
            if "error" in final:
                break
            state = str(final.get("state", "UNKNOWN")).upper()
            if state in _EXECUTION_EVIDENCE_STATES:
                # Execution evidence must be a transition attributable to
                # THIS send, not a condition that already held before it
                # (#188 follow-up). A session already RUNNING/WAITING_INPUT
                # from earlier work used to satisfy the wait the moment that
                # earlier work went IDLE (or immediately, for a pre-existing
                # WAITING_INPUT in the default desired states), even though
                # the new prompt was still queued or never ran. So an active
                # state counts only when armed: the baseline was IDLE, or an
                # IDLE has been observed since the send (the previous turn
                # ended, so the next active state is a new turn). The one
                # direct transition that also counts is WAITING_INPUT ->
                # RUNNING: the target was blocked on input and our confirmed
                # submit is what it was waiting for. RUNNING -> WAITING_INPUT
                # deliberately does not count; earlier work hitting a prompt
                # looks exactly like that. Activity/pane change is not used
                # as evidence either: earlier work still running produces
                # both, so neither distinguishes the new send. The known
                # trade-off is preserved -- an agent that runs and finishes
                # before the first poll (or a queued prompt whose IDLE gap
                # falls between polls) stays PENDING, never a false MATCHED.
                # A plain wait keeps the old reporting: it observes state,
                # it does not attribute execution to a send.
                if (not wait.get("require_execution") or execution_armed
                        or (baseline_state == "WAITING_INPUT" and state == "RUNNING")):
                    execution_observed = True
            elif state == "IDLE" and wait.get("require_execution"):
                # The previous turn has ended since the send; the next
                # active state is a new turn. IDLE itself is never evidence.
                execution_armed = True
            # A send_wait must not match a pre-existing IDLE: SUBMIT_CONFIRMED
            # alone is not proof the agent executed anything (#75 part B).
            if (state in set(wait["desired_states"])
                    and (not wait.get("require_execution") or execution_observed)):
                matched = True
                break
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            self.sleep(min(float(poll_interval), remaining))

        waited_ms = max(0, round((self.monotonic() - started) * 1000))
        state = str(final.get("state", "UNKNOWN"))
        reason = redact_text(str(final.get("reason") or final.get("error") or ""))
        status = "MATCHED" if matched else ("FAILED" if "error" in final else "PENDING")
        if probe_timed_out and status == "PENDING" and not reason:
            reason = "status probe exhausted synchronous wait budget"
        saved = self.run_journal.record_wait_observation(
            wait["resume_token"], status=status, last_observed_state=state,
            input_required=bool(final.get("input_required", False)), reason=reason,
            polls=polls, waited_ms=waited_ms,
            execution_observed=execution_observed,
            execution_armed=execution_armed,
        )
        # Preserve the useful final tail for the legacy MATCHED shape. A
        # PENDING slice deliberately does no extra remote read after its wait
        # budget expires, keeping both latency and response size predictable.
        tail: dict[str, Any] = {}
        rendered = ""
        clipped = False
        if status == "MATCHED":
            tail = self._bounded_read(
                ("tail", wait["target"], wait["tail_lines"]),
                lambda: self._tail(wait["target"], wait["tail_lines"]),
                deadline - self.monotonic())
            rendered, clipped = _bounded(
                redact_text(str(tail.get("output", ""))) if "error" not in tail else "",
                MAX_TAIL_CHARS_PER_TARGET,
            )
        result = self._durable_result(
            saved, waited_ms=waited_ms, polls=polls, tail=rendered,
            tail_truncated=bool(clipped or tail.get("truncated", False)),
        )
        result["tail_unavailable"] = bool(tail.get("error"))
        return result

    def _capture_send_baseline(self, target: str, deadline: float) -> str:
        """Target state BEFORE a send_wait submit, for execution evidence.

        Best-effort and bounded by the caller's sync budget: a probe that
        errors or times out yields "UNKNOWN", which the wait slice treats
        conservatively (an active state alone is then not evidence; an
        IDLE -> active cycle after the send still is). The baseline never
        blocks or alters the send itself -- the guarded submit remains the
        authority on whether input was accepted.
        """
        remaining = deadline - self.monotonic()
        if remaining <= 0:
            return "UNKNOWN"
        budget = min(SEND_WAIT_BASELINE_MAX_SECONDS, remaining / 2)
        try:
            result = self._bounded_read(
                ("status", target),
                lambda: self._status(target, timeout_seconds=budget),
                budget)
        except Exception:  # noqa: BLE001 -- baseline is evidence, not a gate
            return "UNKNOWN"
        if not isinstance(result, dict) or "error" in result:
            return "UNKNOWN"
        return str(result.get("state") or "UNKNOWN").upper()

    def wait_for_state(self, target: str, desired_states: list[str], timeout: float = DEFAULT_WAIT_SECONDS,
                       poll_interval: float = 1, tail_lines: int = 20,
                       _deadline: float | None = None,
                       _require_execution: bool = False,
                       _baseline_state: str | None = None) -> dict[str, Any]:
        if (not isinstance(target, str) or not target.strip() or len(target) > _MAX_TARGET_CHARS
                or redact_text(target) != target):
            return {"status": "FAILED", "error": "INVALID_TARGET"}
        if (not isinstance(desired_states, list) or not desired_states or len(desired_states) > 20 or
                any(not isinstance(state, str) or not state.strip() or len(state) > 64
                    or redact_text(state) != state for state in desired_states)):
            return {"status": "FAILED", "error": "INVALID_DESIRED_STATES"}
        if error := self._validate_wait(timeout, poll_interval):
            return error
        if error := self._validate_tail_lines(tail_lines):
            return {"status": "FAILED", **error}
        if self.run_journal is None:
            return {"status": "FAILED", "error": "CONTINUATION_STORE_UNAVAILABLE"}
        kind, _value = self._resolve(target)
        if kind is None:
            return {"status": "FAILED", "error": "INVALID_TARGET", "target": target}
        normalized_states = list(dict.fromkeys(state.strip().upper() for state in desired_states))
        try:
            # Persist first. No status polling/sleep occurs until this durable
            # record and its opaque resume token have committed.
            wait = self.run_journal.start_wait(
                target=target.strip(), target_type=kind,
                desired_states=normalized_states, tail_lines=tail_lines,
                requested_timeout_seconds=float(timeout),
                require_execution=_require_execution,
                # Persisted with the wait so resume applies the same
                # baseline; a plain wait stores no baseline and is unchanged.
                baseline_state=_baseline_state if _require_execution else None,
                execution_armed=bool(_require_execution
                                     and _baseline_state == "IDLE"),
            )
        except Exception as exc:  # noqa: BLE001 -- persistence is mandatory here
            return {"status": "FAILED", "error": "CONTINUATION_PERSIST_FAILED",
                    "reason": type(exc).__name__}
        return self._wait_slice(wait, timeout=timeout, poll_interval=poll_interval, deadline=_deadline)

    def resume_wait(self, resume_token: str, timeout: float = DEFAULT_WAIT_SECONDS,
                    poll_interval: float = 1) -> dict[str, Any]:
        if not self._validate_resume_token(resume_token):
            return {"status": "FAILED", "error": "INVALID_RESUME_TOKEN"}
        if error := self._validate_wait(timeout, poll_interval):
            return error
        if self.run_journal is None:
            return {"status": "FAILED", "error": "CONTINUATION_STORE_UNAVAILABLE"}
        try:
            wait = self.run_journal.get_wait(resume_token)
        except KeyError:
            return {"status": "FAILED", "error": "UNKNOWN_RESUME_TOKEN"}
        except TimeoutError:
            return {"status": "FAILED", "error": "EXPIRED_RESUME_TOKEN"}
        return self._wait_slice(wait, timeout=timeout, poll_interval=poll_interval)


    def turn(self, *, action: str, target: str | None = None,
             targets: list[str] | None = None, text: str | None = None,
             desired_states: list[str] | None = None, resume_token: str | None = None,
             timeout: float = DEFAULT_WAIT_SECONDS, poll_interval: float = 1,
             tail_lines: int = 20, compact: bool = True,
             path: str | None = None, content_b64: str | None = None,
             overwrite: bool = False, mode: str | None = None,
             idempotency_key: str | None = None,
             agent_type: str = "shell", working_directory: str | None = None,
             required_tools: list[str] | tuple[str, ...] | None = (),
             initial_prompt: str | None = None, grant_mode: str = "none",
             binding: str | None = None, node: str = "auto",
             title: str | None = None, priority: int = 0,
             metadata: dict[str, Any] | None = None, request_key: str | None = None,
             task_id: str | None = None,
             task_ids: list[str] | None = None,
             long_task: bool = False,
             url: str | None = None, args: dict | None = None,
             confirm: bool | None = None, node_id: str | None = None,
             confirm_token: str | None = None) -> dict[str, Any]:
        """One MCP-call surface for one logical terminal turn.

        Pane actions, implemented here:
        - inspect: status+tail for one target or many targets (`targets`), each
          row carrying the `resource` context/quota health block.
        - send: guarded/idempotent direct submission. With queue disabled,
          start aliases and long_task=True use the durable guarded supervisor.
          Queue-enabled operators retain the legacy durable receipt path.
        - send_wait: submit, then create one durable bounded wait in the same call.
        - wait: create one durable bounded wait.
        - resume: resume a previously PENDING wait.

        Discovery / lifecycle / durable-queue actions, routed to the same
        implementations the individual tools use (see self.handlers):
        - list_sessions (list, sessions), list_nodes (nodes)
        - create_session (create): `target` is the new name; agent_type,
          working_directory, initial_prompt, grant_mode, binding, node apply.
        - delete_session (delete, kill): two calls. 1) `target` only ->
          CONFIRMATION_REQUIRED, nothing deleted, plus `confirmation`: a
          one-time `confirm_token` bound to this node, session, tmux
          instance and caller, valid 300s. 2) the owner repeats with
          `confirm=true, confirm_token=<token>` (or the same keys in args).
          confirm=true alone is answered like step 1. Attached, leased,
          recovering, protected, RUNNING, active-child (tool/background
          job), queued/active-task and recreated sessions are refused
          regardless of confirmation.
        - enqueue_task (enqueue): `target` is the session, `text` the prompt;
          title, priority, metadata, request_key apply.
        - task_status (task): `task_id`. task_batch_status (tasks): `task_ids`.

        Parameters are reused across actions on purpose -- `target` is the
        session for every action that names one, and `text` is the prompt for
        both send and enqueue -- so a single-tool surface stays learnable
        instead of growing a parallel name per verb.

        This deliberately composes the existing methods and handlers rather
        than creating a second authorization, send, wait, lifecycle or
        idempotency implementation.
        """
        normalized = str(action or "").strip().lower().replace("-", "_")
        normalized = TURN_ACTION_ALIASES.get(normalized, normalized)
        # Muse bridge: target="muse" is reserved for the Muse queue.
        # Any session verb aimed at it (send/start/supervise/create...)
        # would dispatch into a tmux session named "muse" or strand a
        # direct task -- refuse and point at the one correct call.
        if (isinstance(target, str) and target.strip().lower() == "muse"
                and normalized in {"inspect", "send", "send_wait", "wait",
                                   "resume", "start", "supervise",
                                   "supervise_status", "supervise_complete",
                                   "supervise_cancel", "create_session",
                                   "delete_session", "queue_resume",
                                   "queue_run_once", "route_start"}):
            return {"status": "FAILED", "error": "USE_ENQUEUE_TASK_TARGET_MUSE",
                    "action": normalized, "target": "muse",
                    "next_action": "terminal_turn action=enqueue_task "
                                   "target=muse text=<task>; read back with "
                                   "action=task_status task_id=<muse_ id>"}
        required_tools, required_tools_error = _validated_required_tools(required_tools)
        if required_tools_error is not None:
            return {"status": "FAILED", "error": "INVALID_REQUIRED_TOOLS", "action": normalized,
                    "detail": required_tools_error}
        if required_tools and normalized not in REQUIRED_TOOLS_ACTIONS:
            return {"status": "FAILED", "error": "REQUIRED_TOOLS_NOT_APPLICABLE", "action": normalized,
                    "detail": "required_tools constrains node placement and is only honoured by create_session",
                    "applies_to": ["create_session"]}
        if normalized == "node_ssh":
            if not isinstance(node_id, str) or not node_id.strip():
                return {"status": "FAILED", "error": "NODE_ID_REQUIRED", "action": normalized}
            try:
                from .remote_connect import validate_node_id
                validate_node_id(node_id.strip())
            except ValueError:
                return {"status": "FAILED", "error": "INVALID_NODE_ID", "action": normalized}
            if not isinstance(args, dict) or "operation" not in args:
                return {"status": "FAILED", "error": "INVALID_ARGS", "action": normalized,
                        "allowed": ["operation", "argv", "timeout"]}
            operation = args.get("operation")
            allowed = {"exec": {"operation", "argv", "timeout"},
                       "status": {"operation"}, "setup": {"operation"}, "verify": {"operation"},
                       "revoke": {"operation"}, "connect": {"operation"}}
            if not isinstance(operation, str) or operation not in allowed:
                return {"status": "FAILED", "error": "INVALID_OPERATION", "action": normalized}
            if set(args) - allowed[operation]:
                return {"status": "FAILED", "error": "INVALID_ARGS", "action": normalized,
                        "allowed": sorted(allowed[operation])}
            if self.node_ssh is None:
                return {"status": "FAILED", "error": "ACTION_UNAVAILABLE", "action": normalized}
            result = (self.node_ssh.exec(node_id.strip(), args.get("argv"), timeout=args.get("timeout", 15.0))
                      if operation == "exec" else getattr(self.node_ssh, operation)(node_id.strip()))
            return {"status": "OK" if result.get("status") not in NODE_SSH_FAILURE_STATUSES else "FAILED",
                    "action": normalized, "result": result}

        if normalized not in TURN_ACTIONS:
            # Recovery guidance is intentionally direct-only even when an
            # operator has temporarily opted the retired queue back in.  The
            # escape hatch permits controlled rollback/testing; it must never
            # make public client guidance queue-first again.
            allowed = [action for action in TURN_ACTIONS if action not in QUEUE_SUBMISSION_ACTIONS]
            aliases = {alias: canonical for alias, canonical in TURN_ACTION_ALIASES.items()
                       if canonical not in QUEUE_SUBMISSION_ACTIONS}
            return {"status": "FAILED", "error": "INVALID_ACTION",
                    "allowed": allowed, "aliases": aliases}

        if normalized in CODE_MODE_ACTIONS:
            return self._code_mode_turn(normalized, args)

        # Issue #118: with the legacy queue retired (production), `start`
        # persists a supervised direct task FIRST and returns its durable
        # task_id; the send is the atomic node-side idle guard only. Before
        # this, start returned TASK_STARTED/SUBMIT_CONFIRMED with task_id=null.
        if (normalized == "start" or (normalized in {"send", "send_wait"} and long_task)) and not queue_submission_enabled():
            if not target or not text:
                return {"status": "FAILED", "error": "TARGET_REQUIRED" if not target else "TEXT_REQUIRED", "dispatched": False}
            if self.direct_tasks is None:
                return {"status": "FAILED", "error": "DURABLE_SUPERVISOR_UNAVAILABLE",
                        "action": "start", "dispatched": False,
                        "next_action": "Restore the durable supervisor before starting work; nothing was sent."}
            return self._supervised_start(
                target, text, timeout=timeout,
                request_key=idempotency_key if idempotency_key is not None else request_key,
                title=title, metadata=metadata, autonomy=(args or {}).get("autonomy"))

        # Codex start is an immediate guarded dispatch, regardless of the
        # historical queue opt-in. Never enqueue an idle Codex as a fallback.
        if normalized == "start" and target and text:
            direct = self._codex_direct_start(target, text, timeout=timeout,
                                               request_key=idempotency_key if idempotency_key is not None else request_key)
            if direct is not None:
                if direct.get("status") == "TASK_STARTED":
                    return self._with_label(direct, self._label_send(
                        target, text, direct.get("send", {}), title, metadata))
                return direct

        # Queue submission is retired for normal public use.  The legacy
        # engine remains for historical/running tasks, but no new queue row is
        # created unless the server operator explicitly opts in.
        # Muse bridge (docs/MUSE_BRIDGE.md): enqueue_task target="muse" is
        # NOT the retired tmux queue -- it records a durable task for the
        # Muse poller and types nothing into any pane, so the queue
        # retirement does not apply to it. Every other target keeps the
        # exact QUEUE_DISABLED behaviour.
        _muse_enqueue = (normalized == "enqueue_task" and isinstance(target, str)
                         and target.strip().lower() == "muse")
        if ((normalized in QUEUE_SUBMISSION_ACTIONS or (normalized == "send" and long_task))
                and not queue_submission_enabled() and not _muse_enqueue):
            return queue_disabled_response(action=normalized)

        if normalized == "delete_session" and confirm is not None:
            # Top-level `confirm` is the spelling the legacy
            # terminal_delete_session tool taught every client. Before it was
            # a parameter here, the schema silently dropped it and every such
            # delete came back CONFIRMATION_REQUIRED -- live on 2026-10-04,
            # three rounds of "deleted" CDTM sessions that were never killed.
            if type(confirm) is not bool:
                return {"status": "FAILED", "error": "INVALID_ARGUMENT", "action": normalized,
                        "detail": "confirm must be a boolean"}
            if isinstance(args, dict) and "confirm" in args and args["confirm"] is not confirm:
                return {"status": "FAILED", "error": "INVALID_ARGUMENT", "action": normalized,
                        "detail": "confirm and args.confirm disagree"}
            args = {**(args if isinstance(args, dict) else {}), "confirm": confirm}
        if normalized == "delete_session" and confirm_token is not None:
            # First-class in the published schema (a client that renders
            # only top-level fields can still confirm); args.confirm_token is
            # the same value spelled inside args.
            if not isinstance(confirm_token, str):
                return {"status": "FAILED", "error": "INVALID_ARGUMENT", "action": normalized,
                        "detail": "confirm_token must be a string"}
            if isinstance(args, dict) and "confirm_token" in args and args["confirm_token"] != confirm_token:
                return {"status": "FAILED", "error": "INVALID_ARGUMENT", "action": normalized,
                        "detail": "confirm_token and args.confirm_token disagree"}
            args = {**(args if isinstance(args, dict) else {}), "confirm_token": confirm_token}

        if normalized in HEADLESS_ACTIONS:
            manager = getattr(self, "headless", None)
            if manager is None:
                return {"error": "HEADLESS_UNAVAILABLE"}
            if node not in ("auto", "local"):
                return {"error": "HEADLESS_REMOTE_NODE_UNSUPPORTED", "node": node}
            return manager.turn(normalized, target=target, text=text or initial_prompt,
                                cwd=working_directory, key=idempotency_key or request_key,
                                task_id=task_id, agent=agent_type)

        if normalized in TURN_HANDLER_ACTIONS:
            if normalized == "enqueue_task":
                if (request_key and idempotency_key
                        and request_key != idempotency_key):
                    return {"status": "FAILED", "error": "IDEMPOTENCY_CONFLICT",
                            "action": normalized,
                            "detail": "request_key and idempotency_key differ"}
                request_key = request_key or idempotency_key
            return self._handler_turn(
                normalized, target=target, text=text, agent_type=agent_type,
                required_tools=required_tools,
                working_directory=working_directory, initial_prompt=initial_prompt,
                grant_mode=grant_mode, binding=binding, node=node, title=title,
                priority=priority, metadata=metadata, request_key=request_key,
                task_id=task_id, task_ids=task_ids, url=url, args=args,
                compact=compact, path=path, content_b64=content_b64,
                overwrite=overwrite, mode=mode)

        requested_tail_lines = tail_lines
        tail_lines, tail_clamped = self._clamp_tail_lines(tail_lines)

        if normalized == "inspect":
            resolved_targets = list(targets or ([] if target is None else [target]))
            if not resolved_targets:
                return {"status": "FAILED", "error": "TARGET_REQUIRED"}
            result = self.batch_inspect(resolved_targets, tail_lines=tail_lines, compact=compact)
            if tail_clamped and isinstance(result, dict):
                result["tail_lines_clamped"] = {"requested": requested_tail_lines,
                                                "used": tail_lines, "max": MAX_TAIL_LINES}
            for row in result.get("targets", []) if isinstance(result, dict) else []:
                note = self._supervised_note(row.get("target"))
                if note is not None:
                    row["supervised_task"] = note
                lifecycle = self._lifecycle_note(row.get("target"))
                if lifecycle is not None:
                    row["lifecycle"] = lifecycle
            return {"status": "OK" if "error" not in result else "FAILED",
                    "action": normalized, "result": result}

        if normalized.startswith("supervise"):
            return self._supervise_turn(normalized, target=target, text=text,
                                        task_id=task_id, args=args,
                                        idempotency_key=idempotency_key,
                                        title=title, metadata=metadata)

        if normalized == "resume":
            if not resume_token:
                return {"status": "FAILED", "error": "RESUME_TOKEN_REQUIRED"}
            result = self.resume_wait(resume_token, timeout=timeout,
                                      poll_interval=poll_interval)
            return self._annotate({"status": result.get("status", "FAILED"),
                                   "action": normalized, "result": result},
                                  result.get("target"))

        if not target:
            return {"status": "FAILED", "error": "TARGET_REQUIRED"}

        if normalized == "start":
            if not text:
                return {"status": "FAILED", "error": "TEXT_REQUIRED"}
            return self._start_turn(target, text, title=title, priority=priority,
                                    metadata=metadata, request_key=request_key)

        if normalized == "send":
            if not text:
                return {"status": "FAILED", "error": "TEXT_REQUIRED"}
            if long_task:
                # Long work must cross the durable persist-before-dispatch
                # boundary in this same MCP call. Do not send first and then
                # make the client inspect/wait: the queue loop/watcher owns
                # dispatch and progress after the receipt is returned.
                queued = self._handler_turn(
                    "enqueue_task", target=target, text=text,
                    agent_type=agent_type, working_directory=working_directory,
                    required_tools=required_tools,
                    initial_prompt=initial_prompt, grant_mode=grant_mode,
                    binding=binding, node=node, title=title, priority=priority,
                    metadata={**(metadata or {}), "long_task": True},
                    request_key=request_key or idempotency_key,
                    task_id=task_id, task_ids=task_ids)
                accepted = queued.get("result") if isinstance(queued, dict) else None
                if queued.get("status") != "OK" or not isinstance(accepted, dict):
                    return {"status": "FAILED", "action": normalized,
                            "mode": "durable_queue", "result": queued}
                # Persisting is only half of "one call". The comment above
                # says the queue loop owns dispatch from here -- but that loop
                # is OFF by default behind two gates (config.queue.enabled and
                # the per-lane auto_dispatch_enabled, see queue_loop.py), so on
                # an ordinary deployment the task would sit QUEUED and nothing
                # would ever start it. Drive the same bounded start sequence
                # `action="start"` uses, and hand it to the same server-side
                # follower, so the durable receipt this returns describes work
                # that is actually under way. Every key this path returned
                # before is unchanged; the start fields are added beside them.
                task_id_started = accepted.get("task_id")
                started: dict[str, Any] = {}
                if task_id_started:
                    ticks, task_state, blocked_reason = self._drive_start(target, task_id_started)
                    started = {
                        "task_id": task_id_started,
                        "session": target,
                        "task_state": task_state,
                        "dispatched": task_state in START_UNDERWAY_STATUSES,
                        "dispatch_ticks": ticks,
                        "server_side_progress": self._follow(target, task_id_started, task_state),
                        **self._start_next_step(task_state, blocked_reason),
                    }
                return {
                    # Unchanged: a long_task send still reports what the
                    # DURABLE QUEUE said, so an existing caller reading
                    # status/mode/receipt/result/client_polling sees exactly
                    # what it saw before.
                    "status": accepted.get("status", "TASK_ACCEPTED"),
                    "action": normalized,
                    "mode": "durable_queue",
                    "receipt": accepted,
                    "result": accepted,
                    "client_polling": False,
                    **started,
                }
            result = self.send_task(target, text, wait_for_accept=True,
                                    timeout=min(float(timeout), MAX_SEND_WAIT_SECONDS),
                                    idempotency_key=idempotency_key)
            return self._with_label({"status": result.get("status", "FAILED"),
                                     "action": normalized, "result": result},
                                    self._label_send(target, text, result, title, metadata))

        states = desired_states or ["IDLE", "WAITING_INPUT"]
        if normalized == "wait":
            result = self.wait_for_state(target, states, timeout=timeout,
                                         poll_interval=poll_interval,
                                         tail_lines=tail_lines)
            return self._annotate({"status": result.get("status", "FAILED"),
                                   "action": normalized, "result": result}, target)

        # send_wait: send first, and only wait if the guarded submit was
        # positively confirmed. A blocked/failed send never creates a wait.
        if not text:
            return {"status": "FAILED", "error": "TEXT_REQUIRED"}
        if error := self._validate_wait(timeout, poll_interval):
            return error
        deadline = self.monotonic() + min(float(timeout), SYNC_WAIT_BUDGET_SECONDS)
        # Capture the pre-send baseline first: execution evidence for this
        # send is a transition from that state, so work already RUNNING /
        # WAITING_INPUT before the send cannot satisfy the wait (#188).
        baseline_state = self._capture_send_baseline(target, deadline)
        sent = self.send_task(target, text, wait_for_accept=True,
                              timeout=min(float(timeout), MAX_SEND_WAIT_SECONDS),
                              idempotency_key=idempotency_key)
        if sent.get("status") != "SUBMIT_CONFIRMED":
            return {"status": sent.get("status", "FAILED"),
                    "action": normalized, "send": sent, "wait": None}
        # Label before waiting: the monitor must show the new task while the
        # turn runs, not after send_wait returns.
        label = self._label_send(target, text, sent, title, metadata)
        waited = self.wait_for_state(target, states, timeout=timeout,
                                     poll_interval=poll_interval,
                                     tail_lines=tail_lines, _deadline=deadline,
                                     _require_execution=True,
                                     _baseline_state=baseline_state)
        return self._with_label(
            self._annotate({"status": waited.get("status", "FAILED"),
                            "action": normalized, "send": sent, "wait": waited}, target),
            label)

    # -- current task label (task_labels.py) ---------------------------------

    @staticmethod
    def _with_label(response: dict[str, Any], label: dict[str, Any] | None) -> dict[str, Any]:
        if label is not None:
            response["current_task"] = {key: label.get(key) for key in
                                        ("summary", "source", "updated_at", "task_id")}
        return response

    def _label_session(self, target: Any, result: Any) -> tuple[Any, Any]:
        node_id, name = (self.task_labels.split_target(target) if self.task_labels
                         else (None, None))
        if isinstance(result, dict):
            node_id = result.get("node_id") or node_id
            name = result.get("session") or name
        return node_id, name

    def _label_send(self, target: Any, text: Any, sent: dict[str, Any], title: Any,
                    metadata: Any) -> dict[str, Any] | None:
        """Titled send -> replace the label; untitled send -> only a first
        label for substantial new work (task_labels.TaskLabeler.on_send)."""
        if self.task_labels is None or sent.get("status") != "SUBMIT_CONFIRMED":
            return None
        node_id, name = self._label_session(target, sent)
        try:
            return self.task_labels.on_send(node_id=node_id, session=name, text=text,
                                            title=title, metadata=metadata)
        except Exception:  # noqa: BLE001 -- a label never breaks a send
            return None

    def _supervised_note(self, target: Any) -> dict[str, Any] | None:
        if self.direct_tasks is None or not isinstance(target, str) or not target:
            return None
        try:
            return self.direct_tasks.annotation(target.strip())
        except Exception:  # noqa: BLE001 -- an annotation must never break a read
            return None

    def _lifecycle_note(self, target: Any) -> dict[str, Any] | None:
        if self.lifecycle_lookup is None or not isinstance(target, str) or not target:
            return None
        try:
            return self.lifecycle_lookup(target.strip())
        except Exception:  # noqa: BLE001 -- an annotation must never break a read
            return None

    def _annotate(self, response: dict[str, Any], target: Any) -> dict[str, Any]:
        """A matched IDLE must not read as DONE while a supervised task is active."""
        note = self._supervised_note(target)
        if note is not None:
            response["supervised_task"] = note
            response["business_complete"] = False
        return response

    def _steward_intake(self, result: dict[str, Any], *, source: str, request_key: str | None,
                        task_ref: str | None, target: str, text: str | None, title: str | None,
                        metadata: Any, trace: Any) -> None:
        """SpecGuard V1 intake (docs/SPECGUARD.md): advisory only.

        Runs after the task exists, never changes the answer's status and
        never raises -- a steward fault must not cost a delegation."""
        if self.spec_steward is None or not task_ref:
            return
        merged = {**(metadata if isinstance(metadata, dict) else {})}
        if isinstance(trace, dict):
            base = merged.get("trace") if isinstance(merged.get("trace"), dict) else {}
            merged["trace"] = {**base, **trace}
            if "acceptance" in base or "acceptance" in trace:
                # Both sides' criteria are kept (never one list replacing the other).
                merged["trace"]["acceptance"] = [base.get("acceptance") or [], trace.get("acceptance") or []]
        caller = merged.get("trace", {}).get("source") if isinstance(merged.get("trace"), dict) else None
        try:
            result["steward"] = self.spec_steward.on_intake(
                source=str(caller or source), request_key=request_key, task_ref=task_ref,
                target=target, text=text, title=title, metadata=merged)
        except Exception:  # noqa: BLE001
            pass

    def _supervise_turn(self, action: str, *, target: str | None, text: str | None,
                        task_id: str | None, args: dict | None,
                        idempotency_key: str | None,
                        title: str | None = None, metadata: Any = None) -> dict[str, Any]:
        """Supervised direct task: keep a long task going across turn ends.

        - supervise: `target` + `text` (and/or args.steps list). Optional
          args.max_continuations (default 6, max 30), args.continue_text,
          args.mode ("auto"|"agent"|"shell").
        - supervise_status: `task_id`, or `target` for its active tasks.
        - supervise_complete: `task_id`; args.outcome DONE|BLOCKED, args.reason.
        - supervise_cancel: `task_id`; args.reason.
        """
        if self.direct_tasks is None:
            return {"status": "FAILED", "error": "ACTION_UNAVAILABLE", "action": action}
        args = args if isinstance(args, dict) else {}
        if action == "supervise":
            if not target:
                return {"status": "FAILED", "error": "TARGET_REQUIRED", "action": action}
            steps = args.get("steps")
            if steps is not None and not isinstance(steps, list):
                return {"status": "FAILED", "error": "INVALID_STEPS", "action": action}
            autonomy = args.get("autonomy")
            if autonomy is not None and not _valid_autonomy_arg(autonomy):
                return {"status": "FAILED", "error": "INVALID_AUTONOMY", "action": action,
                        "accepted": "true, or a list of recovery actions"}
            result = self.direct_tasks.start(
                target.strip(), text=text, steps=steps,
                max_continuations=args.get("max_continuations"),
                continue_text=args.get("continue_text"),
                mode=str(args.get("mode") or "auto"),
                idempotency_key=idempotency_key,
                **({"autonomy": autonomy, "autonomy_by": "mcp:supervise"} if autonomy else {}))
            if (self.task_labels is not None and isinstance(result, dict)
                    and not result.get("error") and result.get("status") != "FAILED"):
                node_id, name = self.task_labels.split_target(target)
                try:
                    label = self.task_labels.on_task(
                        node_id=node_id, session=name,
                        text=text or (steps[0] if steps else None),
                        title=title, task_id=(result.get("task_id")
                                              or (result.get("task") or {}).get("task_id")),
                        source="supervised")
                except Exception:  # noqa: BLE001
                    label = None
                self._with_label(result, label)
            if isinstance(result, dict) and not result.get("error") and result.get("status") != "FAILED" \
                    and not result.get("deduplicated"):
                self._steward_intake(
                    result, source="mcp:supervise", request_key=idempotency_key,
                    task_ref=result.get("task_id") or (result.get("task") or {}).get("task_id"),
                    target=target.strip(),
                    text="\n".join(str(part) for part in [text, *(steps or [])] if part) or None, title=title,
                    metadata=metadata, trace=args.get("trace"))
        elif action == "supervise_status":
            # Reads the durable task store: any client (a new ChatGPT chat, a
            # reconnected connector) gets the same answer for the same id.
            if task_id:
                result = self.direct_tasks.get(task_id)
            elif idempotency_key and hasattr(self.direct_tasks, "get_by_key"):
                result = self.direct_tasks.get_by_key(idempotency_key)
            elif target:
                result = {"status": "OK", "tasks": self.direct_tasks.active_for(target.strip())}
            else:
                return {"status": "FAILED", "error": "TASK_ID_REQUIRED", "action": action,
                        "accepted": ["task_id", "idempotency_key", "target"]}
            if self.spec_steward is not None and isinstance(result, dict) and result.get("task_id"):
                try:
                    result["specguard"] = self.spec_steward.task_view(str(result["task_id"]))
                except Exception:  # noqa: BLE001 -- a SpecGuard fault never costs the status read
                    pass
        elif action == "supervise_complete":
            result = self.direct_tasks.complete(task_id or "", outcome=str(args.get("outcome") or "DONE"),
                                                reason=args.get("reason"))
        else:
            result = self.direct_tasks.cancel(task_id or "", reason=args.get("reason"))
        return {**result, "action": action}


    def _supervised_start(self, target: str, text: str, *, timeout: float,
                          request_key: str | None, title: str | None = None,
                          metadata: dict | None = None,
                          autonomy: Any = None) -> dict[str, Any]:
        """`action=start` as a durable, deduplicated, idle-guarded task.

        Order matters: (1) replay of a known key returns the SAME task and
        never sends; (2) the authorization/idle preflight refuses without
        persisting anything (start is not a queue); (3) the supervisor
        persists the dt_ row, then types through `send_guarded` only.
        """
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= MAX_SEND_WAIT_SECONDS):
            return {"status": "FAILED", "error": "INVALID_TIMEOUT"}
        if request_key is not None and (not isinstance(request_key, str) or
                not request_key or len(request_key) > 200 or "\x00" in request_key):
            return {"status": "FAILED", "error": "INVALID_IDEMPOTENCY_KEY"}
        if autonomy is not None and not _valid_autonomy_arg(autonomy):
            return {"status": "FAILED", "error": "INVALID_AUTONOMY", "dispatched": False,
                    "accepted": "true, or a list of recovery actions"}
        key = request_key or str(uuid.uuid4())
        base = {"action": "start", "mode": "supervised", "session": target,
                "request_key": key, "client_polling": False}
        supervisor = self.direct_tasks
        task_key = "turn-start:" + key
        existing = supervisor.store.by_idempotency_key(task_key)
        if existing is not None:
            if not self._same_start(existing, target, text):
                return {**base, "status": "FAILED", "error": "IDEMPOTENCY_CONFLICT",
                        "task_id": existing["task_id"]}
            return self._supervised_receipt(base, supervisor.get(existing["task_id"], refresh=False),
                                            deduplicated=True)
        # A key already answered by the pre-#118 direct path is never re-sent.
        audit = getattr(self.terminal, "audit", None)
        if audit is not None:
            legacy_direct = audit.get_idempotent_result(
                "codex-direct-start:" + hashlib.sha256(key.encode()).hexdigest())
            if legacy_direct is not None:
                return {**base, "status": "FAILED", "error": "EXISTING_DIRECT_START",
                        "previous": legacy_direct.get("result"),
                        "next_action": "Inspect the earlier direct start; no automatic resend."}
        legacy_lookup = self.handlers.get("legacy_task_by_request_key")
        legacy = legacy_lookup(key) if legacy_lookup is not None else None
        if legacy:
            return {**base, "status": "FAILED", "error": "EXISTING_QUEUE_TASK",
                    "task_id": legacy["id"], "task_state": legacy["status"],
                    "next_action": "Inspect the existing queue task; no automatic migration or resend."}
        try:
            before = self._bounded_read(("supervised-start", target),
                lambda: self._status(target, timeout_seconds=float(timeout)), min(float(timeout), 2.0))
        except Exception:
            return {**base, "status": "FAILED", "error": "DIRECT_STATUS_UNAVAILABLE", "dispatched": False}
        if before.get("error"):
            return {**base, "status": "FAILED", "error": before["error"], "dispatched": False}
        if before.get("allowed") is False or before.get("exists") is False:
            return {**base, "status": "FAILED", "error": "TARGET_NOT_AUTHORIZED", "dispatched": False}
        if before.get("state") != "IDLE" or before.get("input_required"):
            return {**base, "status": "FAILED", "error": "DIRECT_TARGET_NOT_IDLE", "dispatched": False,
                    "task_state": before.get("state", "UNKNOWN")}
        result = supervisor.start(target, text=text, idempotency_key=task_key, require_idle=True,
                                  **({"autonomy": autonomy, "autonomy_by": "mcp:start"}
                                     if autonomy else {}))
        if result.get("deduplicated"):
            # Lost a race with a concurrent start under the same key: the
            # store dedups on the key alone, so re-check the content here or
            # this caller would be told its never-persisted prompt is running.
            winner = supervisor.store.by_idempotency_key(task_key)
            if winner is not None and not self._same_start(winner, target, text):
                return {**base, "status": "FAILED", "error": "IDEMPOTENCY_CONFLICT",
                        "task_id": winner["task_id"], "dispatched": False}
        if result.get("status") == "FAILED" and "task" not in result:
            return {**base, **result, "dispatched": False}
        if result.get("error") == "TARGET_HAS_ACTIVE_SUPERVISED_TASK":
            return {**base, **result, "dispatched": False}
        receipt = self._supervised_receipt(base, result, deduplicated=bool(result.get("deduplicated")))
        # Label the actual accepted target, including logical bindings. Replays
        # and refused/uncertain input never replace existing task labels.
        if (self.task_labels is not None and receipt.get("task_id")
                and not receipt.get("deduplicated") and not result.get("error")
                and receipt.get("receipt") in {"SUBMIT_CONFIRMED", "EXECUTION_ACCEPTED"}):
            try:
                node_id, name = self.task_labels.split_target(target)
                label = self.task_labels.on_task(
                    node_id=before.get("node_id") or node_id,
                    session=before.get("session") or name, text=text,
                    title=title, metadata=metadata, task_id=receipt["task_id"],
                    request_key=key, source="supervised")
                self._with_label(receipt, label)
            except Exception:
                pass
        if receipt.get("task_id") and not receipt.get("deduplicated") and not result.get("error"):
            self._steward_intake(receipt, source="mcp:start", request_key=key, task_ref=receipt["task_id"],
                                 target=target, text=text, title=title, metadata=metadata,
                                 trace=(metadata or {}).get("trace") if isinstance(metadata, dict) else None)
        return receipt

    @staticmethod
    def _same_start(task: dict[str, Any], target: str, text: str) -> bool:
        from .direct_task import TASK_ID_PLACEHOLDER
        # The supervisor stores executable steps with its generated ID
        # substituted. Compare the replay in that same representation.
        replay_text = text.replace(TASK_ID_PLACEHOLDER, task["task_id"])
        return task["target"] == target and (task["steps"] or [None])[0] == replay_text

    @staticmethod
    def _supervised_receipt(base: dict[str, Any], result: dict[str, Any], *,
                            deduplicated: bool) -> dict[str, Any]:
        task = result.get("task") or {}
        state = task.get("state")
        if state in ("BLOCKED", "DISPATCH_UNCERTAIN") or result.get("status") == "BLOCKED":
            status = "BLOCKED"
        elif state in ("FAILED", "CANCELLED"):
            status = "FAILED"
        elif state == "DONE":
            status = "DONE"
        elif task.get("running_confirmed"):
            status = "TASK_STARTED"
        else:
            status = "TASK_ACCEPTED"
        return {**base, "status": status, "task_id": task.get("task_id"), "task_state": state,
                "receipt": task.get("receipt"), "running_confirmed": bool(task.get("running_confirmed")),
                "dispatched": (task.get("dispatches") or 0) > 0 and task.get("receipt") != "NOT_SENT",
                "deduplicated": deduplicated, "submission_id": task.get("submission_id"),
                "reason": task.get("reason"),
                "next_action": task.get("next_action") or "supervise_status(task_id) when asked",
                "task": task}

    def _direct_owner_hint(self, target: str) -> tuple[str, Any | None]:
        """Use one fresh, identity-bearing ACTIVE owner as a hint.

        Rescoped from #139/#105, fenced by the P1 owner-hint fix. A
        bare-name status read can trigger a slow fleet scan; a unique
        durable ACTIVE owner lets the probe go straight to the qualified
        target. The hint is never authority and must not override
        AMBIGUOUS_SESSION on stale evidence:

        * exactly one ACTIVE owner (two or more never guesses);
        * freshly confirmed -- ACTIVE rows never expire on their own
          (only a complete listing from the owner marks MISSING), so
          `last_confirmed_at` must be within OWNER_HINT_FRESH_SECONDS;
        * identity-bearing -- the row must name the instance
          (`instance_id` and/or `created_epoch`) so the live status can
          be verified against it before anything is typed (see
          `_owner_identity_matches`); a row without identity, a stale
          row, or a live status that does not match falls back to
          bare-name resolution, ambiguity check included.

        Explicit qualified targets and bindings are exact and never
        hinted. Returns (probe_target, owner_row_or_None).
        """
        if "/" in target or target.startswith(("binding:", "session:")):
            return target, None
        # A bare name that matches a binding is a pinned binding instance
        # (see _resolve), not a session name: hinting it to node/target
        # would bypass the pin and could send to a different machine.
        try:
            kind, _ = self._resolve(target)
        except Exception:  # noqa: BLE001 -- a hint must never break dispatch
            return target, None
        if kind == "binding":
            return target, None
        ownership = getattr(self.controller, "ownership", None)
        if ownership is None or not hasattr(ownership, "owners"):
            return target, None
        try:
            active = [row for row in ownership.owners(target)
                      if getattr(row, "state", None) == "ACTIVE"]
        except Exception:  # noqa: BLE001 -- a hint must never break dispatch
            return target, None
        if len(active) != 1:
            return target, None
        row = active[0]
        node_id = getattr(row, "node_id", None)
        if not isinstance(node_id, str) or not node_id or "/" in node_id:
            return target, None
        confirmed = getattr(row, "last_confirmed_at", None)
        if (isinstance(confirmed, bool) or not isinstance(confirmed, (int, float))
                or not math.isfinite(confirmed)):
            return target, None
        age = self.wall_clock() - float(confirmed)
        if age > OWNER_HINT_FRESH_SECONDS or age < -OWNER_HINT_CLOCK_SKEW_SECONDS:
            return target, None
        instance_id = getattr(row, "instance_id", None)
        created_epoch = getattr(row, "created_epoch", None)
        has_instance = isinstance(instance_id, str) and bool(instance_id)
        has_created = (isinstance(created_epoch, (int, float))
                       and not isinstance(created_epoch, bool) and created_epoch > 0)
        if not (has_instance or has_created):
            return target, None
        return f"{node_id}/{target}", row

    @staticmethod
    def _owner_identity_matches(owner: Any, status: dict[str, Any]) -> bool:
        """Live status must be the very instance the owner row names.

        At least one identity pair must be comparable and every
        comparable pair must agree; unverifiable is a mismatch
        (fail closed to bare-name resolution). `instance_id` is
        `session_id@created_epoch`; status may carry it directly or as
        `session_id` + `created_epoch` (core._status_payload).
        """
        node_id = status.get("node_id")
        if node_id is not None and node_id != getattr(owner, "node_id", None):
            return False
        owner_instance = getattr(owner, "instance_id", None)
        status_instance = status.get("instance_id")
        if not (isinstance(status_instance, str) and status_instance):
            session_id, created = status.get("session_id"), status.get("created_epoch")
            status_instance = (f"{session_id}@{int(created)}"
                               if session_id and isinstance(created, (int, float))
                               and not isinstance(created, bool) else None)
        owner_created = getattr(owner, "created_epoch", None)
        if not (isinstance(owner_created, (int, float))
                and not isinstance(owner_created, bool) and owner_created > 0):
            owner_created = None
            if isinstance(owner_instance, str) and "@" in owner_instance:
                tail = owner_instance.rsplit("@", 1)[1]
                owner_created = int(tail) if tail.isdigit() else None
        status_created = status.get("created_epoch")
        if not (isinstance(status_created, (int, float))
                and not isinstance(status_created, bool) and status_created > 0):
            status_created = None
        checks: list[bool] = []
        if isinstance(owner_instance, str) and owner_instance and status_instance:
            checks.append(owner_instance == status_instance)
        if owner_created is not None and status_created is not None:
            checks.append(int(owner_created) == int(status_created))
        return bool(checks) and all(checks)

    def _owner_hint_still_valid(self, target: str, owner: Any) -> bool:
        """Re-check the hint immediately before typing: still the unique,
        fresh ACTIVE owner, same instance/generation as probed."""
        probe_target, current = self._direct_owner_hint(target)
        if current is None or probe_target != f"{getattr(owner, 'node_id', None)}/{target}":
            return False
        for field in ("node_id", "instance_id", "created_epoch", "generation"):
            if getattr(current, field, None) != getattr(owner, field, None):
                return False
        return True

    def _codex_direct_start(self, target: str, text: str, *, timeout: float,
                            request_key: str | None) -> dict[str, Any] | None:
        """Immediate Codex startup; None preserves non-Codex legacy behavior.

        The audit reservation is written before the first status probe (phase
        PREFLIGHT) and again before input (phase SEND). A probe that cannot
        observe the target is stored as retryable with input_sent=False; the
        same key may then re-run exactly once at a time (compare-and-swap).
        Anything past PREFLIGHT is never replayed through this entry point.

        OWNERSHIP FENCE. Each call that takes the key gets a fresh random
        ``generation`` in its PREFLIGHT record. Every later write by that call
        (the preflight error receipt, the non-Codex delegation marker, the
        PREFLIGHT -> SEND step and every final receipt) is a compare-and-swap
        from the exact record this call last wrote. If a newer call reclaimed
        the key meanwhile (a stale PREFLIGHT), the swap fails and this call
        returns the CURRENT receipt without sending, delegating or writing.

        ATOMIC INITIAL CLAIM. A keyed call claims the key and writes its
        complete PREFLIGHT record (digest, generation, timestamps,
        input_sent=False) in one SQLite transaction, timed after the write
        lock; it owns the key only once that commits, and the committed record
        is the start of its compare-and-swap chain. The key is never visible
        as a bare NULL claim, so a stalled claimant can never later write
        over a newer owner. A bare NULL claim left by an older writer is in
        progress while fresh and HELD for an operator once stale: age alone
        is never proof that nothing was sent. A database error or an
        uncertain commit fails closed: no probe, no send, reconcile with the
        same key only.
        """
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= MAX_SEND_WAIT_SECONDS):
            return {"status": "FAILED", "error": "INVALID_TIMEOUT"}
        if request_key is not None and (not isinstance(request_key, str) or
                not request_key or len(request_key) > 200 or "\x00" in request_key):
            return {"status": "FAILED", "error": "INVALID_IDEMPOTENCY_KEY"}
        key = request_key or str(uuid.uuid4())
        cache_key = "codex-direct-start:" + hashlib.sha256(key.encode()).hexdigest()
        digest = hashlib.sha256(json.dumps([target, text], ensure_ascii=False).encode()).hexdigest()
        audit = getattr(self.terminal, "audit", None)
        if not hasattr(self.controller, "terminal_status"):
            saved = audit.get_idempotent_result(cache_key) if audit is not None else None
            if saved is None:
                return None
            if saved.get("request_digest") != digest:
                return {"status": "FAILED", "error": "IDEMPOTENCY_CONFLICT"}
            prior = saved.get("result") or {}
            return None if prior.get("status") == DIRECT_START_DELEGATED else prior
        base = {"action": "start", "mode": "direct", "session": target,
                "request_key": key, "idempotency_key": cache_key,
                "dispatched": False, "client_polling": False}
        pending = {**base, "status": "FAILED", "error": "DIRECT_DISPATCH_IN_PROGRESS",
                   "next_action": "Inspect this request; do not resend with a new key."}
        generation = uuid.uuid4().hex

        def record(result: dict[str, Any]) -> dict[str, Any]:
            return {"request_digest": digest, "result": result}

        def uncertain(error: str) -> dict[str, Any]:
            return {**base, "status": "FAILED", "error": error,
                    "next_action": ("Ownership of this request is uncertain after a database "
                                    "error. Reconcile with the same idempotency key only; "
                                    "do not resend with a new key.")}

        # The stored record this call owns, or None while it owns nothing.
        held: dict[str, Any] = {"record": None}

        def current_receipt() -> dict[str, Any]:
            """What a call that lost the key answers: the newer owner's
            receipt, unchanged. A delegation marker is not a receipt, and the
            loser must not delegate a second time, so it gets an explicit
            nothing-sent answer instead."""
            try:
                saved = audit.get_idempotent_result(cache_key)
            except Exception:  # noqa: BLE001 -- unknown state: never guess a receipt
                return uncertain("DIRECT_START_STATE_UNCERTAIN")
            latest = (saved or {}).get("result")
            if not latest:
                # No stored outcome (bare claim): whether anything was sent is unknown.
                return {**pending, "dispatched": None, "input_sent": None}
            if saved.get("request_digest") != digest:
                # Not this request's record: never echo another request's receipt.
                return {"status": "FAILED", "error": "IDEMPOTENCY_CONFLICT"}
            if latest.get("status") == DIRECT_START_DELEGATED:
                return {**base, "status": "FAILED", "error": "DIRECT_START_OWNERSHIP_LOST",
                        "input_sent": False, "delegated_by": "another call with this key",
                        "next_action": "Another call with this key owns it. Inspect; do not resend."}
            return latest

        def owned_write(result: dict[str, Any]) -> bool:
            """Compare-and-swap from the record this call holds. False means
            ownership was lost: nothing was written."""
            if held["record"] is None:
                return False
            try:
                swapped = audit.reclaim_idempotent_result(cache_key, held["record"], record(result))
            except Exception:  # noqa: BLE001 -- a failed or uncertain write is not ownership
                held["record"] = None
                return False
            if not swapped:
                return False
            held["record"] = record(result)
            return True

        # Set just before send_task: from then on input may have reached the
        # target, and SEND is never reclaimed by another call.
        send_attempted = {"value": False}

        def truthful_prior(prior: dict[str, Any]) -> bool:
            """A stored receipt that proves what happened; a racing
            UNCERTAIN/pending write must never clobber it."""
            return (prior.get("status") in ("TASK_DISPATCHED", "TASK_STARTED")
                    or (prior.get("status") == "FAILED"
                        and prior.get("retryable") is True
                        and prior.get("input_sent") is False))

        def finish(result: dict[str, Any]) -> dict[str, Any]:
            if not persist_preflight:  # keyless start: the key is unique to this call
                if audit is None:
                    return result
                if held["record"] is None:
                    # First write settles the owned bare claim
                    # (owner-checked, P1 #6): a blind store here could
                    # clobber a newer owner's record if this call lost
                    # the claim while stalled. On failure fall through
                    # to the lost-ownership answers below, which return
                    # a truthful prior instead of overwriting it.
                    if audit.store_idempotent_result(cache_key, record(result),
                                                     owner_id=generation):
                        held["record"] = record(result)
                        return result
                else:
                    # CAS, never unconditional store: at the deadline the
                    # late-dispatch updater races this write, and a blind
                    # store clobbered its truthful receipt with UNCERTAIN
                    # (check-then-store was still a race). Every write
                    # swaps from the record this call holds, and a lost
                    # swap re-reads: a truthful prior wins, an eligible
                    # prior is retried from (bounded).
                    for _attempt in range(8):
                        try:
                            swapped = audit.reclaim_idempotent_result(
                                cache_key, held["record"], record(result))
                        except Exception:  # noqa: BLE001
                            swapped = False
                        if swapped:
                            held["record"] = record(result)
                            return result
                        try:
                            saved = audit.get_idempotent_result(cache_key)
                        except Exception:  # noqa: BLE001
                            return result
                        if not saved or saved.get("request_digest") != digest:
                            return result
                        prior = saved.get("result") or {}
                        stronger = (result.get("status") == "TASK_STARTED"
                                    and prior.get("status") == "TASK_DISPATCHED")
                        if truthful_prior(prior) and not stronger:
                            held["record"] = saved
                            return prior
                        if (prior.get("status") == "TASK_SUBMIT_UNCERTAIN"
                                or prior.get("phase") == "SEND" or stronger):
                            held["record"] = saved
                            continue
                        return prior or result
                    return result
            if owned_write(result):
                return result
            if send_attempted["value"]:
                # The late-dispatch updater may have won the CAS and stored
                # the truthful outcome (confirmed, or gate-prevented
                # NOT_STARTED) before this UNCERTAIN write: return it.
                try:
                    saved = audit.get_idempotent_result(cache_key)
                except Exception:  # noqa: BLE001
                    saved = None
                prior = (saved or {}).get("result") or {}
                if ((saved or {}).get("request_digest") == digest
                        and (prior.get("status") in ("TASK_DISPATCHED", "TASK_STARTED")
                             or (prior.get("status") == "FAILED"
                                 and prior.get("retryable") is True
                                 and prior.get("input_sent") is False))):
                    return prior
                # The receipt could not be stored after the send. The stored
                # record is still the SEND pending one (dispatched=False), so
                # echoing it would wrongly say nothing was sent.
                return {**base, "status": "FAILED", "error": "DIRECT_RECEIPT_UNCERTAIN",
                        "dispatched": None, "input_sent": None,
                        "observed_status": result.get("status"),
                        "observed_error": result.get("error"),
                        "next_action": ("Input may have been sent but its receipt could not be "
                                        "stored. Inspect the target; do not resend.")}
            return current_receipt()

        # PERSIST BEFORE PROBE. The key is claimed and a PREFLIGHT record is
        # durable before any status read, so a probe that times out leaves a
        # recoverable, inspectable "nothing was sent" receipt instead of no
        # trace at all (the live HP failures had no row anywhere).
        # A keyless start cannot be retried, so it gets no pre-probe row.
        persist_preflight = audit is not None and request_key is not None
        if persist_preflight:
            def decide(state: str, saved: dict[str, Any] | None, now: float,
                       age: float | None) -> dict[str, Any] | None:
                """Runs under the claim's write lock: what to write, if anything."""
                fresh = record({**pending, "phase": "PREFLIGHT", "input_sent": False,
                                "preflight_started_at": now, "generation": generation})
                if state == "ABSENT":
                    return fresh
                if state != "RESULT" or saved.get("request_digest") != digest:
                    return None
                prior = saved.get("result") or {}
                # Only a PREFLIGHT that sent nothing is ever re-run; SEND and
                # completed receipts are final for this entry point.
                if prior.get("phase") != "PREFLIGHT" or prior.get("input_sent") is not False:
                    return None
                if prior.get("retryable") is True:
                    return fresh
                try:
                    started = float(prior.get("preflight_started_at") or 0)
                except (TypeError, ValueError):
                    return None
                stale = (prior.get("error") == "DIRECT_DISPATCH_IN_PROGRESS"
                         and now - started > DIRECT_START_PREFLIGHT_STALE_SECONDS)
                return fresh if stale else None

            try:
                claim = audit.claim_idempotent_record(cache_key, decide)
            except Exception:  # noqa: BLE001 -- lock, write or commit failure
                return {**uncertain("DIRECT_START_CLAIM_UNCERTAIN"), "input_sent": False}
            if claim["committed"] is not None:
                held["record"] = claim["committed"]  # owned only now, after commit
            elif claim["state"] == "NULL":
                age = claim["age"]
                # A bare NULL claim records no outcome: an older writer may
                # already have sent, so dispatch is unknown, never False.
                if age is not None and 0 <= age <= DIRECT_START_LEGACY_NULL_FRESH_SECONDS:
                    # claimed by a concurrent call that has not stored yet
                    return {**pending, "dispatched": None, "input_sent": None}
                return {**base, "status": "FAILED", "error": "DIRECT_START_LEGACY_CLAIM_HOLD",
                        "dispatched": None,
                        "prior_dispatch": "UNKNOWN", "operator_gate": "verified legacy recovery",
                        "next_action": ("An older writer claimed this key and recorded no "
                                        "outcome, so whether it sent is unknown. An operator "
                                        "must verify it before any retry; do not resend with "
                                        "a new key.")}
            else:
                saved = claim["saved"] or {}
                if saved.get("request_digest") != digest:
                    return {"status": "FAILED", "error": "IDEMPOTENCY_CONFLICT"}
                prior = saved.get("result") or {}
                if prior.get("status") == DIRECT_START_DELEGATED:
                    return None  # first call decided: not Codex, legacy path owns it
                return prior

        status_target, hint_owner = self._direct_owner_hint(target)
        deadline = self.monotonic() + float(timeout)
        # The pre-send probe may retry inside the request, but leaves a reserve
        # for the post-send RUNNING confirmation.
        preflight_deadline = deadline - min(DIRECT_START_PREFLIGHT_SECONDS, float(timeout) / 2)
        owner = object()
        probe = {"attempts": 0, "started": self.monotonic()}

        def observe(until: float, *, retry: bool = False,
                    probe_target: str | None = None) -> dict[str, Any]:
            probe_target = probe_target or status_target
            while True:
                budget = min(max(0.0, until - self.monotonic()), DIRECT_START_PREFLIGHT_SECONDS)
                probe["attempts"] += 1
                result = self._bounded_read(
                    ("direct-start", probe_target),
                    lambda budget=budget: self._status(probe_target, timeout_seconds=budget),
                    budget, owner=owner)
                if (not retry or result.get("error") not in DIRECT_START_TRANSIENT_ERRORS
                        or until - self.monotonic() <= 0.05):
                    return result
                self.sleep(min(.25, max(0.0, until - self.monotonic())))

        def preflight_view(error: str | None) -> dict[str, Any]:
            return {"attempts": probe["attempts"], "error": error,
                    "elapsed_ms": int(1000 * max(0.0, self.monotonic() - probe["started"]))}

        try:
            before = observe(max(preflight_deadline, self.monotonic() + 0.001), retry=True)
        except Exception:
            before = {"error": "DIRECT_STATUS_UNAVAILABLE"}
        if hint_owner is not None and (before.get("error")
                                       or not self._owner_identity_matches(hint_owner, before)):
            # The hint is never authority: a hinted probe that errors or
            # whose live instance is not the recorded instance must not
            # decide routing (that is how a stale ACTIVE row sent input
            # to the wrong session, bypassing AMBIGUOUS_SESSION). Fall
            # back to bare-name resolution, ambiguity check included,
            # inside the same preflight budget.
            status_target, hint_owner = target, None
            try:
                before = observe(max(preflight_deadline, self.monotonic() + 0.001),
                                 retry=True, probe_target=target)
            except Exception:
                before = {"error": "DIRECT_STATUS_UNAVAILABLE"}
        if before.get("error"):
            failed = {**base, "status": "FAILED", "error": before["error"], "dispatched": False,
                      "input_sent": False, "retryable": True, "phase": "PREFLIGHT",
                      "preflight": preflight_view(before["error"]),
                      "next_action": "Nothing was sent. Retry with the same idempotency key."}
            return finish(failed) if persist_preflight else failed
        if before.get("agent_type") != "codex":
            if persist_preflight and not owned_write({"status": DIRECT_START_DELEGATED}):
                return current_receipt()  # a newer owner decides; never delegate twice
            return None
        if audit is None:
            return {**base, "status": "FAILED", "error": "DIRECT_AUDIT_UNAVAILABLE"}
        base = {**base, "preflight": preflight_view(None)}
        pending = {**base, "status": "FAILED", "error": "DIRECT_DISPATCH_IN_PROGRESS", "phase": "SEND",
                   "next_action": "Inspect this request; do not resend with a new key."}
        if persist_preflight:
            pending = {**pending, "generation": generation}
            # PREFLIGHT -> SEND is a compare-and-swap from THIS call's own
            # PREFLIGHT record (generation included): if a stalled call was
            # reclaimed as stale in the meantime, exactly one may go on to send.
            if not owned_write(pending):
                return current_receipt()
        elif not audit.claim_idempotency_key(cache_key, owner_id=generation):
            saved = audit.get_idempotent_result(cache_key)
            if saved is not None and saved.get("request_digest") != digest:
                return {**base, "status": "FAILED", "error": "IDEMPOTENCY_CONFLICT"}
            return saved["result"] if saved else pending
        else:
            finish(pending)
        try:
            legacy_lookup = self.handlers.get("legacy_task_by_request_key")
            legacy = legacy_lookup(key) if legacy_lookup is not None else None
            if legacy:
                return finish({**base, "status": "FAILED", "error": "EXISTING_QUEUE_TASK",
                               "task_id": legacy["id"], "task_state": legacy["status"],
                               "next_action": "Inspect the existing queue task; no automatic migration or resend."})
            if (before.get("state") != "IDLE" or before.get("input_required")
                    or before.get("exists") is False or before.get("allowed") is False):
                return finish({**base, "status": "FAILED", "error": "DIRECT_TARGET_NOT_IDLE",
                               "task_state": before.get("state", "UNKNOWN")})
            if hint_owner is not None and not self._owner_hint_still_valid(target, hint_owner):
                # Ownership changed between probe and typing (new instance,
                # second ACTIVE owner, freshness expired): nothing was
                # sent, so a same-key retry re-resolves from scratch.
                return finish({**base, "status": "FAILED", "error": "OWNER_HINT_STALE",
                               "dispatched": False, "input_sent": False,
                               "retryable": True, "phase": "PREFLIGHT",
                               "dispatch_state": "NOT_STARTED", "task_state": "NOT_STARTED",
                               "next_action": "Nothing was sent. Retry with the same idempotency key."})
            disk_reason = self._first_dispatch_disk_reason(status_target, before)
            if disk_reason is not None:
                # Nothing was sent: same truthful, reclaimable PREFLIGHT
                # receipt as OWNER_HINT_STALE above, so freeing disk and
                # retrying with the same key re-runs instead of replaying
                # a stale block forever.
                return finish({**base, "status": "FAILED",
                               "error": "DISK_CAPACITY_BLOCKED",
                               "reason": disk_reason,
                               "dispatched": False, "input_sent": False,
                               "retryable": True, "phase": "PREFLIGHT",
                               "dispatch_state": "NOT_STARTED",
                               "task_state": "NOT_STARTED",
                               "next_action": ("Free disk space on the target node "
                                               "(or wait for capacity), then retry "
                                               "with the same idempotency key.")})
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                # Nothing was attempted, so this receipt must be reclaimable
                # by a same-key retry exactly like a preflight error:
                # phase PREFLIGHT + retryable + input_sent False is what
                # decide() accepts. Without it the retry the next_action
                # promises would return this FAILED receipt forever.
                return finish({**base, "status": "FAILED",
                               "error": "DIRECT_START_DEADLINE_EXCEEDED",
                               "dispatched": False, "input_sent": False,
                               "retryable": True, "phase": "PREFLIGHT",
                               "dispatch_state": "NOT_STARTED", "task_state": "NOT_STARTED",
                               "next_action": "Nothing was sent. Retry with the same idempotency key."})
            send_attempted["value"] = True
            dispatch_base = dict(base)

            def late_update(sent_late: dict[str, Any]) -> None:
                """Truthfully replace the UNCERTAIN receipt when the bounded
                dispatch lands after the caller deadline. CAS from the exact
                stored record, only over this request's SEND-pending or
                TASK_SUBMIT_UNCERTAIN receipt; anything else is left alone.
                Only outcomes that prove what happened update the receipt:
                SUBMIT_CONFIRMED, the deadline gate's NOT_STARTED (nothing
                typed), and IDLE_GUARD_UNSUPPORTED (nothing reached the
                pane). Every other late result keeps UNCERTAIN."""
                if sent_late.get("_dispatch_state") == "NOT_STARTED":
                    updated = {**dispatch_base, "status": "FAILED",
                               "error": sent_late.get("error"),
                               "dispatched": False, "input_sent": False,
                               "retryable": True, "phase": "PREFLIGHT",
                               "dispatch_state": "NOT_STARTED",
                               "task_state": "NOT_STARTED",
                               "late_dispatch_gate": True,
                               "next_action": "Nothing was sent. Retry with the same idempotency key."}
                elif sent_late.get("status") == "SUBMIT_CONFIRMED":
                    updated = {**dispatch_base, "status": "TASK_DISPATCHED",
                               "error": "EXECUTION_UNVERIFIED",
                               "task_state": "START_UNVERIFIED",
                               "execution_state": "UNVERIFIED",
                               "dispatched": True, "input_sent": True,
                               "delivery_state": "SUBMIT_CONFIRMED",
                               "dispatch_state": "CONFIRMED",
                               "send": sent_late,
                               "submission_id": sent_late.get("submission_id"),
                               "late_dispatch_confirmed": True,
                               "next_action": ("Inspect the confirmed submission; execution is "
                                               "unverified. Do not resend.")}
                elif sent_late.get("reason") == "IDLE_GUARD_UNSUPPORTED":
                    updated = {**dispatch_base, "status": "FAILED",
                               "error": "IDLE_GUARD_UNSUPPORTED",
                               "dispatched": False, "input_sent": False,
                               "send": sent_late,
                               "submission_id": sent_late.get("submission_id"),
                               "next_action": ("Do not retry start on this node: the node agent "
                                               "lacks the idle-guarded route. Upgrade the node agent, "
                                               "or use action=supervise for a durable task_id.")}
                else:
                    return
                # Bounded CAS retry: at the deadline the caller's own
                # UNCERTAIN write races this update -- a one-shot swap
                # from the SEND-pending record lost that race and left
                # TASK_SUBMIT_UNCERTAIN standing forever even though the
                # outcome was proven. Re-read and swap again from the
                # fresh record while it is still this request's SEND /
                # UNCERTAIN receipt; a truthful receipt already stored
                # (by either writer) ends the loop.
                for _attempt in range(8):
                    try:
                        saved = audit.get_idempotent_result(cache_key)
                    except Exception:  # noqa: BLE001 -- leave UNCERTAIN standing
                        return
                    if not saved or saved.get("request_digest") != digest:
                        return
                    prior = saved.get("result") or {}
                    if truthful_prior(prior):
                        return
                    if not (prior.get("status") == "TASK_SUBMIT_UNCERTAIN"
                            or prior.get("phase") == "SEND"):
                        return
                    try:
                        if audit.reclaim_idempotent_result(
                                cache_key, saved, record(updated)):
                            return
                    except Exception:  # noqa: BLE001 -- retry bounded, then leave UNCERTAIN
                        continue

            sent = self._bounded_dispatch(
                cache_key,
                lambda: self.send_task(status_target, text, timeout=remaining,
                                       idempotency_key=cache_key + ":send",
                                       require_idle=True),
                remaining, target=status_target, deadline=deadline,
                on_late_result=late_update)
            dispatch_state = sent.get("_dispatch_state")
            if dispatch_state in ("AMBIGUOUS", "IN_PROGRESS"):
                # The guarded send may or may not have reached the pane.
                # Never assert dispatched or not, and never auto-replay.
                return finish({**base, "status": "TASK_SUBMIT_UNCERTAIN",
                               "error": sent.get("error", "DIRECT_SUBMIT_UNCERTAIN"),
                               "dispatch_state": "AMBIGUOUS", "dispatched": None,
                               "input_sent": None,
                               "delivery_state": "SUBMIT_UNKNOWN",
                               "task_state": "SUBMIT_UNVERIFIED",
                               "next_action": "Inspect the durable guarded-send receipt; do not retry or retype."})
            if dispatch_state == "TARGET_FENCED":
                # Another dispatch to this target is still in flight (its
                # caller may already hold TASK_SUBMIT_UNCERTAIN). This call
                # attempted nothing: truthful, reclaimable, never typed
                # concurrently with or after the fenced dispatch.
                return finish({**base, "status": "FAILED", "error": sent.get("error"),
                               "dispatched": False, "input_sent": False,
                               "retryable": True, "phase": "PREFLIGHT",
                               "dispatch_state": "NOT_STARTED", "task_state": "NOT_STARTED",
                               "next_action": ("A dispatch to this target is still in flight. "
                                               "Inspect the target, then retry with the same "
                                               "idempotency key.")})
            if dispatch_state == "NOT_STARTED":
                # Same reclaimable-receipt contract as the deadline branch
                # above: the dispatch never started, so a same-key retry
                # must be able to re-run (decide() requires these fields).
                return finish({**base, "status": "FAILED", "error": sent.get("error"),
                               "dispatched": False, "input_sent": False,
                               "retryable": True, "phase": "PREFLIGHT",
                               "dispatch_state": "NOT_STARTED", "task_state": "NOT_STARTED",
                               "next_action": "Nothing was sent. Retry with the same idempotency key."})
            base = {**base, "send": sent, "submission_id": sent.get("submission_id")}
            if sent.get("reason") == "IDLE_GUARD_UNSUPPORTED":
                # Nothing reached the pane. Name the capability gap and the
                # durable alternative instead of a generic failure (issue #118).
                return finish({**base, "status": "FAILED", "error": "IDLE_GUARD_UNSUPPORTED",
                               "next_action": ("Do not retry start on this node: the node agent "
                                               "lacks the idle-guarded route. Upgrade the node agent, "
                                               "or use action=supervise for a durable task_id.")})
            if sent.get("status") != "SUBMIT_CONFIRMED":
                return finish({**base, "status": "FAILED", "error": "DIRECT_SUBMIT_NOT_ACCEPTED",
                               "next_action": "Inspect submission evidence; do not retype the prompt."})
            # Submission is confirmed from here on: dispatched is True even
            # if RUNNING is never observed inside the deadline.
            base = {**base, "dispatched": True, "input_sent": True,
                    "delivery_state": "SUBMIT_CONFIRMED",
                    "dispatch_state": "CONFIRMED", "task_state": "START_UNVERIFIED",
                    "execution_state": "UNVERIFIED"}
            state = "UNKNOWN"
            while self.monotonic() < deadline:
                after = observe(deadline)
                state = after.get("state", "UNKNOWN")
                if after.get("error") or after.get("input_required") or state == "WAITING_INPUT":
                    break
                if state == "RUNNING" and after.get("exists") is not False and after.get("allowed") is not False:
                    return finish({**base, "status": "TASK_STARTED", "task_state": "RUNNING",
                                   "execution_state": "RUNNING_VERIFIED",
                                   "dispatched": True, "next_action": "none"})
                self.sleep(min(.25, max(0.0, deadline - self.monotonic())))
            return finish({**base, "status": "TASK_DISPATCHED", "error": "EXECUTION_UNVERIFIED",
                           "task_state": "START_UNVERIFIED", "verification_state": state,
                           "next_action": "Inspect the confirmed submission; execution is unverified. Do not resend."})
        except Exception:
            if base.get("dispatched") is True:
                return finish({**base, "status": "TASK_DISPATCHED", "error": "EXECUTION_UNVERIFIED",
                               "task_state": "START_UNVERIFIED", "execution_state": "UNVERIFIED",
                               "next_action": "Inspect the confirmed submission; execution is unverified. Do not resend."})
            return finish({**base, "status": "FAILED", "error": "DIRECT_DISPATCH_UNCERTAIN",
                           "next_action": "Inspect the durable submission; do not resend."})

    def _start_turn(self, target: str, text: str, *, title: str | None,
                    priority: int, metadata: dict[str, Any] | None,
                    request_key: str | None) -> dict[str, Any]:
        """`action="start"` -- the ONE call a normal request needs.

        Persist first, dispatch second, hand back a durable id, and leave
        the rest to the server. Concretely:

          1. enqueue_task, the existing durable, restart-safe, request_key-
             deduplicated path -- so the prompt is recorded BEFORE anything
             is sent and survives a crash between these steps;
          2. drive the lane through its start sequence here, bounded by
             MAX_START_TICKS, because QueueEngine.tick makes one transition
             per call and a client should never have to spend one MCP call
             per transition (that is this task's whole point);
          3. hand the task to the server-side follower so it keeps
             advancing after this call returns.

        The receipt says `poll: False` and `next_action: "none"` explicitly.
        A caller that has a task_id and a server that is still working has
        nothing to learn by asking again -- `task_status` is for when the
        USER asks to check, not for a loop.

        Every step reuses an injected handler, so authorization, allowed-cwd,
        protected-session and idempotency rules are the same ones the
        standalone tools enforce; nothing about them is re-decided here.
        """
        enqueue = self.handlers.get("enqueue_task")
        if enqueue is None:
            return {"status": "FAILED", "error": "ACTION_UNAVAILABLE", "action": "start",
                    "detail": "start is not wired on this server"}
        durable_metadata = {**(metadata or {}), "fast_agent_mode": True}
        repo_context = self._repo_context_for_target(target)
        if repo_context is not None:
            durable_metadata.setdefault("repo_context", repo_context)
        accepted = enqueue(target, text, title=title, priority=priority,
                           metadata=durable_metadata, request_key=request_key)
        if not isinstance(accepted, dict) or accepted.get("error") or not accepted.get("task_id"):
            return {"status": "FAILED", "action": "start", "result": accepted}
        task_id = accepted["task_id"]

        checkpoint_handler = self.handlers.get("task_checkpoint")
        if checkpoint_handler is not None:
            try:
                checkpoint_handler(task_id, {
                    "task_id": task_id, "goal": text, "findings": [], "files_read": [],
                    "changed_files": [], "tests": [], "failures": [],
                    "next_action": "inspect the repository and reproduce the requested behavior",
                    "repo": ({key: repo_context[key] for key in ("path", "branch", "commit")
                              if repo_context.get(key) is not None} if repo_context else {}),
                })
            except Exception:  # noqa: BLE001 -- task enqueue remains durable if advisory checkpoint fails
                pass

        ticks, task_state, blocked_reason = self._drive_start(target, task_id)
        follow = self._follow(target, task_id, task_state)
        dispatched = task_state in START_UNDERWAY_STATUSES
        return {
            "status": "TASK_STARTED" if dispatched else "TASK_ACCEPTED",
            "action": "start", "task_id": task_id, "session": target,
            "task_state": task_state, "dispatched": dispatched,
            "queue_position": accepted.get("queue_position"),
            "deduplicated": bool(accepted.get("deduplicated")),
            "request_key": accepted.get("request_key"),
            "dispatch_ticks": ticks,
            "server_side_progress": follow,
            "repo_context_cached": repo_context is not None,
            **self._start_next_step(task_state, blocked_reason),
        }

    def _repo_context_for_target(self, target: str) -> dict[str, Any] | None:
        """Inspect only a repository on this process's own node."""
        local_node = getattr(self.controller, "local_node_id", None)
        status_reader = getattr(self.controller, "terminal_status", None)
        if not local_node or status_reader is None:
            return None
        try:
            status = status_reader(target)
            if (not isinstance(status, dict) or status.get("error")
                    or status.get("node_id") != local_node or not status.get("cwd")):
                return None
            from pathlib import Path
            if not Path(status["cwd"]).is_dir():
                return None
            return self._repo_context_cache.get(status["cwd"])
        except Exception:  # noqa: BLE001 -- advisory context must not block durable enqueue
            return None

    @staticmethod
    def _start_next_step(task_state: str, blocked_reason: str | None) -> dict[str, Any]:
        """The anti-polling contract, stated in the receipt itself rather than
        only in the tool description -- and stated HONESTLY.

        `poll: False` is right in every case here (asking again changes
        nothing), but "do not watch this" must never be mistaken for "this is
        fine". A task the coordinator gate refused is stopped until a person
        decides something, and a receipt that reads "work is started and
        tracked server-side" over that outcome is how an orchestrator silently
        drops a task -- observed live on hp-linux before this was split out.
        """
        if task_state in START_NEEDS_HUMAN_STATUSES:
            return {
                "poll": False,
                "needs_human": True,
                "next_action": "resolve",
                "blocked_reason": blocked_reason,
                "guidance": (
                    f"this task is NOT running: it is {task_state}"
                    + (f" -- {blocked_reason}" if blocked_reason else "")
                    + ". Polling will not change that. Tell the user and resolve the blocker "
                      "(the coordinator gate, a paused lane, or a failed attempt); do not "
                      "re-send the prompt, the task is already durably queued under this task_id"),
            }
        if task_state in START_SERVER_PENDING_STATUSES:
            return {
                "poll": False,
                "needs_human": False,
                "next_action": "none",
                "guidance": ("the target was not reachable yet, so the server will retry this "
                             "task itself under this task_id -- do not poll and do not re-send"),
            }
        if task_state not in START_UNDERWAY_STATUSES:
            return {
                "poll": False, "needs_human": False, "next_action": "none",
                "guidance": ("task is durably queued under this task_id; execution has not yet "
                             "been confirmed. Progress is tracked server-side -- do not poll "
                             "or re-send; use action=task only if the user asks to check"),
            }
        return {
            "poll": False,
            "needs_human": False,
            "next_action": "none",
            "guidance": ("work is started and tracked server-side under this task_id -- do not "
                         "call wait/resume/inspect to watch it; use action=task with this "
                         "task_id only if the user explicitly asks to check"),
        }

    def _drive_start(self, target: str, task_id: str) -> tuple[int, str, str | None]:
        """Tick the lane until this task is under way or has stopped.

        Bounded by MAX_START_TICKS -- a bound on how long the CALLER waits,
        never on the task, which the follower carries from here. Stops at the
        FIRST settled state rather than spending the rest of the budget: a
        lane the coordinator just paused will answer PAUSED to every further
        tick, and five more of those cost the caller latency to learn nothing
        (observed live: dispatch_ticks=6 against an already-paused lane).
        """
        tick = self.handlers.get("dispatch_tick")
        state, reason = self._task_snapshot(task_id)
        if tick is None:
            return 0, state, reason
        ticks = 0
        deadline = time.monotonic() + START_WAIT_BUDGET_SECONDS
        for _ in range(MAX_START_TICKS):
            if state in START_SETTLED_STATUSES:
                break
            if time.monotonic() >= deadline:
                # Out of the caller's budget. The task keeps advancing --
                # the follower owns it from here -- so this returns
                # TASK_ACCEPTED rather than TASK_STARTED and says nothing
                # untrue about where the work got to.
                break
            try:
                tick(target)
            except Exception:  # noqa: BLE001 -- the task is durable; report its real state
                break
            ticks += 1
            state, reason = self._task_snapshot(task_id)
        return ticks, state, reason

    def _task_snapshot(self, task_id: str) -> tuple[str, str | None]:
        """This task's durable status and, when it is stopped, WHY.

        The reason comes from the record the gate itself wrote (the
        coordinator decision, or the task's last error) -- never invented
        here, and never guessed from the status alone."""
        status = self.handlers.get("task_status")
        if status is None:
            return "UNKNOWN", None
        try:
            result = status(task_id)
        except Exception:  # noqa: BLE001
            return "UNKNOWN", None
        if not isinstance(result, dict):
            return "UNKNOWN", None
        task = result.get("task")
        if not isinstance(task, dict):
            return (str(result["status"]) if result.get("status") else "UNKNOWN"), None
        state = str(task.get("status") or "UNKNOWN")
        reason = None
        decision = task.get("coordinator_decision")
        if isinstance(decision, dict) and decision.get("reason"):
            reason = str(decision["reason"])
            # QueueStore intentionally maps NEEDS_REWORK back to QUEUED so the
            # background loop can re-review after the blocker is fixed.  A
            # one-call start must not synchronously repeat that unchanged
            # deterministic refusal until the sidecar times out.
            if state == "QUEUED" and str(decision.get("status") or "") == "NEEDS_REWORK":
                state = "NEEDS_REWORK"
        elif task.get("last_error"):
            reason = str(task["last_error"])
        return state, reason

    def _follow(self, target: str, task_id: str, task_state: str) -> dict[str, Any]:
        """Hand the started task to the server-side follower.

        Skipped when the task already settled inside this call -- there is
        nothing left to follow, and starting a thread to discover that would
        be the same wasted work in a different place."""
        if task_state in START_NEEDS_HUMAN_STATUSES or task_state in {"COMPLETED", "SKIPPED"}:
            # Nothing left to follow: either done, or stopped on something only
            # a person can move. Starting a thread to rediscover that would be
            # the same wasted work in a different place.
            return {"following": False, "reason": "ALREADY_SETTLED"}
        follow = self.handlers.get("follow_task")
        if follow is None:
            return {"following": False, "reason": "FOLLOWER_UNAVAILABLE"}
        try:
            result = follow(target, task_id)
        except Exception:  # noqa: BLE001 -- never fail a started task over its follower
            return {"following": False, "reason": "FOLLOWER_ERROR"}
        return result if isinstance(result, dict) else {"following": bool(result)}

    def _code_mode_turn(self, action: str, args: dict | None) -> dict[str, Any]:
        """batch / describe / workflow_*: every operation re-enters `turn`,
        so this layer adds no authorization, send or redaction path."""
        from . import code_mode
        args = args if isinstance(args, dict) else {}
        if action == "describe":
            # Same public vocabulary as INVALID_ACTION: never queue-first guidance.
            public = tuple(a for a in TURN_ACTIONS if a not in QUEUE_SUBMISSION_ACTIONS)
            aliases = {k: v for k, v in TURN_ACTION_ALIASES.items() if v not in QUEUE_SUBMISSION_ACTIONS}
            return code_mode.describe(args.get("name"), public, aliases)
        if action == "batch":
            def run(a: dict) -> dict[str, Any]:
                ops, err = code_mode.validate_ops(a.get("ops"))
                if err:
                    return {**err, "action": action}
                since = a.get("since")
                if since is not None and not isinstance(since, dict):
                    return {"status": "FAILED", "error": "INVALID_SINCE", "action": action,
                            "detail": "args.since is the `digests` object of a previous answer"}
                return code_mode.run_batch(self.turn, ops, since=since, monotonic=self.monotonic,
                                           row_delta=a.get(code_mode.ROW_DELTA_FLAG) is True)
            return code_mode.with_etag(args, self.delta_cache, run)
        if self.workflows is None and self.workflow_factory is not None:
            try:
                self.workflows = self.workflow_factory()
            except Exception:  # noqa: BLE001 -- additive feature, fail soft
                logging.getLogger(__name__).exception("code mode workflow store unavailable")
        if action == "workflow_run":
            # with_etag always strips a client-sent row-delta flag first.
            return code_mode.with_etag(args, self.delta_cache, lambda a: code_mode.workflow_turn(
                self.workflows, action, a, self.turn, monotonic=self.monotonic))
        return code_mode.workflow_turn(self.workflows, action, args, self.turn, monotonic=self.monotonic)

    def _handler_turn(self, action: str, *, target: str | None, text: str | None,
                      agent_type: str, required_tools: tuple[str, ...], working_directory: str | None,
                      initial_prompt: str | None, grant_mode: str,
                      binding: str | None, node: str, title: str | None,
                      priority: int, metadata: dict[str, Any] | None,
                      request_key: str | None, task_id: str | None,
                      task_ids: list[str] | None, url: str | None = None,
                      args: dict | None = None,
                      # Keyword-only with a default so the OTHER call site (the
                      # long_task enqueue path) needs no change. Only the list
                      # actions read it. Passing it is what makes terminal_turn's
                      # documented `compact` flag real for list_nodes/
                      # list_sessions -- before this it was silently dropped.
                      compact: bool = True,
                      path: str | None = None, content_b64: str | None = None,
                      overwrite: bool = False,
                      mode: str | None = None) -> dict[str, Any]:
        """Route one non-pane action to its injected implementation.

        Argument shaping only. Every authorization, allowed-cwd, protected-
        session, idempotency and durability rule stays in the handler -- which
        is the same function the standalone tool calls -- so routing a verb
        through `turn` can never be a weaker path than calling it directly.
        """
        if (action == "task_status" and isinstance(task_id, str)
                and task_id.strip().startswith("dt_") and self.direct_tasks is not None):
            # Issue #118: `start` returns supervised dt_ ids. The monitor
            # bridge (ProjectFlow) reads receipts back through task_status, so
            # answer them from the durable supervisor, not the legacy queue.
            result = self.direct_tasks.get(task_id.strip(), refresh=False)
            return {"status": result.get("status", "FAILED"), "action": action, "result": result}
        handler = self.handlers.get(TURN_HANDLER_ACTIONS[action])
        if handler is None:
            # An honest refusal, not a silent no-op: this deployment did not
            # wire the action (a bare CompactTerminalTools in a test, or a
            # build without the queue).
            return {"status": "FAILED", "error": "ACTION_UNAVAILABLE", "action": action,
                    "detail": f"{action} is not wired on this server"}

        if action in {"create_session", "delete_session", "enqueue_task"} and (
                not isinstance(target, str) or not target.strip()):
            return {"status": "FAILED", "error": "TARGET_REQUIRED", "action": action}
        if action in {"enqueue_task", "route_start"} and (
                not isinstance(text, str) or not text.strip()):
            return {"status": "FAILED", "error": "TEXT_REQUIRED", "action": action}
        if action == "task_checkpoint":
            if not isinstance(task_id, str) or not task_id.strip():
                return {"status": "FAILED", "error": "TASK_ID_REQUIRED", "action": action}
            if not isinstance(args, dict) or set(args) != {"checkpoint"}:
                return {"status": "FAILED", "error": "INVALID_ARGS", "action": action,
                        "allowed": ["checkpoint"]}
            try:
                result = handler(task_id.strip(), args["checkpoint"])
            except (KeyError, ValueError) as exc:
                return {"status": "FAILED", "error": "INVALID_CHECKPOINT",
                        "action": action, "detail": str(exc)[:300]}
            return {"status": "OK", "action": action, "result": result}
        if action in AGENT_ARGS:
            # Shaped from `args` plus the two conventional positionals this
            # surface already uses everywhere else: `target` is the agent or
            # skill id, `text` is the prompt. Unknown keys are refused by name
            # rather than dropped -- a typo that appears to succeed is how a
            # caller comes to believe it set something it did not.
            allowed = AGENT_ARGS[action]
            if args is not None and not isinstance(args, dict):
                return {"status": "FAILED", "error": "INVALID_ARGS", "action": action,
                        "allowed": sorted(allowed)}
            extra = dict(args or {})
            if unknown := sorted(key for key in extra if key not in allowed):
                return {"status": "FAILED", "error": "UNKNOWN_ARGS", "action": action,
                        "unknown": unknown, "allowed": sorted(allowed)}
            # `target` fills the action's FIRST required argument and `text`
            # its second. One rule instead of a chain of special cases: the
            # required list already says what each action's positionals mean,
            # so target/text cannot drift from it.
            required = AGENT_REQUIRED.get(action, ())
            if target and required and required[0] in allowed:
                extra.setdefault(required[0], target)
            elif target and not required and "session" in allowed:
                extra.setdefault("session", target)
            elif target and not required and "project_id" in allowed:
                # An action with no REQUIRED argument still has a conventional
                # positional. `project_recover` sweeps the whole fleet when
                # nothing is named and one project when something is, so a
                # bare `target` must not be silently dropped -- that would
                # turn "recover this project" into "recover everything".
                extra.setdefault("project_id", target)
            if text and len(required) > 1 and required[1] in allowed:
                extra.setdefault(required[1], text)
            elif text and "prompt" in allowed:
                extra.setdefault("prompt", text)
            elif text and "description" in allowed:
                # A project's positional text is its description.
                extra.setdefault("description", text)
            if title and "title" in allowed:
                extra.setdefault("title", title)
            if metadata and "metadata" in allowed:
                extra.setdefault("metadata", metadata)
            if request_key and "request_key" in allowed:
                extra.setdefault("request_key", request_key)
            # `task_id` is a turn-level parameter already (task_status uses
            # it), so an action that takes one reads it from there rather
            # than making the caller repeat it inside `args`. Same rule as
            # title/metadata/request_key above: forwarded only where the
            # action actually declares it.
            if task_id and "task_id" in allowed:
                extra.setdefault("task_id", task_id)
            missing = sorted(key for key in AGENT_REQUIRED.get(action, ()) if not extra.get(key))
            if missing:
                return {"status": "FAILED", "error": "MISSING_ARGS", "action": action,
                        "missing": missing}
            result = handler(**extra)
            status = "FAILED" if isinstance(result, dict) and "error" in result else "OK"
            return {"status": status, "action": action, "result": result,
                    **{key: result[key] for key in
                       ("task_id", "session", "node_id", "routing_state", "routing_outcome",
                        "routing_reason", "score", "task_state", "dispatched", "poll",
                        "agent_id", "skills", "project_id", "phase", "agent_role",
                        "pm_agent_id", "agent_selection_reason",
                        # TMCP-HARNESS-001: the few scalars a caller acts on
                        # without reading the whole report. `created` is the
                        # exactly-once answer and `resumed_to` is the proof a
                        # resume continued rather than restarted.
                        "run_id", "stage", "created", "resumed_from", "resumed_to")
                       if isinstance(result, dict) and key in result}}

        if action == "route_start":
            # No target: that is the point. `target`, when a caller does pass
            # one, is forwarded and honoured as hard affinity by the router --
            # never re-decided here.
            result = handler(text, title=title, priority=priority, metadata=metadata,
                             request_key=request_key, target=target)
            status = result.get("status", "OK") if isinstance(result, dict) else "OK"
            return {"status": status, "action": action, "result": result,
                    **{key: result[key] for key in
                       ("task_id", "session", "node_id", "routing_state", "routing_outcome",
                        "routing_reason", "score", "task_state", "dispatched", "poll")
                       if isinstance(result, dict) and key in result}}
        if action in ("queue_resume", "queue_run_once") and (not isinstance(target, str) or not target.strip()):
            return {"status": "FAILED", "error": "TARGET_REQUIRED", "action": action}
        if action == "task_status" and (not isinstance(task_id, str) or not task_id.strip()):
            return {"status": "FAILED", "error": "TASK_ID_REQUIRED", "action": action}
        if action == "task_batch_status" and not isinstance(task_ids, list):
            return {"status": "FAILED", "error": "TASK_IDS_REQUIRED", "action": action}
        if action.startswith("browser_"):
            allowed = BROWSER_ARGS[action]
            if args is not None and not isinstance(args, dict):
                return {"status": "FAILED", "error": "INVALID_ARGS", "action": action,
                        "allowed": sorted(allowed)}
            extra = dict(args or {})
            if unknown := sorted(key for key in extra if key not in allowed):
                return {"status": "FAILED", "error": "UNKNOWN_ARGS", "action": action,
                        "unknown": unknown, "allowed": sorted(allowed)}
            if action in {"browser_verify", "browser_screenshot"}:
                extra.setdefault("url", url if url is not None else target)
            elif action == "browser_run_task":
                extra.setdefault("task", text)
                if url is not None or target is not None:
                    extra.setdefault("url", url if url is not None else target)
            result = handler(**extra)
            status = result.get("status", "OK") if isinstance(result, dict) else "OK"
            if isinstance(result, dict) and "error" in result:
                status = "FAILED"
            return {"status": status, "action": action, "result": result}

        if action == "delete_session" and args is not None:
            if (not isinstance(args, dict) or set(args) - {"confirm", "confirm_token"}
                    or type(args.get("confirm", False)) is not bool
                    or not isinstance(args.get("confirm_token", ""), str)):
                return {"status": "FAILED", "error": "INVALID_ARGUMENT", "action": action,
                        "detail": "delete args may contain only boolean confirm and string confirm_token"}

        calls: dict[str, Callable[[], Any]] = {
            # Not routed through `args`: the payload is large and the path is
            # security-relevant, so both are first-class arguments that the
            # schema documents rather than free-form keys in a dict.
            # node defaults to "auto" on terminal_turn (it means auto-PLACEMENT
            # for create_session), but a file has no sensible auto placement --
            # it is written so something on a specific machine can read it. Map
            # it to None so the controller resolves the LOCAL node instead of
            # looking up a node literally named "auto" and returning
            # NODE_NOT_FOUND.
            "put_file": lambda: handler(path or "", content_b64 or "",
                                        overwrite=overwrite, mode=mode,
                                        node=(None if node in (None, "auto") else node)),
            "list_sessions": lambda: _project_sessions(handler(), compact),
            "list_nodes": lambda: _project_nodes(handler(), compact),
            "create_session": lambda: handler(
                target.strip(), agent_type=agent_type, working_directory=working_directory,
                initial_prompt=initial_prompt, grant_mode=grant_mode, binding=binding,
                node=node, **({"required_tools": required_tools} if required_tools else {})),
            "delete_session": lambda: handler(target.strip(), **{
                key: args[key] for key in ("confirm", "confirm_token") if args and key in args}),
            "enqueue_task": lambda: handler(
                target.strip(), text, title=title, priority=priority,
                metadata=metadata, request_key=request_key),
            "queue_resume": lambda: handler(target.strip()),
            "queue_run_once": lambda: handler(target.strip()),
            "task_status": lambda: handler(task_id.strip()),
            "task_batch_status": lambda: handler(task_ids),
        }
        result = calls[action]()
        failed = isinstance(result, dict) and ("error" in result or result.get("status") == "FAILED")
        response = {"status": "FAILED" if failed else "OK", "action": action, "result": result}
        if action == "create_session" and not failed and self.task_labels is not None \
                and title_from(title, metadata):
            # The handler already labeled from initial_prompt (or cleared a
            # stale label); an explicit title is the better label.
            node_id, name = self._label_session(target, result)
            name = (result.get("session") or result.get("name") or name) if isinstance(result, dict) else name
            try:
                label = self.task_labels.on_create(node_id=node_id, session=name,
                                                   initial_prompt=initial_prompt,
                                                   title=title_from(title, metadata))
            except Exception:  # noqa: BLE001
                label = None
            self._with_label(response, label)
        return response


def _valid_autonomy_arg(value: Any) -> bool:
    """Opt-in shape only; the scope itself is validated by the supervisor."""
    if isinstance(value, bool):
        return True
    return (isinstance(value, list) and 0 < len(value) <= 12
            and all(isinstance(item, str) and 0 < len(item) <= 40 for item in value))


def make_autonomy_engine(direct_store: Any, *, env: dict | None = None) -> Any:
    """Autonomy VNext engine, or None. OFF unless TERMINAL_MCP_AUTONOMY=1.

    Rollout gate: this code ships dark. With the switch off no task can enroll
    (start(autonomy=...) answers AUTONOMY_NOT_ENABLED) and every task takes the
    pre-VNext path. CI waits (ci:owner/repo@sha) are answered read-only by
    the host's `gh` for repositories in TERMINAL_MCP_CI_REPOS only; without
    that allowlist a TMCP-WAITING on ci:... is rejected (NO_CI_RESOLVER).
    """
    env = os.environ if env is None else env
    if str(env.get("TERMINAL_MCP_AUTONOMY", "")).strip() != "1":
        return None
    from .autonomy import AutonomyStore
    from .autonomy_engine import AutonomyEngine
    from .muse_queue import MuseTaskStore
    from .ci_resolver import make_ci_resolver
    muse = MuseTaskStore()
    return AutonomyEngine(AutonomyStore(), task_lookup=direct_store.get,
                          muse_submit=muse.submit, muse_get=muse.get,
                          ci_resolver=make_ci_resolver(env))


def make_direct_task_supervisor(tools: "CompactTerminalTools", store: Any, *,
                                accept_wait_seconds: float = 6.0, clock: Any = None,
                                sleep: Any = None, admit: Any = None,
                                repo_probe: Any = None, autonomy: Any = None) -> Any:
    """Production wiring for DirectTaskSupervisor (one place, also used by tests).

    Every dispatch and observation goes through `tools`' own guarded, bounded
    send/status/tail, so authorization is re-checked on every call.
    `send_guarded` is the atomic node-side idle guard (issue #118).
    """
    from .direct_task import DirectTaskSupervisor

    extra: dict[str, Any] = {}
    if clock is not None:
        extra["clock"] = clock
    if sleep is not None:
        extra["sleep"] = sleep
    if admit is not None:
        extra["admit"] = admit
    if repo_probe is not None:
        extra["repo_probe"] = repo_probe
    if autonomy is not None:
        extra["autonomy"] = autonomy
    return DirectTaskSupervisor(
        store,
        send=lambda target, text, key: tools.send_task(target, text, idempotency_key=key),
        # First supervised dispatch into an existing idle session is
        # disk-gated here, in the single production wiring, so no caller
        # constructing the supervisor this way can bypass it.
        admit_first_dispatch=tools._first_dispatch_disk_reason,
        send_guarded=lambda target, text, key: tools.send_task(
            target, text, idempotency_key=key, require_idle=True),
        status=lambda target: tools._bounded_read(
            ("direct-task-status", target),
            lambda: tools._status(target, timeout_seconds=8), 10),
        tail=lambda target, lines: tools._bounded_read(
            ("direct-task-tail", target, lines),
            lambda: tools._tail(target, lines), 10),
        # Stuck-composer recovery: the guarded activate-only send (empty
        # text + Enter) submits the composer's OWN content and refuses on
        # an empty composer -- it can never retype or duplicate a prompt.
        activate=lambda target, key: tools.send_task(target, "", idempotency_key=key),
        accept_wait_seconds=accept_wait_seconds,
        **extra,
    )
