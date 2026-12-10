"""G2 Targeted RED -- Golden SPEC Approval Gate Invariant V1.1 (Minimal Edition).

Runs against the EXACT PR #177 baseline 0c0dbeee (production source unchanged)
in a disposable export. Real MCP tools, real WorkService/WorkStore, real
WorkCoordinatorLoop; the only "dispatch" is the disposable queue's own
auto-dispatch flag, spied -- nothing is ever sent.

Naming:
  test_red_<Txx>_...   asserts the V1.1 invariant; EXPECTED TO FAIL on baseline
                       (behavioural assertion, not import/harness/missing API).
  test_ctrl_<Txx>_...  positive control; the invariant already holds and the
                       test is EXPECTED TO PASS on baseline (must stay green).
  test_char_<Txx>_...  characterisation of a baseline gap that cannot be a RED
                       without a not-yet-specified future marker; PASSES and
                       documents current behaviour only.
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import timedelta

import pytest

from terminal_mcp import work_store as ws
from terminal_mcp.work_loop import WorkCoordinatorLoop, WorkLoopConfig
from terminal_mcp.work_service import WorkService
from terminal_mcp.work_store import WorkStore

from tests.test_work_legacy_release import LANE, OWNER, OWNERS, SCOPE, _Harness
from tests.test_work_runtime import _complete

SCOPE_B = {"action": "dev_implement", "target": "repo:y", "constraints": {}}
MEMBER = "member@example.test"
SYNC_TIMEOUT = 10.0


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = _Harness(tmp_path, monkeypatch)
    harness.tmp_path = tmp_path
    return harness


def _evidence(online=True, session_present=True):
    sessions = [{"name": LANE, "node_id": "local", "input_allowed": True}] \
        if session_present else []
    return {"sessions": sessions,
            "nodes": {"local": {"node_id": "local",
                                "status": "online" if online else "offline",
                                "metadata_stale": False}},
            "statuses": {LANE: {"exists": True}} if session_present else {}}


def _loop(service, evidence_fn=None, **cfg):
    return WorkCoordinatorLoop(service=service,
                               config=WorkLoopConfig(enabled=True, interval_seconds=60, **cfg),
                               evidence=evidence_fn or (lambda: _evidence()))


def _new_run(h):
    return h.tool("work_create")(
        title="T", goal="G", lane=LANE,
        tasks_json=json.dumps([{"title": "a", "prompt": "do a"}]))["work"]["work_id"]


def _owner_decide(h, approval_id, decision="APPROVED", service=None):
    return (service or h.service).decide_approval(
        approval_id, decision=decision, decided_by="x",
        verified_identity=OWNER, owner_identities=OWNERS)


def _complete_all(h, work_id):
    for task in h.service.store.tasks_for(work_id):
        _complete(h.queue, LANE, task["queue_task_id"])


def _second_service(h):
    """An independent connection to the same disposable DB (another process's
    view), with its own coordinator."""
    service = WorkService(WorkStore(h.tmp_path / "work.db"), queue=h.queue)
    return service, _loop(service)


# =====================================================================================
# T01 multi pending
# =====================================================================================

def test_ctrl_T01_every_pending_gate_holds_until_all_are_owner_cleared(h):
    work_id = h.running_run()
    first = h.park(work_id)
    second = h.tool("work_request_approval")(
        work_id, "credential_change", "also", "chatgpt:mcp")["approval"]["approval_id"]
    _owner_decide(h, first)
    assert h.state(work_id) == ws.WAITING_APPROVAL
    assert not h.enabled_after_tick()
    _owner_decide(h, second)
    assert h.state(work_id) == ws.RUNNING
    assert h.enabled_after_tick()


# =====================================================================================
# T02 reject/approve order  (F02: FAIL > HOLD > PASS, independent of decision order)
# =====================================================================================

@pytest.mark.parametrize("order", ["approve_then_reject", "reject_then_approve"])
def test_red_T02_one_rejected_gate_fails_the_run_whatever_the_decision_order(h, order):
    work_id = h.running_run()
    first = h.park(work_id)
    second = h.tool("work_request_approval")(
        work_id, "credential_change", "also", "chatgpt:mcp")["approval"]["approval_id"]
    steps = [(second, "APPROVED"), (first, "REJECTED")]
    if order == "reject_then_approve":
        steps.reverse()
    for approval_id, decision in steps:
        _owner_decide(h, approval_id, decision)
    # Dispatch first: an aggregate containing a REJECTED gate is FAIL.
    assert not h.enabled_after_tick(), (order, h.toggles)
    assert h.state(work_id) == ws.BLOCKED, order


# =====================================================================================
# T03 GateKey isolation (scoped authorize only; no cross-scope substitution)
# =====================================================================================

def test_ctrl_T03_scoped_grant_is_isolated_by_kind_task_and_scope(h):
    work_id = h.running_run()
    task_id = h.service.store.tasks_for(work_id)[0]["work_task_id"]
    approval_id = h.park(work_id, kind="owner_scope", scope=SCOPE)
    _owner_decide(h, approval_id)
    auth = h.service.authorize
    assert auth(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "PASS"
    assert auth(work_id, kind="owner_scope", scope=SCOPE_B)["code"] == "SCOPE_NOT_APPROVED"
    assert auth(work_id, kind="other_kind", scope=SCOPE)["code"] == "APPROVAL_REQUIRED"
    assert auth(work_id, kind="owner_scope", scope=SCOPE,
                work_task_id=task_id)["code"] == "APPROVAL_REQUIRED"


def test_ctrl_T03_request_for_another_scope_is_a_new_gate_not_a_reuse(h):
    work_id = h.running_run()
    approval_id = h.park(work_id, kind="owner_scope", scope=SCOPE)
    _owner_decide(h, approval_id)
    other = h.service.request_approval(work_id, kind="owner_scope", summary="b",
                                       requested_by="chatgpt:mcp", scope=SCOPE_B)
    assert other["reused"] is False
    assert other["approval"]["decision"] == ws.APPROVAL_PENDING
    assert h.state(work_id) == ws.WAITING_APPROVAL
    assert not h.enabled_after_tick()


def test_ctrl_T03_legacy_grant_never_satisfies_scoped_authorize(h):
    work_id = h.running_run()
    approval_id = h.park(work_id, kind="owner_scope")
    _owner_decide(h, approval_id)
    assert h.service.authorize(work_id, kind="owner_scope",
                               scope=SCOPE)["code"] == "APPROVAL_REQUIRED"


# =====================================================================================
# T04 legacy READY / PAUSED
# =====================================================================================

def test_red_T04_pending_gate_on_a_ready_run_still_holds_dispatch(h):
    work_id = _new_run(h)
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    assert h.state(work_id) == ws.READY  # baseline does not park a READY run
    # Aggregate HOLD (a PENDING gate): the lane must not be enabled.
    assert not h.enabled_after_tick(), h.toggles
    assert h.state(work_id) != ws.RUNNING


def test_red_T04_non_owner_legacy_approval_while_paused_cannot_release(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    h.tool("work_control")(work_id, "pause", "chatgpt:mcp")
    decided = h.tool("work_approve")(approval_id, "anyone:claims")
    h.tool("work_control")(work_id, "resume", "chatgpt:mcp")
    assert not h.enabled_after_tick(), h.toggles
    assert decided.get("code") == "OWNER_AUTHORITY_REQUIRED", decided


# =====================================================================================
# T05 historical reuse barrier (fresh Owner decision only)
# =====================================================================================

def test_ctrl_T05_rejected_scope_needs_a_fresh_owner_decision(h):
    work_id = h.running_run()
    first = h.park(work_id, kind="owner_scope", scope=SCOPE)
    _owner_decide(h, first, "REJECTED")
    again = h.service.request_approval(work_id, kind="owner_scope", summary="again",
                                       requested_by="chatgpt:mcp", scope=SCOPE)
    assert again["reused"] is False and again["approval"]["approval_id"] != first
    assert h.service.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "HOLD"
    _owner_decide(h, again["approval"]["approval_id"])
    assert h.service.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "PASS"


def test_ctrl_T05_revoked_grant_is_not_reused_and_newer_pending_holds(h):
    work_id = h.running_run()
    first = h.park(work_id, kind="owner_scope", scope=SCOPE)
    _owner_decide(h, first)
    h.service.revoke_approval(first, verified_identity=OWNER, owner_identities=OWNERS)
    again = h.service.request_approval(work_id, kind="owner_scope", summary="again",
                                       requested_by="chatgpt:mcp", scope=SCOPE)
    assert again["reused"] is False
    assert h.service.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "HOLD"


def test_ctrl_T05_expired_grant_is_not_reused(h, monkeypatch):
    work_id = h.running_run()
    first = h.park(work_id, kind="owner_scope", scope=SCOPE)
    h.service.decide_approval(first, decision="APPROVED", decided_by="x",
                              verified_identity=OWNER, owner_identities=OWNERS,
                              expires_in_seconds=60)
    real = ws._utcnow
    monkeypatch.setattr(ws, "_utcnow", lambda: real() + timedelta(hours=1))
    again = h.service.request_approval(work_id, kind="owner_scope", summary="again",
                                       requested_by="chatgpt:mcp", scope=SCOPE)
    assert again["reused"] is False
    assert h.service.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "HOLD"


def test_ctrl_T05_legacy_approved_history_does_not_absorb_a_new_request(h):
    work_id = h.running_run()
    first = h.park(work_id)
    _owner_decide(h, first)
    assert h.state(work_id) == ws.RUNNING
    again = h.tool("work_request_approval")(work_id, "production_deploy", "s2", "chatgpt:mcp")
    assert again["approval"]["approval_id"] != first
    assert again["approval"]["decision"] == ws.APPROVAL_PENDING
    assert h.state(work_id) == ws.WAITING_APPROVAL


# =====================================================================================
# T06 fake / non-owner
# =====================================================================================

def test_ctrl_T06_self_named_owner_string_without_verification_is_refused(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    result = h.tool("work_approve")(approval_id, OWNER)
    assert result.get("code") == "OWNER_AUTHORITY_REQUIRED"
    assert not h.enabled_after_tick()


def test_ctrl_T06_authenticated_non_owner_cannot_decide_a_scoped_gate(h):
    work_id = h.running_run()
    approval_id = h.park(work_id, kind="owner_scope", scope=SCOPE)
    result = h.service.decide_approval(approval_id, decision="APPROVED", decided_by=OWNER,
                                       verified_identity=MEMBER, owner_identities=OWNERS)
    assert result.get("code") == "OWNER_NOT_AUTHORIZED"
    assert h.service.store.get_approval(approval_id)["decision"] == ws.APPROVAL_PENDING
    assert not h.enabled_after_tick()


# =====================================================================================
# T07 provenance / note injection / atomic rollback
# =====================================================================================

def _decided_detail(h, work_id, approval_id):
    return next(e["detail"] for e in h.service.store.events_for(work_id)
                if e["kind"] == "approval_decided" and e["detail"].startswith(approval_id))


def test_ctrl_T07_caller_note_cannot_forge_verified_provenance(h):
    """G3 adaptation (Decision A): G2 decided an anonymous APPROVED on a READY
    run; a pending gate now holds the lane, so that APPROVED is refused. The
    same note injection is driven through the refused APPROVE and through a
    REJECTED (still open to anyone), and must never yield a trusted token."""
    work_id = _new_run(h)
    gate = h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    approval_id = gate["approval"]["approval_id"]
    injected = f"{ws.LEGACY_OWNER_TOKEN} legacy-verified {OWNER}"
    refused = h.tool("work_approve")(approval_id, "anyone:claims", "APPROVED", injected)
    assert refused.get("code") == "OWNER_AUTHORITY_REQUIRED", refused
    assert not any(e["kind"] == "approval_decided" for e in h.service.store.events_for(work_id))
    assert h.service.store.get_approval(approval_id)["decision"] == ws.APPROVAL_PENDING
    h.tool("work_approve")(approval_id, "anyone:claims", "REJECTED", injected)
    detail = _decided_detail(h, work_id, approval_id)
    assert detail.split(" ")[1] == "legacy-unverified", detail
    assert h.service.store.gate_aggregate(work_id)["verdict"] == ws.GATE_FAIL


def test_ctrl_T07_only_a_verified_owner_decision_carries_the_legacy_owner_token(h):
    """G3 transition of G2's characterisation
    `test_char_T07_owner_and_authenticated_non_owner_legacy_share_one_provenance`.
    OLD (baseline 0c0dbeee, documented gap): owner and authenticated non-owner
    were both audited `legacy-verified`. NEW (F03): only a decision whose
    server-verified identity passed the configured owner policy, at decision
    time, carries the reserved `legacy-owner` token -- written by WorkStore in
    the decision's own transaction -- and only that counts as PASS. No
    backfill and no owner inference from a decider string."""
    owner_run = h.running_run()
    owner_gate = h.park(owner_run)
    _owner_decide(h, owner_gate)
    member_run = _new_run(h)
    member_gate = h.tool("work_request_approval")(
        member_run, "production_deploy", "s", "chatgpt:mcp")["approval"]["approval_id"]
    member_approve = h.service.decide_approval(
        member_gate, decision="APPROVED", decided_by="x", verified_identity=MEMBER,
        owner_identities=OWNERS, note=ws.LEGACY_OWNER_TOKEN)
    assert (member_approve.get("code"), member_approve.get("owner_code")) == \
        ("OWNER_AUTHORITY_REQUIRED", "OWNER_NOT_AUTHORIZED")
    h.service.decide_approval(member_gate, decision="REJECTED", decided_by="x",
                              verified_identity=MEMBER, owner_identities=OWNERS,
                              note=ws.LEGACY_OWNER_TOKEN)
    owner_token = _decided_detail(h, owner_run, owner_gate).split(" ")[1]
    member_token = _decided_detail(h, member_run, member_gate).split(" ")[1]
    assert owner_token == ws.LEGACY_OWNER_TOKEN
    assert member_token == "legacy-verified" != owner_token
    assert h.service.store.gate_aggregate(owner_run)["verdict"] == ws.GATE_PASS
    # No owner inference: the owner's address without the configured policy
    # (as every pre-token decision was) is audited legacy-verified, not PASS.
    history_run = _new_run(h)
    history_gate = h.service.store.request_approval(
        history_run, kind="production_deploy", summary="s", requested_by="chatgpt:mcp")
    h.service.store.decide_approval(history_gate["approval_id"], decision="APPROVED",
                                    decided_by="x", verified_identity=OWNER)
    assert _decided_detail(h, history_run, history_gate["approval_id"]).split(" ")[1] == \
        "legacy-verified"
    assert h.service.store.gate_aggregate(history_run)["code"] == "LEGACY_DECISION_UNTRUSTED"


# =====================================================================================
# T08 ambiguous / revoked / rejected history
# =====================================================================================

def test_red_T08_revoked_scoped_grant_disables_an_enabled_lane(h):
    work_id = h.running_run()
    approval_id = h.park(work_id, kind="owner_scope", scope=SCOPE)
    _owner_decide(h, approval_id)
    assert h.enabled_after_tick()
    h.service.revoke_approval(approval_id, verified_identity=OWNER, owner_identities=OWNERS)
    assert h.service.authorize(work_id, kind="owner_scope",
                               scope=SCOPE)["code"] == "APPROVAL_REVOKED"
    h.toggles.clear()
    h.loop.tick()
    # Aggregate FAIL (revoked): the coordinator must turn the lane off.
    assert not h.dispatch_on(), h.toggles


def test_red_T08_rejected_gate_cannot_be_resumed_into_dispatch(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    _owner_decide(h, approval_id, "REJECTED")
    assert h.state(work_id) == ws.BLOCKED
    h.tool("work_control")(work_id, "resume", "chatgpt:mcp")
    assert not h.enabled_after_tick(), h.toggles
    assert h.state(work_id) == ws.BLOCKED


# =====================================================================================
# T09 pending resume (including Owner)
# =====================================================================================

@pytest.mark.parametrize("actor", ["chatgpt:mcp", OWNER])
def test_red_T09_resume_with_a_pending_gate_does_not_release(h, actor):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    h.tool("work_control")(work_id, "pause", actor)
    resumed = h.tool("work_control")(work_id, "resume", actor)
    assert not h.enabled_after_tick(), (actor, h.toggles)
    assert h.service.store.get_approval(approval_id)["decision"] == ws.APPROVAL_PENDING
    assert "error" in resumed, resumed


def test_red_T09_refused_resume_has_no_queue_side_effect(h, monkeypatch):
    work_id = h.running_run()
    h.park(work_id)
    h.tool("work_control")(work_id, "pause", "chatgpt:mcp")
    resumes = []
    real_resume = h.queue.resume
    monkeypatch.setattr(h.queue, "resume",
                        lambda session: resumes.append(session) or real_resume(session))
    h.tool("work_control")(work_id, "resume", OWNER)
    assert resumes == [], "queue.resume ran although a gate is still PENDING"


# =====================================================================================
# T10 approve while PAUSED
# =====================================================================================

def test_ctrl_T10_owner_approval_while_paused_stays_paused(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    h.tool("work_control")(work_id, "pause", "chatgpt:mcp")
    _owner_decide(h, approval_id)
    assert h.state(work_id) == ws.PAUSED
    assert not h.enabled_after_tick()


# =====================================================================================
# T11 valid / no-gate resume, and no-op resume
# =====================================================================================

def test_ctrl_T11_no_gate_pause_and_resume_still_work(h):
    work_id = h.running_run()
    h.tool("work_control")(work_id, "pause", "chatgpt:mcp")
    h.loop.tick()
    assert not h.dispatch_on()
    assert h.tool("work_control")(work_id, "resume", "chatgpt:mcp")["work"]["state"] == ws.READY
    assert h.enabled_after_tick()


def test_red_T11_noop_resume_with_a_pending_gate_is_refused_without_side_effect(h, monkeypatch):
    work_id = _new_run(h)
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    assert h.state(work_id) == ws.READY
    resumes = []
    real_resume = h.queue.resume
    monkeypatch.setattr(h.queue, "resume",
                        lambda session: resumes.append(session) or real_resume(session))
    result = h.tool("work_control")(work_id, "resume", OWNER)
    assert resumes == [] and "error" in result, (resumes, result)


# =====================================================================================
# T12 multi-connection races (deterministic barriers, two independent connections)
# =====================================================================================

class _Barrier:
    """Stops one thread at an exact point until the test releases it."""

    def __init__(self):
        self.reached = threading.Event()
        self.release = threading.Event()

    def hold(self):
        self.reached.set()
        assert self.release.wait(SYNC_TIMEOUT), "barrier never released"


def _run_in_thread(fn):
    box: dict = {}

    def target():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 -- reported to the test
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


def test_red_T12_request_and_park_are_one_atomic_step(h, monkeypatch):
    """G3 instrumentation adaptation: `_insert_approval` now runs INSIDE the
    guarded BEGIN IMMEDIATE transaction that also parks the run, so the hook's
    window is an uncommitted transaction. G2 asserted `not lane_on_in_window`;
    in the window the gate does not exist for any other connection yet (queue
    effects stay outside the transaction by design), so that conjunct is now
    asserted for a VISIBLE gate, and the committed outcome is asserted after
    the window: gate + park together, lane off on the next tick."""
    work_id = h.running_run()
    service2, loop2 = _second_service(h)
    barrier = _Barrier()
    real_insert = h.service.store._insert_approval

    def insert_then_hold(*args, **kwargs):
        row = real_insert(*args, **kwargs)  # G3: inside the guarded transaction
        barrier.hold()
        return row

    monkeypatch.setattr(h.service.store, "_insert_approval", insert_then_hold)
    thread, box = _run_in_thread(lambda: h.service.request_approval(
        work_id, kind="production_deploy", summary="s", requested_by="chatgpt:mcp"))
    assert barrier.reached.wait(SYNC_TIMEOUT)
    # Connection 2 inside the window: a PENDING gate on a run that is not parked.
    seen_state = service2.store.get_run(work_id).state
    seen_pending = service2.store.approvals_for(work_id, pending_only=True)
    loop2.tick()
    lane_on_in_window = h.dispatch_on()
    barrier.release.set()
    thread.join(SYNC_TIMEOUT)
    assert "error" not in box, box
    assert not (seen_pending and seen_state == ws.RUNNING), (seen_state, seen_pending)
    assert not (seen_pending and lane_on_in_window), "dispatch on over a visible PENDING gate"
    # Committed: both halves visible together from connection 2...
    assert service2.store.get_run(work_id).state == ws.WAITING_APPROVAL
    assert service2.store.approvals_for(work_id, pending_only=True)
    loop2.tick()
    assert not h.dispatch_on()  # ...and the lane is off.


def test_red_T12_crash_between_request_and_park_does_not_leave_dispatch_on(h, monkeypatch):
    """Restart: the process dies after the gate insert and before the park
    (simulated by the test wrapper raising at exactly that boundary;
    production source unchanged). A fresh store + coordinator must hold.

    G3 instrumentation adaptation: the boundary is now inside ONE guarded
    transaction, so the crash rolls the gate back (G2's precondition
    `approvals_for(pending_only=True)` being non-empty is unreachable). The
    invariant is asserted as all-or-nothing, and G2's final assertion -- no
    dispatch over a PENDING gate after restart -- is kept after a retry."""
    work_id = h.running_run()
    real_insert = h.service.store._insert_approval

    class Crash(RuntimeError):
        pass

    def insert_then_crash(*args, **kwargs):
        real_insert(*args, **kwargs)
        raise Crash("process died between the two commits")

    monkeypatch.setattr(h.service.store, "_insert_approval", insert_then_crash)
    with pytest.raises(Crash):
        h.service.request_approval(work_id, kind="production_deploy", summary="s",
                                   requested_by="chatgpt:mcp")
    service3, loop3 = _second_service(h)  # restart: new connection, new coordinator
    # Nothing half-done survived: no gate, no orphan audit event, run not parked.
    assert service3.store.approvals_for(work_id) == []
    assert not any(e["kind"] == "approval_requested"
                   for e in service3.store.events_for(work_id))
    assert service3.store.get_run(work_id).state == ws.RUNNING
    h.toggles.clear()
    loop3.tick()
    assert not (service3.store.approvals_for(work_id, pending_only=True) and h.dispatch_on())
    # The retried request after the restart commits gate + park together.
    service3.request_approval(work_id, kind="production_deploy", summary="s",
                              requested_by="chatgpt:mcp")
    assert service3.store.get_run(work_id).state == ws.WAITING_APPROVAL
    loop3.tick()
    assert not h.dispatch_on(), "restarted coordinator keeps dispatch on over a PENDING gate"


def test_red_T12_decision_and_release_are_one_atomic_step(h, monkeypatch):
    """G3 instrumentation adaptation: the decision's "is anything still
    pending" read is now `gate_aggregate(connection=...)` inside the guarded
    transaction (G2 hooked `approvals_for(pending_only=True)`, which the
    release no longer calls). Connection 2's competing request must run in
    its own thread, because it now waits for the write lock instead of
    interleaving; assertions unchanged."""
    work_id = h.running_run()
    first = h.park(work_id)
    service2, loop2 = _second_service(h)
    barrier = _Barrier()
    real_aggregate = h.service.store.gate_aggregate

    def read_then_hold(*args, **kwargs):
        verdict = real_aggregate(*args, **kwargs)
        if kwargs.get("connection") is not None:
            barrier.hold()  # decision written, aggregate read, lock still held
        return verdict

    monkeypatch.setattr(h.service.store, "gate_aggregate", read_then_hold)
    thread, box = _run_in_thread(lambda: _owner_decide(h, first))
    assert barrier.reached.wait(SYNC_TIMEOUT)
    # Connection 2 opens a second gate inside the window.
    thread2, box2 = _run_in_thread(lambda: service2.request_approval(
        work_id, kind="credential_change", summary="new", requested_by="chatgpt:mcp"))
    assert "result" not in box2  # it cannot commit inside connection 1's transaction
    barrier.release.set()
    thread.join(SYNC_TIMEOUT)
    thread2.join(SYNC_TIMEOUT)
    assert "error" not in box, box
    assert "error" not in box2, box2
    second = box2["result"]
    assert second["approval"]["decision"] == ws.APPROVAL_PENDING
    h.toggles.clear()
    loop2.tick()
    assert not h.dispatch_on(), "released into dispatch over a newer PENDING gate"
    assert h.state(work_id) == ws.WAITING_APPROVAL


def test_ctrl_T12_concurrent_decisions_one_winner_and_no_orphan_event(h, monkeypatch):
    """G3 instrumentation adaptation: the owner-policy check now runs before
    the write lock, early enough that G2's `holder["thread"]` (assigned after
    the thread started) raced the hook; the decider thread is identified as
    the only non-main thread instead. Assertions unchanged."""
    work_id = h.running_run()
    approval_id = h.park(work_id, kind="owner_scope", scope=SCOPE)
    service2, _loop2 = _second_service(h)
    barrier = _Barrier()
    real_owner = ws._authorized_owner

    def owner_check(*args, **kwargs):
        caller = sys._getframe(1)
        if threading.current_thread() is not threading.main_thread() \
                and caller.f_code.co_filename.endswith("work_store.py"):
            barrier.hold()  # connection 1 is about to decide, not yet written
        return real_owner(*args, **kwargs)

    monkeypatch.setattr(ws, "_authorized_owner", owner_check)
    thread, box = _run_in_thread(lambda: _owner_decide(h, approval_id))
    assert barrier.reached.wait(SYNC_TIMEOUT)
    winner = _owner_decide(h, approval_id, "REJECTED", service=service2)
    barrier.release.set()
    thread.join(SYNC_TIMEOUT)
    loser = box.get("result")
    assert winner["approval"]["decision"] == ws.APPROVAL_REJECTED
    assert loser.get("code") == "APPROVAL_ALREADY_DECIDED", loser
    decided = [e for e in h.service.store.events_for(work_id) if e["kind"] == "approval_decided"]
    assert len(decided) == 1
    assert h.service.store.get_approval(approval_id)["decision"] == ws.APPROVAL_REJECTED


# =====================================================================================
# T13 disable an already-enabled lane
# =====================================================================================

def test_ctrl_T13_parking_disables_an_enabled_lane(h):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    h.loop.tick()
    assert (LANE, False) in h.toggles and not h.dispatch_on()


@pytest.mark.parametrize("evidence", [_evidence(online=False), _evidence(session_present=False)],
                         ids=["node_offline", "session_missing"])
def test_red_T13_ineligible_lane_that_is_enabled_gets_disabled(h, evidence):
    h.running_run()
    loop = _loop(h.service, lambda: evidence)
    loop.tick()
    assert not h.dispatch_on(), "an ineligible lane stays auto-dispatch enabled"


# =====================================================================================
# T14 evaluator / contract failure
# =====================================================================================

def test_red_T14_eligibility_evidence_failure_disables_an_enabled_lane(h):
    h.running_run()

    def broken_evidence():
        raise RuntimeError("evidence source unavailable")

    loop = _loop(h.service, broken_evidence)
    result = loop.tick()
    assert result["errors"]  # the failure is seen...
    assert not h.dispatch_on(), "...but the enabled lane is left on"


def test_red_T14_contract_evaluation_failure_disables_an_enabled_lane(h, monkeypatch):
    """Injected dependency failure on the disposable service instance only."""
    h.running_run()

    def broken_contract(work_id):
        raise RuntimeError("contract evaluator failed")

    monkeypatch.setattr(h.service, "evaluate_contract", broken_contract)
    result = h.loop.tick()
    assert result["errors"]
    assert not h.dispatch_on(), "contract failure left the enabled lane on"


# =====================================================================================
# T15 disable failure reporting (never fake success)
# =====================================================================================

def test_red_T15_a_failed_disable_is_reported_as_a_failure(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")

    def refusing_setter(session, enabled, *args, **kwargs):
        raise RuntimeError("queue refused the toggle")

    monkeypatch.setattr(h.queue, "set_auto_dispatch", refusing_setter)
    result = h.loop.tick()
    assert h.dispatch_on()  # the lane really is still on
    assert result["errors"], "disable failed silently: tick reports no error"


def test_red_T15_a_non_success_disable_response_is_not_counted_as_disabled(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    monkeypatch.setattr(h.queue, "set_auto_dispatch",
                        lambda session, enabled, *a, **k: {"error": "UNKNOWN_SESSION"})
    result = h.loop.tick()
    assert h.dispatch_on()
    assert LANE not in result["lanes_disabled"], "reported disabled while still enabled"
    assert not any(e["kind"] == "dispatch_toggled" and "disabled" in e["summary"]
                   for e in h.service.store.events_for(work_id))


# =====================================================================================
# T16 shared lane, tick limit
# =====================================================================================

def _two_runs_one_lane(h):
    """run_a holds a gate (WAITING_APPROVAL); run_b is RUNNING; same lane."""
    run_a = h.running_run()
    h.park(run_a)
    run_b = _new_run(h)
    return run_a, run_b


def test_red_T16_a_held_run_vetoes_dispatch_for_its_whole_lane(h):
    run_a, run_b = _two_runs_one_lane(h)
    for _ in range(2):
        h.loop.tick()
    assert h.state(run_a) == ws.WAITING_APPROVAL
    assert (LANE, True) not in h.toggles and not h.dispatch_on(), h.toggles


def test_red_T16_tick_limit_does_not_omit_the_safety_veto(h):
    run_a, run_b = _two_runs_one_lane(h)
    loop = _loop(h.service, max_runs_per_tick=1)
    report = loop.tick()
    seen = [r["work_id"] for r in report["runs"]]
    assert run_a not in seen  # the limit hides the held run...
    assert not h.dispatch_on(), "...and the lane is enabled over its HOLD"


# =====================================================================================
# T17 completion needs aggregate PASS + required tasks; closed findings preserved
# =====================================================================================

@pytest.mark.parametrize("history", ["rejected", "revoked"])
def test_red_T17_completion_requires_an_aggregate_pass(h, history):
    work_id = _new_run(h)
    if history == "rejected":
        gate = h.tool("work_request_approval")(work_id, "production_deploy", "s",
                                               "chatgpt:mcp")["approval"]["approval_id"]
        _owner_decide(h, gate, "REJECTED")
    else:
        gate = h.service.request_approval(work_id, kind="owner_scope", summary="s",
                                          requested_by="chatgpt:mcp",
                                          scope=SCOPE)["approval"]["approval_id"]
        _owner_decide(h, gate)
        h.service.revoke_approval(gate, verified_identity=OWNER, owner_identities=OWNERS)
    h.loop.tick()
    _complete_all(h, work_id)
    h.loop.tick()
    assert h.state(work_id) != ws.COMPLETE, history


def test_ctrl_T17_pending_gate_and_unfinished_task_block_completion(h):
    work_id = h.running_run()
    h.loop.tick()
    assert h.state(work_id) != ws.COMPLETE  # required task not done
    h.park(work_id)
    _complete_all(h, work_id)
    h.loop.tick()
    assert h.state(work_id) == ws.WAITING_APPROVAL


def test_ctrl_T17_closed_findings_still_hold(h):
    work_id = h.running_run()
    other = _new_run(h)
    foreign_task = h.service.store.tasks_for(other)[0]["work_task_id"]
    # P1-03: a task of another run is refused at request and at authorize.
    refused = h.service.request_approval(work_id, kind="owner_scope", summary="s",
                                         requested_by="chatgpt:mcp", scope=SCOPE,
                                         work_task_id=foreign_task)
    assert refused["error"] == "TASK_NOT_IN_RUN"
    assert h.service.authorize(work_id, kind="owner_scope", scope=SCOPE,
                               work_task_id=foreign_task)["code"] == "TASK_NOT_IN_RUN"
    # P1-01: scoped decisions need the configured owner.
    gate = h.park(work_id, kind="owner_scope", scope=SCOPE)
    unconfigured = h.service.decide_approval(gate, decision="APPROVED", decided_by="x",
                                             verified_identity=OWNER)
    assert unconfigured["code"] == "OWNER_POLICY_UNCONFIGURED"
    # P1-02: approvals are never deleted.
    with pytest.raises(Exception):
        with h.service.store._connection:
            h.service.store._connection.execute(
                "DELETE FROM work_approvals WHERE approval_id = ?", (gate,))
    # P2-01: the decision and its event are one record.
    _owner_decide(h, gate)
    assert any(e["kind"] == "approval_decided" and e["detail"].startswith(gate)
               for e in h.service.store.events_for(work_id))
