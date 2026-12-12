"""Recovery admission for supervised direct tasks (policy 1.6.0, G1.2).

`make_recovery_admitter` returns the `admit` callable DirectTaskSupervisor
uses to re-admit a FAILED task that never sent input. It goes only through
the controller's own `terminal_create_session` admission (capacity,
allowed-cwd, protected-name and permission rules stay there) and fails
closed whenever a fact it needs is not proven:

* context: the ORIGINAL target's observed cwd and agent (pinned by the
  supervisor at first observation); unknown or ambiguous -> PENDING;
* same node only: another node's filesystem is a different context;
* permission: the recovery name must already be input-authorized by the
  static policy (grant_mode stays "none"; nothing is granted), checked
  BEFORE anything is created;
* identity: success requires the controller-recorded ownership instance and
  generation; a name collision is never treated as ownership;
* readiness is NOT decided here: the successor task itself sends nothing
  until the expected agent is observed idle at its composer.

`admit.verify(evidence)` re-checks a recorded identity against the
controller's current ownership row (crash/resume path).
"""
from __future__ import annotations

from typing import Any, Callable

from .direct_task import repo_snapshot

RECOVERY_SESSION_PREFIX = "recover-"
_USABLE_STATES = {"READY", "CREATED"}
_LIVE_OWNERSHIP = {"ACTIVE"}


def recovery_session_name(task_id: str) -> str:
    return RECOVERY_SESSION_PREFIX + task_id.removeprefix("dt_")


def make_recovery_admitter(create_session: Callable[..., dict[str, Any]], *,
                           ownership: Callable[[str, str], Any] | None = None,
                           input_allowed: Callable[[str], bool] | None = None,
                           repo_probe: Callable[[str, str], dict | None] | None = None
                           ) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def pending(reason: str, **extra: Any) -> dict[str, Any]:
        return {"status": "PENDING", "reason": reason, **extra}

    def admit(task: dict[str, Any]) -> dict[str, Any]:
        if task.get("dispatches") or task.get("input_sent_at") is not None:
            return {"status": "REFUSED", "reason": "UNCERTAIN_EFFECT: input may have been sent"}
        context = task.get("recovery_context") or {}
        if context.get("ambiguous"):
            return pending(f"CONTEXT_AMBIGUOUS: original target changed {context['ambiguous']}")
        cwd = context.get("cwd")
        if not cwd:
            return pending("CONTEXT_UNKNOWN: the original target's working directory was never "
                           "observed; a default directory could change what the task edits")
        agent = task.get("agent") or context.get("agent")
        if agent not in ("claude", "codex") or (context.get("agent") and context["agent"] != agent):
            return pending("AGENT_TYPE_UNKNOWN: the original agent was not observed consistently")
        node = context.get("node") or (task.get("target") or "").rpartition("/")[0] or None
        if not node:
            return pending("NODE_UNKNOWN: the original node is not recorded")
        if ownership is None:
            return pending("IDENTITY_SOURCE_UNAVAILABLE: no controller ownership registry")
        pinned = context.get("repo")
        if not pinned:
            return pending("CONTEXT_UNVERIFIED: no repository snapshot was pinned for the "
                           "original target; the path alone does not prove the code context")
        current = repo_snapshot(repo_probe(node, cwd) if repo_probe else None)
        if current is None:
            return pending("CONTEXT_UNVERIFIED: the node could not prove the directory/repository now")
        if pinned.get("repo_valid") is not True or current.get("repo_valid") is not True:
            return pending("CONTEXT_UNVERIFIED: the directory is not a git worktree, so its "
                           "content cannot be proven unchanged")
        if not (pinned.get("clean") is True and current.get("clean") is True):
            return pending("CONTEXT_DIRTY_UNPROVEN: uncommitted changes in the worktree; file "
                           "status does not prove content, so the exact state cannot be preserved")
        if current != pinned:
            return pending(f"CONTEXT_CHANGED: pinned {pinned} != current {current}")
        name = recovery_session_name(task["task_id"])
        if input_allowed is None or not input_allowed(name):
            return pending("INPUT_NOT_AUTHORIZED: the recovery session would not accept input "
                           "under the current policy; nothing was created")
        result = create_session(name, agent, cwd, node=node, grant_mode="none",
                                requested_by="direct-task-recovery")
        result = result if isinstance(result, dict) else {"error": "INVALID_RESPONSE"}
        if result.get("error") == "SESSION_ALREADY_EXISTS":
            return pending("NAME_COLLISION_UNPROVEN: a session with the recovery name exists but "
                           "its ownership is not this task's recorded instance")
        if result.get("error"):
            return pending(f"{result['error']}: {result.get('reason') or result.get('detail') or ''}".strip())
        state = str(result.get("state") or "").upper()
        owned = result.get("ownership") or {}
        where = result.get("node_id")
        if where != node:
            return pending(f"NODE_MISMATCH: created on {where!r}, expected {node!r}")
        if state not in _USABLE_STATES:
            return pending(f"CREATE_{state or 'UNKNOWN'}: "
                           f"{result.get('reason') or result.get('detail') or ''}".strip())
        if not owned.get("instance_id") or owned.get("generation") is None:
            return pending("IDENTITY_UNRECORDED: controller returned no ownership instance/generation")
        session = result.get("session") or name
        return {"status": "ADMITTED", "target": f"{where}/{session}", "agent": agent,
                "evidence": {"created": True, "state": state, "node_id": where, "session": session,
                             "cwd": cwd, "repo": current, "instance_id": owned["instance_id"],
                             "generation": owned["generation"]}}

    def verify(evidence: dict[str, Any]) -> bool:
        if ownership is None or not evidence:
            return False
        row = ownership(evidence.get("session"), evidence.get("node_id"))
        if row is None:
            return False
        get = row.get if isinstance(row, dict) else (lambda k: getattr(row, k, None))
        return (get("instance_id") == evidence.get("instance_id")
                and get("generation") == evidence.get("generation")
                and str(get("state") or "").upper() in _LIVE_OWNERSHIP)

    admit.verify = verify  # type: ignore[attr-defined]
    return admit
