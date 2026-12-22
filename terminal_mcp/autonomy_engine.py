"""Autonomous Execution VNext -- the supervisor-facing engine.

``DirectTaskSupervisor`` calls this at five points, and ONLY for a task that
was explicitly enrolled at start (``autonomy=...``) on a controller where an
``AutonomyEngine`` is wired. Every other task takes the unchanged path, so
existing tasks, clients and dashboards see no difference.

Each hook returns either ``None`` ("not mine: do what you did before") or a
dict of direct-task fields to write. The engine never sends input and never
types into a pane: a resume is handed back to the supervisor's own guarded,
CAS-claimed dispatch, so the issue #52 send contract still holds.

States it introduces (non-terminal, so ``completed_at`` stays NULL and the
existing tick loop keeps them alive across a controller restart):

* ``RECOVERING``         -- an infra condition is being cleared by policy;
* ``WAITING_DEPENDENCY`` -- something else must finish; nothing is sent.

True owner blockers keep the existing terminal ``BLOCKED`` state, now with
an ``autonomy`` classification saying why it needs a human.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import uuid
from typing import Any, Callable

from . import autonomy as A

_log = logging.getLogger(__name__)

RECOVERING = A.RECOVERING
WAITING_DEPENDENCY = A.WAITING_DEPENDENCY
AUTONOMY_STATES = (RECOVERING, WAITING_DEPENDENCY)
ENROLL_META = "autonomy:"
#: Hard cap across all kinds: a task that keeps failing in new ways stops.
MAX_EPISODES_PER_TASK = 12
#: Scripts poll; agents do not. Dependency and disk re-checks run this often.
DEPENDENCY_POLL_SECONDS = 60.0
DISK_RECHECK_SECONDS = 300.0
#: Unknown reset time: re-check this often (bounded by the episode budget).
USAGE_BACKOFF_SECONDS = 30 * 60.0
_MUSE_STATE = {"queued": "PENDING", "claimed": "RUNNING", "running": "RUNNING",
               "waiting_approval": "RUNNING", "done": "DONE", "failed": "FAILED",
               "cancelled": "CANCELLED"}


class AutonomyEngine:
    def __init__(self, store: A.AutonomyStore, *,
                 task_lookup: Callable[[str], dict | None],
                 muse_submit: Callable[..., dict] | None = None,
                 muse_get: Callable[[str], dict | None] | None = None,
                 ci_resolver: Callable[[str, str], str | None] | None = None,
                 progress_probe: Callable[[str], str | None] | None = None,
                 clock: Callable[[], float] | None = None,
                 holder: str | None = None) -> None:
        self.store = store
        self._task_lookup = task_lookup
        self._muse_submit = muse_submit
        self._muse_get = muse_get
        self._ci = ci_resolver
        #: target -> fingerprint of its recent output (read-only tail). Lets
        #: the SERVER tell a long dependency that is still producing output
        #: from one that has stalled, with no agent turn spent polling.
        self.progress_probe = progress_probe
        self.clock = clock or store.clock
        self.holder = holder or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._enrolled_cache: dict[str, bool] = {}

    # -- enrollment -----------------------------------------------------------

    def enroll(self, task_id: str, actions: list[str] | None, *, granted_by: str,
               seconds: float = A.DEFAULT_SCOPE_SECONDS, meta_claim: Callable[[str, str], bool]) -> dict:
        """Durable scope for one task. Raises A.ScopeError (fail closed)."""
        scope = A.RecoveryScope.create(actions, now=self.clock(), granted_by=granted_by,
                                       seconds=seconds)
        stored = self.store.put_scope(task_id, scope)
        meta_claim(ENROLL_META + task_id, stored.digest)
        self._enrolled_cache[task_id] = True
        return {"policy": A.POLICY_VERSION, "actions": list(stored.actions),
                "expires_at": stored.expires_at, "digest": stored.digest[:16]}

    def enrolled(self, task: dict[str, Any], get_meta: Callable[[str], str | None]) -> bool:
        # Only a positive answer is cached: enrollment is written before the
        # task row exists, but a negative cache could still outlive a race
        # (independent review P1-3).
        tid = task["task_id"]
        if self._enrolled_cache.get(tid):
            return True
        found = get_meta(ENROLL_META + tid) is not None
        if found:
            self._enrolled_cache[tid] = True
        return found

    # -- helpers ----------------------------------------------------------------

    def _fence(self, task_id: str) -> int | None:
        epoch = self.store.acquire_fence(task_id, self.holder)
        if epoch is None:
            _log.info("autonomy: %s fenced by another supervisor", task_id)
        return epoch

    def _allowed(self, task_id: str, action: str) -> tuple[bool, str]:
        scope, revoked = self.store.scope(task_id)
        return A.authorize(scope, action, now=self.clock(), revoked=revoked)

    @staticmethod
    def _node(task: dict[str, Any]) -> str | None:
        return task["target"].rpartition("/")[0] or None

    def _owner(self, task: dict[str, Any], blocker: A.Blocker, why: str,
               episode_id: str | None = None) -> dict[str, Any]:
        """Terminal BLOCKED for a true owner blocker, with the classification."""
        self.store.receipt(task["task_id"], episode_id, "escalate_owner", A.OWNER_BLOCKED,
                           {"kind": blocker.kind, "rule": blocker.rule, "why": why})
        return {"state": "BLOCKED", "completed_at": self.clock(), "wait_reason": "OWNER_REQUIRED",
                "reason": _clip(f"OWNER_REQUIRED[{blocker.kind}/{blocker.rule}]: {why}")}

    def _open(self, task: dict[str, Any], blocker: A.Blocker, *, epoch: int,
              dependency: dict | None = None, max_seconds: float | None = None,
              prior_state: str | None = None):
        """(episode, refusal fields or None)."""
        node = self._node(task)
        key = A.breaker_key(blocker.kind, node)
        existing = [e for e in self.store.open_episodes(task["task_id"]) if e["kind"] == blocker.kind]
        if not existing:
            if self.store.breaker_open(key):
                return None, self._owner(task, blocker, f"CIRCUIT_OPEN for {key}: repeated "
                                         "recovery failures; automatic recovery paused")
            if len(self.store.episodes(task["task_id"])) >= MAX_EPISODES_PER_TASK:
                return None, self._owner(task, blocker, f"EPISODE_CAP: {MAX_EPISODES_PER_TASK} "
                                         "recovery episodes for this task")
        dep = dict(dependency or {})
        if prior_state:
            dep.setdefault("prior_state", prior_state)
        episode, _ = self.store.open_episode(task["task_id"], blocker, epoch=epoch, node=node,
                                             dependency=dep or None, max_seconds=max_seconds)
        return episode, None

    def _budget(self, episode: dict[str, Any]) -> A.RetryBudget:
        base = A.BUDGETS[episode["kind"]]
        if episode.get("max_seconds"):
            return A.RetryBudget(base.max_attempts, float(episode["max_seconds"]),
                                 base.max_cost_units, base.max_no_progress)
        return base

    def _exhausted(self, episode: dict[str, Any], *, ignore_time: bool = False) -> tuple[bool, str]:
        # ignore_time: the resume that DELIVERS a timeout must still be sent;
        # attempts, cost and progress keep bounding it.
        ok, why = self._budget(episode).decide(
            attempts=episode["attempts"], started_at=episode["started_at"],
            now=episode["started_at"] if ignore_time else self.clock(),
            cost_units=episode["cost_units"], no_progress=episode["no_progress"])
        return (not ok), why

    def _close(self, episode: dict[str, Any], epoch: int, state: str, outcome: str,
               action: str) -> dict[str, Any]:
        closed = self.store.advance(episode["episode_id"], epoch=epoch,
                                    expect_version=episode["version"], action=action,
                                    attempt=False, close=state, outcome=outcome)
        self.store.breaker_record(A.breaker_key(episode["kind"], episode["node"]),
                                  success=(state == "CLEARED"))
        return closed

    @staticmethod
    def _dep(episode: dict[str, Any]) -> dict[str, Any]:
        return json.loads(episode.get("dependency") or "{}")

    def _maybe_muse(self, task: dict[str, Any], episode: dict[str, Any], epoch: int,
                    template: str, params: dict[str, Any]) -> dict[str, Any]:
        """Submit one fixed-template Muse task per episode, if scope allows."""
        if episode.get("muse_task_id") or self._muse_submit is None:
            return episode
        action = A.MUSE_TEMPLATES[template][0]
        ok, why = self._allowed(task["task_id"], action)
        if not ok:
            self.store.receipt(task["task_id"], episode["episode_id"], "muse_skip", why,
                               {"template": template})
            return episode
        try:
            request = A.muse_request(template, task_id=task["task_id"], kind=episode["kind"],
                                     epoch=episode["generation"], params=params)
            submitted = self._muse_submit(request["prompt"], title=request["title"],
                                          context=request["context"],
                                          acceptance=request["acceptance"], source="autonomy",
                                          idempotency_key=request["idempotency_key"])
        except Exception as exc:  # noqa: BLE001 -- Muse is advisory; never fatal
            self.store.receipt(task["task_id"], episode["episode_id"], "muse_submit", "ERROR",
                               {"template": template, "error": type(exc).__name__,
                                "detail": str(exc)[:200]})
            return episode
        return self.store.advance(episode["episode_id"], epoch=epoch,
                                  expect_version=episode["version"], action="muse_submit",
                                  cost=1, attempt=False, muse_task_id=submitted.get("id"),
                                  outcome=f"muse {submitted.get('id')} "
                                          f"dedup={submitted.get('deduplicated')}")

    def _muse_watch(self, task: dict[str, Any], episode: dict[str, Any]) -> None:
        """Record a Muse timeout once; the verifier never trusts Muse's report."""
        mid = episode.get("muse_task_id")
        if not mid or self._muse_get is None or self._dep(episode).get("muse_timed_out"):
            return
        try:
            muse = self._muse_get(mid) or {}
        except Exception:  # noqa: BLE001
            return
        status = str(muse.get("status") or "")
        age = self.clock() - episode["started_at"]
        timed_out = ((status == "queued" and age > A.MUSE_CLAIM_TIMEOUT_SECONDS)
                     or (status in {"claimed", "running"} and age > A.MUSE_DONE_TIMEOUT_SECONDS)
                     or status == "failed")
        if timed_out:
            self.store.receipt(task["task_id"], episode["episode_id"], "muse_timeout",
                               A.MUSE_TIMEOUT, {"muse_task_id": mid, "status": status})
            self.store.breaker_record(A.breaker_key(A.MUSE_TIMEOUT, episode["node"]), False)
            # Mark once (no budget cost): stored on the dependency blob.
            dep = self._dep(episode)
            dep["muse_timed_out"] = True
            with self.store._tx() as c:  # noqa: SLF001 -- same module family
                c.execute("UPDATE episodes SET dependency = ? WHERE episode_id = ?",
                          (json.dumps(dep, sort_keys=True), episode["episode_id"]))

    # -- hook 1: node/transport unreachable --------------------------------------

    def on_unreachable(self, task: dict[str, Any], observed: dict[str, Any],
                       hop: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        blocker = A.classify_blocker({"source": "observe", "code": observed.get("error"),
                                      "text": f"{observed.get('detail') or ''} "
                                              f"{observed.get('reason') or ''}", "hop": hop},
                                     now=self.clock())
        epoch = self._fence(task["task_id"])
        if epoch is None:
            return dict(fields)  # another supervisor owns recovery: just back off
        if blocker.owner_required:
            return {**fields, **self._owner(task, blocker, blocker.detail or "not observable")}
        # Remember what to return to (a usage wait stays a usage wait). An
        # already-open episode keeps the prior it recorded first.
        prior = task["state"] if task["state"] != RECOVERING else None
        episode, refusal = self._open(task, blocker, epoch=epoch, prior_state=prior)
        if refusal:
            return {**fields, **refusal}
        exhausted, why = self._exhausted(episode)
        if exhausted:
            self._close(episode, epoch, "EXHAUSTED", why, "recovery_exhausted")
            return {**fields, "state": "FAILED", "completed_at": self.clock(),
                    "reason": _clip(f"RECOVERY_EXHAUSTED[{blocker.kind}]: {why}; "
                                    f"last: {fields.get('reason')}")}
        episode = self.store.advance(episode["episode_id"], epoch=epoch,
                                     expect_version=episode["version"], action="probe",
                                     progress_fp=None)
        if self.clock() - episode["started_at"] >= A.MUSE_AFTER_SECONDS:
            node = self._node(task) or "local"
            episode = self._maybe_muse(task, episode, epoch, "node_unreachable_diagnose",
                                       {"node": node, "since": int(episode["started_at"])})
            self._muse_watch(task, episode)
        return {**fields, "state": RECOVERING, "wait_reason": f"{RECOVERING}:{blocker.kind}",
                "reason": _clip(f"{RECOVERING}[{blocker.kind}] attempt {episode['attempts']}: "
                                f"{fields.get('reason')}")}

    # -- hook 2: target observable again ------------------------------------------

    def on_observable(self, task: dict[str, Any], observed: dict[str, Any]) -> str | None:
        """Close a RECOVERING episode on independent evidence; returns the state
        to continue in, or None when the task stays as it is."""
        if task["state"] != RECOVERING:
            return None
        epoch = self._fence(task["task_id"])
        if epoch is None:
            return None
        prior = "RUNNING"
        for episode in self.store.open_episodes(task["task_id"]):
            if episode["kind"] not in (A.NODE_UNREACHABLE, A.SSH_FAILURE, A.STALE_REGISTRY):
                continue
            verdict, why = A.verify_recovery(episode["kind"], {"observed": observed},
                                             now=self.clock())
            if verdict != A.CLEARED:
                return None
            prior = self._dep(episode).get("prior_state") or prior
            self._close(episode, epoch, "CLEARED", why, "verify")
        return prior

    # -- hook 3: agent usage limit ----------------------------------------------

    def on_usage_limit(self, task: dict[str, Any], notice: str) -> dict[str, Any] | None:
        self._sweep_claimed(task)
        blocker = A.classify_blocker({"source": "notice", "text": notice}, now=self.clock())
        epoch = self._fence(task["task_id"])
        if epoch is None:
            return {"next_observe_at": self.clock() + DEPENDENCY_POLL_SECONDS}
        if blocker.owner_required or blocker.kind != A.AGENT_USAGE_LIMIT:
            return self._owner(task, blocker, notice)
        ok, why = self._allowed(task["task_id"], "wait")
        if not ok:
            return self._owner(task, blocker, f"{why}: {notice}")
        episode, refusal = self._open(task, blocker, epoch=epoch)
        if refusal:
            return refusal
        if episode["cost_units"]:
            # The limit came back after a resume: that resume did not help.
            episode = self.store.advance(episode["episode_id"], epoch=epoch,
                                         expect_version=episode["version"],
                                         action="limit_again", progress_fp=None)
        exhausted, why = self._exhausted(episode)
        if exhausted:
            self._close(episode, epoch, "EXHAUSTED", why, "recovery_exhausted")
            return self._owner(task, blocker, f"RECOVERY_EXHAUSTED: {why}; {notice}",
                               episode["episode_id"])
        resume_at = A.parse_reset_at(notice, self.clock())
        window_end = episode["started_at"] + self._budget(episode).max_seconds
        if resume_at and resume_at > window_end:
            # A weekly reset is days away: waiting that long is not a bounded
            # retry. Say so now instead of holding the task silently.
            self._close(episode, epoch, "ESCALATED", "reset beyond the autonomy window",
                        "recovery_refused")
            return self._owner(task, blocker, f"reset at {int(resume_at)} is beyond the "
                               f"{int(self._budget(episode).max_seconds)}s window: {notice}",
                               episode["episode_id"])
        wake = resume_at if resume_at else self.clock() + USAGE_BACKOFF_SECONDS
        if resume_at and resume_at != episode.get("resume_at"):
            with self.store._tx() as c:  # noqa: SLF001
                c.execute("UPDATE episodes SET resume_at = ? WHERE episode_id = ?",
                          (resume_at, episode["episode_id"]))
        return {"state": WAITING_DEPENDENCY, "wait_reason": f"{WAITING_DEPENDENCY}:{blocker.kind}",
                "next_observe_at": wake, "idle_since": None,
                "reason": _clip(f"{WAITING_DEPENDENCY}[{blocker.kind}] until "
                                f"{int(wake)}; nothing is sent meanwhile: {notice}")}

    # -- hook 4: TMCP-WAITING marker ---------------------------------------------

    def on_wait_marker(self, task: dict[str, Any], output: str) -> dict[str, Any] | None:
        marker = A.find_wait_marker(output, task["task_id"])
        if marker is None:
            return None
        needle = task.get("dispatch_needle") or ""
        if needle and output.rfind(needle) > marker["offset"]:
            return None  # an older marker, before the current dispatch
        epoch = self._fence(task["task_id"])
        if epoch is None:
            return None
        why = self._reject_dependency(task, marker)
        if not why:
            ok, scope_why = self._allowed(task["task_id"], "wait")
            why = None if ok else scope_why
        if why:
            # Receipt once per (dispatch, marker); then the unchanged
            # continuation path. Accepting a marker needs no dedupe: opening
            # its episode is itself idempotent (independent review P2-6).
            event_id = f"wait-rejected:{task['task_id']}:{task['dispatches']}:{marker['raw']}"
            if self.store.accept_event(event_id, "wait_marker", marker["raw"]):
                self.store.receipt(task["task_id"], None, "wait_marker_rejected", why, marker)
            return None
        blocker = A.classify_blocker({"source": "dependency", "code": "PENDING",
                                      "text": marker["raw"]}, now=self.clock())
        if blocker.owner_required:
            return self._owner(task, blocker, marker["raw"])
        dep = {"kind": marker["kind"], "ref": marker["ref"]}
        if marker.get("stall_seconds"):
            dep["stall_seconds"] = marker["stall_seconds"]
        episode, refusal = self._open(task, blocker, epoch=epoch, dependency=dep,
                                      max_seconds=marker["max_seconds"])
        if refusal:
            return refusal
        return {"state": WAITING_DEPENDENCY, "idle_since": None,
                "wait_reason": f"{WAITING_DEPENDENCY}:{marker['raw']}"[:200],
                "next_observe_at": self.clock() + min(DEPENDENCY_POLL_SECONDS, 5.0),
                "reason": _clip(f"{WAITING_DEPENDENCY}[{marker['raw']}] the server polls; "
                                "no prompts are sent until it resolves")}

    def _reject_dependency(self, task: dict[str, Any], marker: dict[str, Any]) -> str | None:
        kind, ref = marker["kind"], marker["ref"]
        if kind == "task":
            if ref == task["task_id"]:
                return "SELF_DEPENDENCY"
            other = self._task_lookup(ref)
            if other is None:
                return "UNKNOWN_TASK"
            if (other.get("state") == WAITING_DEPENDENCY
                    and task["task_id"] in str(other.get("wait_reason") or "")):
                return "DEPENDENCY_CYCLE"
        elif kind == "muse":
            if self._muse_get is None:
                return "NO_MUSE_RESOLVER"
        elif kind == "ci":
            if self._ci is None:
                return "NO_CI_RESOLVER"
        elif kind == "until":
            at = A.parse_until(ref)
            if at is None:
                return "UNPARSEABLE_TIME"
            if at - self.clock() > A.MAX_DEPENDENCY_SECONDS:
                return "WAIT_TOO_LONG"
        else:
            return "UNKNOWN_DEPENDENCY"
        return None

    def progress(self, dep: dict[str, Any], state: str) -> str:
        """Evidence that a dependency is moving: its state plus, for a task,
        a fingerprint of its pane's recent output (dots of a regression run).
        Registry timestamps are NOT progress: every supervisor tick bumps them."""
        parts: list[Any] = [state]
        try:
            if dep.get("kind") == "task":
                other = self._task_lookup(str(dep.get("ref") or "")) or {}
                parts += [other.get("dispatches"), other.get("continuations"), other.get("next_step")]
                if self.progress_probe is not None and other.get("target"):
                    parts.append(self.progress_probe(other["target"]))
            elif dep.get("kind") == "muse" and self._muse_get is not None:
                muse = self._muse_get(str(dep.get("ref") or "")) or {}
                parts += [len(muse.get("progress") or []), muse.get("updated_at")]
        except Exception:  # noqa: BLE001 -- no evidence is not progress
            pass
        return A.progress_fingerprint(*parts)

    def resolve(self, dep: dict[str, Any]) -> str:
        kind, ref = dep.get("kind"), str(dep.get("ref") or "")
        try:
            if kind == "task":
                other = self._task_lookup(ref)
                return str((other or {}).get("state") or "")
            if kind == "muse" and self._muse_get is not None:
                return _MUSE_STATE.get(str((self._muse_get(ref) or {}).get("status")), "")
            if kind == "ci" and self._ci is not None:
                repo, _, sha = ref.partition("@")
                return str(self._ci(repo, sha) or "")
            if kind == "until":
                at = A.parse_until(ref)
                return "DONE" if at is not None and self.clock() >= at else "PENDING"
        except Exception:  # noqa: BLE001 -- unknown is UNVERIFIED, never CLEARED
            return ""
        return ""

    # -- hook 5: waiting tasks (dependency, usage reset, disk) ----------------

    def on_waiting(self, task: dict[str, Any], *, turn_state: str,
                   disk_reason: Callable[[], str | None] | None = None) -> dict[str, Any]:
        """For a task in RECOVERING (disk) or WAITING_DEPENDENCY.

        Returns {"hold": fields} to keep waiting, {"resume": text, "episode": id}
        to send ONE resume through the supervisor's guarded dispatch, or
        {"terminal": fields}.
        """
        now = self.clock()
        epoch = self._fence(task["task_id"])
        if epoch is None:
            return {"hold": {"next_observe_at": now + DEPENDENCY_POLL_SECONDS}}
        self._sweep_claimed(task)
        episodes = [e for e in self.store.open_episodes(task["task_id"])
                    if e["kind"] in (A.AGENT_USAGE_LIMIT, A.DEPENDENCY_PENDING,
                                     A.LEASE_CONFLICT, A.DISK_LOW, A.CI_FAILED)]
        if not episodes:
            # Durable state says waiting but no episode: never guess -- owner.
            blocker = A.Blocker(A.UNKNOWN, A.OWNER_BLOCKED, "R98-orphan-wait")
            return {"terminal": self._owner(task, blocker, "waiting state without an episode")}
        episode = episodes[0]
        kind = episode["kind"]
        dep = self._dep(episode)
        if kind == A.DISK_LOW:
            reason = disk_reason() if disk_reason else None
            evidence = ({"disk_free_bytes": 1, "required_bytes": 0} if reason is None
                        else {"disk_free_bytes": 0, "required_bytes": 1})
            verdict, why = A.verify_recovery(kind, evidence, now=now)
            if verdict == A.CLEARED:
                self._close(episode, epoch, "CLEARED", why, "verify")
                return {"resume_first_dispatch": True}
            self._muse_watch(task, episode)
            episode = self.store.advance(episode["episode_id"], epoch=epoch,
                                         expect_version=episode["version"], action="disk_recheck",
                                         progress_fp=A.progress_fingerprint(reason))
            exhausted, ex_why = self._exhausted(episode)
            if exhausted:
                self._close(episode, epoch, "EXHAUSTED", ex_why, "recovery_exhausted")
                blocker = A.Blocker(kind, A.OWNER_BLOCKED, episode["rule"])
                return {"terminal": self._owner(task, blocker, f"RECOVERY_EXHAUSTED: {ex_why}; "
                                                f"{reason}", episode["episode_id"])}
            return {"hold": {"next_observe_at": now + DISK_RECHECK_SECONDS,
                             "reason": _clip(f"{RECOVERING}[DISK_LOW]: {reason}")}}
        if kind == A.AGENT_USAGE_LIMIT:
            evidence = {"backoff_elapsed": now >= (task.get("next_observe_at") or 0)}
            verdict, why = A.verify_recovery(kind, evidence, now=now, resume_at=episode.get("resume_at"))
        else:
            state = self.resolve(dep)
            verdict, why = A.verify_recovery(kind, {"dependency_state": state}, now=now)
            if verdict != A.CLEARED and now - episode["started_at"] >= self._budget(episode).max_seconds:
                verdict, why = A.CLEARED, f"wait timed out after {int(now - episode['started_at'])}s " \
                                          f"(last state {state or 'unknown'})"
            elif (verdict != A.CLEARED and dep.get("kind") in ("task", "muse")
                  and dep.get("stall_seconds")):
                # Stall detection: a long dependency may run for hours, but
                # one whose observable output has not changed for the stall
                # window is reported to the agent now, not at max= (owner
                # acceptance case: long-running regression dependency).
                fp = self.progress(dep, state)
                if fp != dep.get("progress_fp"):
                    dep = {**dep, "progress_fp": fp, "progress_at": now}
                    self._set_dep(episode["episode_id"], dep)
                # Opt-in (stall= on the marker): a quiet but healthy build is
                # never declared stalled by default (independent review 5).
                stall = float(dep["stall_seconds"])
                if now - float(dep.get("progress_at") or episode["started_at"]) >= stall:
                    verdict, why = A.CLEARED, (f"dependency stalled: no observable progress for "
                                              f"{int(now - float(dep.get('progress_at') or episode['started_at']))}s "
                                              f"(state {state or 'unknown'})")
        if verdict != A.CLEARED:
            return {"hold": {"next_observe_at": now + DEPENDENCY_POLL_SECONDS}}
        if turn_state != "IDLE":
            # Someone or something is driving the pane (a human resumed it, a
            # dialog is up). Never type into it and never hold forever: hand
            # the task back to normal supervision, which waits for idle and
            # parks dialogs as WAITING_INPUT (independent review P1-1).
            self._close(episode, epoch, "HANDED_BACK", f"{why}; pane {turn_state}", "handback")
            return {"handback": True}
        # Scope is re-checked on EVERY resume, a re-issued one included: an
        # expiry or revocation during a crash wins (review 2, P1).
        ok, scope_why = self._allowed(task["task_id"], "resume")
        if not ok:
            blocker = A.Blocker(kind, A.OWNER_BLOCKED, episode["rule"])
            self._close(episode, epoch, "ESCALATED", scope_why, "resume_refused")
            return {"terminal": self._owner(task, blocker, f"{scope_why}: {why}", episode["episode_id"])}
        pending = dep.get("pending_resume")
        if pending:
            # Decided but never claimed (a crash in between; a claimed one
            # was swept above): re-issue the SAME text, already charged.
            return {"resume": pending["text"], "needle": pending["needle"],
                    "episode": episode["episode_id"]}
        exhausted, ex_why = self._exhausted(episode, ignore_time=True)
        if exhausted:
            self._close(episode, epoch, "EXHAUSTED", ex_why, "recovery_exhausted")
            blocker = A.Blocker(kind, A.OWNER_BLOCKED, episode["rule"])
            return {"terminal": self._owner(task, blocker, f"RECOVERY_EXHAUSTED: {ex_why}",
                                            episode["episode_id"])}
        label = dep.get("ref") and f"{dep.get('kind')}:{dep.get('ref')}" or kind
        number = episode["cost_units"] + 1
        limit = self._budget(episode).max_cost_units
        text = A.resume_text(task["task_id"], label, why, number, limit)
        needle = f"{task['task_id']}, resume {number}/"
        episode = self.store.advance(episode["episode_id"], epoch=epoch,
                                     expect_version=episode["version"], action="resume",
                                     cost=1, progress_fp=A.progress_fingerprint(why, number))
        # Kept OPEN with the pending resume until the supervisor has claimed
        # the dispatch (after_resume): a crash in between re-issues it
        # instead of orphaning the wait (independent review P1-4).
        self._set_dep(episode["episode_id"], {**dep, "pending_resume": {
            "text": text, "needle": needle, "why": why}})
        return {"resume": text, "needle": needle, "episode": episode["episode_id"]}

    def _set_dep(self, episode_id: str, dep: dict[str, Any]) -> None:
        with self.store._tx() as c:  # noqa: SLF001 -- same module family
            c.execute("UPDATE episodes SET dependency = ? WHERE episode_id = ?",
                      (json.dumps(dep, sort_keys=True), episode_id))

    def after_resume(self, task: dict[str, Any], episode_id: str) -> None:
        """The resume dispatch was claimed (task left the waiting state)."""
        if task.get("state") in AUTONOMY_STATES:
            return  # not claimed: keep the pending resume for the next tick
        episode = self.store.episode(episode_id)
        if episode is None or episode["state"] != "OPEN":
            return
        self._settle_resume(task, episode)

    def _settle_resume(self, task: dict[str, Any], episode: dict[str, Any]) -> None:
        episode_id = episode["episode_id"]
        dep = self._dep(episode)
        pending = dep.pop("pending_resume", None)
        self._set_dep(episode_id, dep)
        if episode["kind"] != A.AGENT_USAGE_LIMIT:
            # A dependency resume delivers the outcome: the wait is over. A
            # usage episode stays open until a turn settles without the notice.
            epoch = self._fence(task["task_id"])
            if epoch is not None:
                fresh = self.store.episode(episode_id)
                self._close(fresh, epoch, "CLEARED", (pending or {}).get("why", "resumed"), "resume")

    def _sweep_claimed(self, task: dict[str, Any]) -> None:
        """A pending resume whose needle is the task's current dispatch was
        claimed (and sent) before a crash cut after_resume short: settle it,
        so it is never sent again (review 2, P1)."""
        if task.get("receipt") == "INPUT_SENT":
            # A claim whose send is still in flight (possibly in another
            # supervisor) is no evidence yet: a guard refusal restores the
            # wait and the pending resume must survive it (review 17).
            return
        for episode in self.store.open_episodes(task["task_id"]):
            pending = self._dep(episode).get("pending_resume")
            if pending and task.get("dispatch_needle") == pending["needle"]:
                self._settle_resume(task, episode)

    def on_turn_settled(self, task: dict[str, Any], notice_present: bool) -> None:
        """After a resume, a settled turn with no limit notice closes the episode."""
        self._sweep_claimed(task)
        if notice_present:
            return
        for episode in self.store.open_episodes(task["task_id"]):
            if episode["kind"] == A.AGENT_USAGE_LIMIT and episode["cost_units"] > 0:
                epoch = self._fence(task["task_id"])
                if epoch is not None:
                    self._close(episode, epoch, "CLEARED", "turn completed without the limit notice",
                                "verify")

    # -- hook 6: disk admission refused ------------------------------------------

    def on_admission_refused(self, task: dict[str, Any], reason: str) -> dict[str, Any] | None:
        blocker = A.classify_blocker({"source": "admission", "text": reason}, now=self.clock())
        epoch = self._fence(task["task_id"])
        if epoch is None:
            return {"next_observe_at": self.clock() + DISK_RECHECK_SECONDS}
        if blocker.kind != A.DISK_LOW:
            return None  # not a capacity condition: unchanged path
        episode, refusal = self._open(task, blocker, epoch=epoch)
        if refusal:
            return refusal
        node = self._node(task) or "local"
        template = ("disk_low_safe_cleanup" if self._allowed(task["task_id"], "muse_safe_infra")[0]
                    else "disk_low_diagnose")
        self._maybe_muse(task, episode, epoch, template, {"node": node, "detail": reason})
        return {"state": RECOVERING, "wait_reason": f"{RECOVERING}:{A.DISK_LOW}",
                "next_observe_at": self.clock() + DISK_RECHECK_SECONDS,
                "reason": _clip(f"{RECOVERING}[DISK_LOW]: {reason}; nothing was sent")}

    # -- classification for owner blockers (report only) --------------------------

    def classify_terminal(self, task: dict[str, Any]) -> dict[str, Any] | None:
        if task["state"] not in ("BLOCKED", "FAILED", "WAITING_INPUT"):
            return None
        source = {"WAITING_INPUT": "wait_input"}.get(task["state"], "agent_blocked")
        if (task.get("wait_reason") or "").startswith("DISK_CAPACITY"):
            source = "admission"
        if task["state"] == "FAILED":
            source = "observe" if task.get("last_error_hop") else "agent_blocked"
        return A.classify_blocker({"source": source, "text": task.get("reason") or "",
                                   "hop": task.get("last_error_hop")}, now=self.clock()).to_dict()

    # -- events ---------------------------------------------------------------------

    def dependents(self, task_id: str, waiting: list[dict[str, Any]]) -> list[str]:
        """Tasks waiting on ``task_id`` (event-driven wake, no poll delay)."""
        if not self.store.accept_event(f"done:{task_id}", "task_terminal", task_id):
            return []
        return [t["task_id"] for t in waiting
                if t.get("state") == WAITING_DEPENDENCY
                and f"task:{task_id}" in str(t.get("wait_reason") or "")]

    def view(self, task: dict[str, Any]) -> dict[str, Any]:
        scope, revoked = self.store.scope(task["task_id"])
        return {"policy": A.POLICY_VERSION,
                "scope": None if scope is None else {"actions": list(scope.actions),
                                                     "expires_at": scope.expires_at,
                                                     "revoked": revoked},
                "episodes": [{k: e[k] for k in ("episode_id", "kind", "category", "rule", "state",
                                                "attempts", "cost_units", "muse_task_id", "outcome")}
                             for e in self.store.episodes(task["task_id"])][-5:],
                "classification": self.classify_terminal(task)}


def _clip(value: Any, limit: int = 500) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."
