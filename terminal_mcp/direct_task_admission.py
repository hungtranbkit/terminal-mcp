"""Recovery admission for supervised direct tasks (policy 1.6.0, G1.1).

`make_recovery_admitter` returns the `admit` callable DirectTaskSupervisor
uses to re-admit a FAILED task that never sent input. It only goes through
the controller's own `terminal_create_session` admission (node placement,
capacity, allowed-cwd, protected-name and permission rules stay there):

* no takeover: an existing session is reused ONLY when it is this task's own
  deterministic recovery session (``recover-<task hex>``), i.e. one an earlier
  attempt for the same task created; arbitrary IDLE sessions are never
  claimed, because nothing proves they are unclaimed by another lane;
* no new privilege: ``grant_mode="none"``, default working directory;
* same node first; the scheduler's ``auto`` placement only if that node
  cannot admit; bounded to those two attempts;
* the decision is evidence, not success: start() still has to send and the
  supervisor still has to observe execution.
"""
from __future__ import annotations

from typing import Any, Callable

RECOVERY_SESSION_PREFIX = "recover-"
_NODE_ERRORS = {"NODE_UNREACHABLE", "NODE_NOT_FOUND", "NO_ELIGIBLE_NODE", "NODE_OVERLOADED",
                "CAPACITY_EXCEEDED", "SESSION_LIMIT_REACHED"}
_USABLE_STATES = {"READY", "CREATED"}


def recovery_session_name(task_id: str) -> str:
    return RECOVERY_SESSION_PREFIX + task_id.removeprefix("dt_")


def _split(target: str) -> tuple[str | None, str]:
    node, _, bare = target.rpartition("/")
    return (node or None), bare


def make_recovery_admitter(create_session: Callable[..., dict[str, Any]]
                           ) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def admit(task: dict[str, Any]) -> dict[str, Any]:
        if task.get("dispatches") or task.get("input_sent_at") is not None:
            return {"status": "REFUSED", "reason": "UNCERTAIN_EFFECT: input may have been sent"}
        if task.get("mode") == "shell":
            agent_type = "shell"
        elif task.get("agent") in ("claude", "codex"):
            agent_type = task["agent"]
        else:
            return {"status": "PENDING", "reason": "AGENT_TYPE_UNKNOWN: the lost target's CLI was "
                                                   "never observed; no safe replacement type"}
        node, _ = _split(task.get("target") or "")
        name = recovery_session_name(task["task_id"])
        attempts = [node, "auto"] if node else ["auto"]
        last: dict[str, Any] = {}
        for placement in attempts:
            result = create_session(name, agent_type, None, node=placement, grant_mode="none",
                                    requested_by="direct-task-recovery")
            result = result if isinstance(result, dict) else {"error": "INVALID_RESPONSE"}
            error = result.get("error")
            if error == "SESSION_ALREADY_EXISTS":
                # Only this task's own deterministic name can collide: an
                # earlier or concurrent attempt for the SAME task created it.
                where = result.get("node_id")
                return {"status": "ADMITTED", "target": f"{where}/{name}" if where else name,
                        "evidence": {"created": False, "reused": "own_recovery_session",
                                     "node_id": where}}
            if error:
                last = {"status": "PENDING", "reason": f"{error}: {result.get('reason') or result.get('detail') or ''}".strip()}
                if error in _NODE_ERRORS and placement != "auto":
                    continue
                return last
            state = str(result.get("state") or "").upper()
            where = result.get("node_id")
            session = result.get("session") or name
            if state not in _USABLE_STATES:
                return {"status": "PENDING",
                        "reason": f"CREATE_{state or 'UNKNOWN'}: {result.get('reason') or result.get('detail') or ''}".strip(),
                        "evidence": {"created": True, "node_id": where, "session": session}}
            return {"status": "ADMITTED", "target": f"{where}/{session}" if where else session,
                    "evidence": {"created": True, "state": state, "node_id": where,
                                 "placement": placement}}
        return last or {"status": "PENDING", "reason": "NO_PLACEMENT"}
    return admit
