"""G3 supplement -- Approval Gate Invariant V1.1, inside the existing groups.

Bounded additions for behaviour the 41 sealed G2 cases do not reach on their
own. Same disposable harness (real MCP, real coordinator, spied queue flag);
no live data, no real dispatch.
"""
from __future__ import annotations

from datetime import datetime, timezone

from terminal_mcp import work_store as ws

from tests.test_g2_red_gate_invariant import (  # noqa: F401 -- fixture
    LANE, OWNER, SCOPE, _loop, _new_run, _owner_decide, h)


# -- T08: history that cannot be ordered HOLDs; nothing is guessed -----------------------

def test_ctrl_T08_unorderable_gate_history_holds(h, monkeypatch):
    frozen = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ws, "_utcnow", lambda: frozen)  # two rows, one timestamp
    work_id = _new_run(h)
    first = h.service.request_approval(work_id, kind="owner_scope", summary="s",
                                       requested_by="chatgpt:mcp", scope=SCOPE)
    _owner_decide(h, first["approval"]["approval_id"], "REJECTED")
    second = h.service.request_approval(work_id, kind="owner_scope", summary="again",
                                        requested_by="chatgpt:mcp", scope=SCOPE)
    _owner_decide(h, second["approval"]["approval_id"])  # same requested_at as `first`
    verdict = h.service.authorize(work_id, kind="owner_scope", scope=SCOPE)
    assert (verdict["verdict"], verdict["code"]) == ("HOLD", "APPROVAL_CHRONOLOGY_AMBIGUOUS")
    aggregate = h.service.store.gate_aggregate(work_id)
    assert (aggregate["verdict"], aggregate["code"]) == \
        (ws.GATE_HOLD, "APPROVAL_CHRONOLOGY_AMBIGUOUS")
    again = h.service.request_approval(work_id, kind="owner_scope", summary="3rd",
                                       requested_by="chatgpt:mcp", scope=SCOPE)
    assert again["error"] == "APPROVAL_CHRONOLOGY_AMBIGUOUS"
    assert not h.enabled_after_tick()


# -- T11: a gate opened before planning keeps the run out of READY until decided ---------

def test_ctrl_T11_gate_before_planning_needs_the_owner_then_resume(h):
    run = h.service.store.create_run(title="T", goal="G", lane=LANE)
    gate = h.service.request_approval(run.work_id, kind="production_deploy", summary="s",
                                      requested_by="chatgpt:mcp")
    planned = h.service.plan(run.work_id, [{"title": "a", "prompt": "do a"}])
    assert planned["error"] == "APPROVAL_GATE_NOT_PASS"
    assert h.state(run.work_id) == ws.PLANNING
    assert h.service.control(run.work_id, "resume")["error"] == "RESUME_REFUSED"
    _owner_decide(h, gate["approval"]["approval_id"])
    assert h.service.control(run.work_id, "resume")["work"]["state"] == ws.READY
    assert h.enabled_after_tick()


# -- T15: a toggle is success only when the queue confirms it ---------------------------

def test_ctrl_T15_a_silent_no_op_disable_is_a_readback_failure(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    monkeypatch.setattr(h.queue, "set_auto_dispatch",
                        lambda session, enabled, *a, **k: {"session": session})  # ignored
    result = h.loop.tick()
    assert h.dispatch_on()
    assert LANE not in result["lanes_disabled"]
    assert any("READBACK_MISMATCH" in e for e in result["errors"])


def test_ctrl_T15_an_unknown_lane_status_never_enables(h, monkeypatch):
    _new_run(h)
    real_status = h.queue.status

    def status(session, *args, **kwargs):
        if session == LANE:
            raise RuntimeError("queue status unavailable")
        return real_status(session, *args, **kwargs)

    monkeypatch.setattr(h.queue, "status", status)
    result = h.loop.tick()
    assert (LANE, True) not in h.toggles
    assert any(e.startswith(f"dispatch:{LANE}:enable:") for e in result["errors"])


# -- T16: another run's HOLD on a shared lane also refuses a resume ---------------------

def test_ctrl_T16_resume_is_refused_while_another_run_holds_the_shared_lane(h, monkeypatch):
    held = h.running_run()
    h.park(held)
    other = _new_run(h)
    h.service.control(other, "pause")
    resumes = []
    real_resume = h.queue.resume
    monkeypatch.setattr(h.queue, "resume",
                        lambda session: resumes.append(session) or real_resume(session))
    refused = h.service.control(other, "resume", actor=OWNER)
    assert (refused["error"], refused["code"]) == ("RESUME_REFUSED", "LANE_VETOED")
    assert resumes == [] and h.state(other) == ws.PAUSED
    assert not h.enabled_after_tick()
    loop = _loop(h.service, max_runs_per_tick=1)
    loop.tick()
    assert not h.dispatch_on()
