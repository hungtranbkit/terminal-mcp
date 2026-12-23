"""G1 self-healing: policy 1.6.0 recovery classes and deduped re-admission.

Fixture evidence only (fake panes, temp stores); no live dispatch.
"""
from __future__ import annotations

import threading
from pathlib import Path

from terminal_mcp import orchestration_policy as policy
from terminal_mcp.direct_task import (MAX_RECOVERY_ATTEMPTS, RECOVERY_ADMIN_BLOCKED,
                                      RECOVERY_AI_RESOLVABLE, RECOVERY_UNCERTAIN_EFFECT,
                                      TASK_ID_PLACEHOLDER, DirectTaskStore,
                                      DirectTaskSupervisor, classify_recovery)


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


class Fleet:
    """Panes by target; a missing target answers SESSION_NOT_FOUND."""

    def __init__(self, **panes):
        self.panes = panes  # target -> {"exists": bool, "busy": int, "out": [], "error": str|None}
        self.sent: list[tuple[str, str, str]] = []

    def _p(self, target):
        return self.panes.setdefault(target, {"exists": False, "busy": 0, "out": [], "error": None})

    def send(self, target, text, key):
        pane = self._p(target)
        if not pane["exists"]:
            return {"status": "NOT_SENT", "reason": "session missing"}
        self.sent.append((target, text, key))
        pane["out"].append(f"> {text}")
        pane["busy"] = 2
        return {"status": "SUBMIT_CONFIRMED"}

    def status(self, target):
        pane = self._p(target)
        if pane["error"]:
            return {"error": pane["error"], "detail": "fixture"}
        if not pane["exists"]:
            return {"error": "SESSION_NOT_FOUND"}
        if pane.get("waiting"):
            return {"state": "WAITING_INPUT", "reason": "permission prompt"}
        if pane["busy"] > 0:
            pane["busy"] -= 1
            return {"state": "RUNNING", "reason": "claude spinner"}
        return {"state": "IDLE", "reason": "claude is back at its composer; current command is 'claude'"}

    def tail(self, target, lines):
        return {"output": "\n".join(self._p(target)["out"][-lines:] + ["❯ "])}


def _fixed(target, calls=None, agent="claude"):
    """Admitter fixture honouring the G1.2 contract (identity evidence + verify)."""
    def admit(task):
        if calls is not None:
            calls.append(task)
        return {"status": "ADMITTED", "target": target, "agent": agent,
                "evidence": {"instance_id": "$1@1", "generation": 1, "session": target,
                             "node_id": None}}
    admit.verify = lambda evidence: True
    return admit


def _sup(tmp_path: Path, fleet: Fleet, clock: Clock, **kw) -> DirectTaskSupervisor:
    return DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=fleet.send,
                                status=fleet.status, tail=fleet.tail, clock=clock,
                                settle_seconds=5, **kw)


def _run(sup, clock, ticks=40, step=70.0):
    for _ in range(ticks):
        clock.now += step
        sup.tick()


def _fail_unsent(tmp_path, admit=None, key="k-orig"):
    """A task whose target vanished before anything was sent -> FAILED."""
    fleet, clock = Fleet(), Clock()
    calls: list[dict] = []

    def counted(task):
        calls.append(task)
        return admit(task) if admit else None

    counted.verify = getattr(admit, "verify", None)
    sup = _sup(tmp_path, fleet, clock, admit=counted if admit else None)
    started = sup.start("gone", text=f"do it {TASK_ID_PLACEHOLDER}", mode="agent", idempotency_key=key)
    tid = started["task"]["task_id"]
    _run(sup, clock)
    return sup, fleet, clock, tid, calls


# R01 successor is itself lost: bounded to one hop, no re-admission chain.
def test_r01_successor_is_never_readmitted_again(tmp_path):
    sup, fleet, clock, tid, calls = _fail_unsent(
        tmp_path, admit=_fixed("also-gone"))
    view = sup.get(tid, refresh=False)["task"]
    assert view["state"] == "FAILED" and view["recovery"]["class"] == RECOVERY_AI_RESOLVABLE
    successor = view["recovery"]["readmission"].split(":")[1]
    _run(sup, clock)
    assert sup.get(successor, refresh=False)["task"]["state"] == "FAILED"
    assert sup.readmit(sup.store.get(successor))["reason"] == "SUCCESSOR_NOT_READMITTED"
    assert len(calls) == 1 and fleet.sent == []


def test_r01b_successor_receives_prompt_with_its_own_id(tmp_path):
    fleet, clock = Fleet(spare={"exists": True, "busy": 0, "out": [], "error": None}), Clock()
    sup = _sup(tmp_path, fleet, clock, admit=_fixed("spare"))
    tid = sup.start("gone", text=f"do it {TASK_ID_PLACEHOLDER}", mode="agent",
                    idempotency_key="k1")["task"]["task_id"]
    _run(sup, clock)
    view = sup.get(tid, refresh=False)["task"]
    assert view["state"] == "FAILED" and view["dispatches"] == 0
    rec = view["recovery"]["readmission"]
    assert rec.startswith("ADMITTED:")
    successor = rec.split(":")[1]
    succ = sup.get(successor, refresh=False)["task"]
    assert succ["target"] == "spare" and succ["dispatches"] >= 1
    assert sup.store.get(successor)["idempotency_key"] == "dt-recovery:" + tid
    assert {t for t, *_ in fleet.sent} == {"spare"}
    assert all(successor in k for *_, k in fleet.sent)
    assert successor in fleet.sent[0][1] and tid not in fleet.sent[0][1]


# R02 dedup: repeated and concurrent re-admission yields exactly one successor.
def test_r02_repeated_and_concurrent_readmit_one_successor(tmp_path):
    fleet, clock = Fleet(spare={"exists": True, "busy": 0, "out": [], "error": None}), Clock()
    sup = _sup(tmp_path, fleet, clock, admit=_fixed("spare"))
    tid = sup.start("gone", text="x", mode="agent", idempotency_key="k2")["task"]["task_id"]
    _run(sup, clock)
    other = _sup(tmp_path, fleet, clock, admit=_fixed("spare"))
    results = []
    threads = [threading.Thread(target=lambda s=s: results.append(s.readmit(s.store.get(tid))))
               for s in (sup, other, sup)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert {r["successor"] for r in results} == {sup.get(tid, refresh=False)["task"]["recovery"]
                                                ["readmission"].split(":")[1]}
    successors = {k.split(":")[1] for *_, k in fleet.sent}
    assert len(successors) == 1 and len(sup.store.active()) <= 1


# R03 no adapter: durable PENDING with a reason, bounded, never reported as success.
def test_r03_no_admission_adapter_is_pending_not_success(tmp_path):
    sup, fleet, clock, tid, _ = _fail_unsent(tmp_path, admit=None)
    view = sup.get(tid, refresh=False)["task"]
    assert view["recovery"]["readmission"].startswith("PENDING:1:NO_ADMISSION_ADAPTER")
    again = sup.readmit(sup.store.get(tid))
    assert again["status"] == "PENDING"
    assert sup.store.get_meta(f"recovery_readmit:{tid}").startswith("PENDING:1:")
    assert fleet.sent == []


# R04 admission refused: PENDING with the refusal reason; nothing sent.
def test_r04_admission_refused_records_reason(tmp_path):
    sup, fleet, clock, tid, calls = _fail_unsent(
        tmp_path, admit=lambda t: {"status": "REFUSED", "reason": "CAPACITY_FULL"})
    assert sup.get(tid, refresh=False)["task"]["recovery"]["readmission"].endswith("CAPACITY_FULL")
    assert fleet.sent == [] and len(calls) == 1


# R05 uncertain effect: input reached the agent, then the session vanished.
def test_r05_sent_then_lost_is_uncertain_never_replayed(tmp_path):
    fleet = Fleet(a={"exists": True, "busy": 0, "out": [], "error": None},
                  spare={"exists": True, "busy": 0, "out": [], "error": None})
    clock, admitted = Clock(), []
    sup = _sup(tmp_path, fleet, clock,
               admit=_fixed("spare", admitted))
    tid = sup.start("a", text="write once", mode="agent", idempotency_key="k5")["task"]["task_id"]
    _run(sup, clock, ticks=2, step=3)
    assert len(fleet.sent) == 1
    fleet.panes["a"]["exists"] = False
    _run(sup, clock)
    view = sup.get(tid, refresh=False)["task"]
    assert view["state"] == "FAILED"
    assert view["recovery"]["class"] == RECOVERY_UNCERTAIN_EFFECT
    assert view["recovery"]["replay_allowed"] is False
    assert sup.readmit(sup.store.get(tid))["status"] == "NOT_ELIGIBLE"
    assert admitted == [] and len(fleet.sent) == 1


def test_r06_dispatch_uncertain_classified_read_back_first():
    cls = classify_recovery({"state": "DISPATCH_UNCERTAIN", "receipt": "DISPATCH_UNCERTAIN",
                             "dispatches": 1, "target": "t"})
    assert cls["class"] == RECOVERY_UNCERTAIN_EFFECT and cls["action"] == "READ_BACK_FIRST"


# R07 independent lane: an admitted target busy with its own task is never hijacked.
def test_r07_admitted_target_with_active_task_is_refused(tmp_path):
    fleet = Fleet(spare={"exists": True, "busy": 0, "out": [], "error": None})
    clock = Clock()
    sup = _sup(tmp_path, fleet, clock, admit=_fixed("spare"))
    lane = sup.start("spare", text="other lane", mode="agent", idempotency_key="lane")
    tid = sup.start("gone", text="x", mode="agent", idempotency_key="k7")["task"]["task_id"]
    _run(sup, clock, ticks=40, step=70)
    rec = sup.get(tid, refresh=False)["task"]["recovery"]["readmission"]
    assert rec.startswith("PENDING:1:ADMISSION_REFUSED")
    lane_id = lane["task"]["task_id"]
    assert fleet.sent and all(lane_id in k for *_, k in fleet.sent)


# R08 node/probe/disk/context failures are AI_RESOLVABLE, never ADMIN_BLOCKED.
def test_r08_probe_timeout_and_node_unreachable_are_ai_resolvable(tmp_path):
    for code in ("STATUS_PROBE_TIMEOUT", "NODE_UNREACHABLE"):
        fleet = Fleet(a={"exists": True, "busy": 0, "out": [], "error": code})
        clock = Clock()
        sup = _sup(tmp_path / code, fleet, clock)
        tid = sup.start("a", text="x", mode="agent", idempotency_key=code)["task"]["task_id"]
        _run(sup, clock, ticks=3, step=70)
        view = sup.get(tid, refresh=False)["task"]
        assert view["state"] == "DISPATCHING"
        assert view["recovery"]["class"] == RECOVERY_AI_RESOLVABLE
        assert view["recovery"]["action"] == "OBSERVE_BACKOFF"
        assert view["recovery"]["admin"] is None


# R09 genuine admin-only cases carry what/where/how.
def test_r09_admin_blocked_only_for_human_decisions():
    for task in ({"state": "WAITING_INPUT", "target": "s"},
                 {"state": "BLOCKED", "target": "s", "reason": "needs owner approval"},
                 {"state": "STUCK_COMPOSER", "target": "s", "recovery_attempts": MAX_RECOVERY_ATTEMPTS}):
        cls = classify_recovery(task)
        assert cls["class"] == RECOVERY_ADMIN_BLOCKED
        assert all(cls["admin"][k] for k in ("what", "where", "how"))
    stuck = classify_recovery({"state": "STUCK_COMPOSER", "target": "s", "recovery_attempts": 0})
    assert stuck["class"] == RECOVERY_AI_RESOLVABLE and stuck["action"] == "ENTER_ONLY_RECOVERY"
    assert classify_recovery({"state": "DONE"})["class"] is None


# R10 policy 1.8.0 (1.6.0 recovery classes + AUTONOMY_FIRST + Senior Engineering Rules) canonical
# source, invariants and generated doc agree.
def test_r10_policy_version_invariants_and_doc():
    assert policy.ORCHESTRATION_POLICY_VERSION == "1.8.0"
    text = policy.server_instructions()
    for phrase in policy.CRITICAL_INVARIANTS:
        assert phrase in text
    doc = (Path(__file__).resolve().parents[1] / policy.POLICY_DOC_PATH).read_text()
    assert doc == policy.policy_document()
    assert "never ADMIN_BLOCKED by themselves" in text
