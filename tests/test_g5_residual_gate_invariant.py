"""G5 residual -- Approval Gate Invariant V1.1, inside existing groups T08/T14/T15.

Exactly the three findings of the independent G5 review (Codex submission
f612419a4e0c4f0d9708080c8e6d0028, CHANGES_REQUIRED on af1619d2):

  P1  list_runs() failure became runs=[] and a lane could still be enabled (T14)
  P1  a status without a boolean auto_dispatch_enabled read as "already off";
      a vetoed disable was skipped or unreported (T15)
  P2  mixed timezone-aware / naive requested_at raised TypeError instead of
      HOLD APPROVAL_CHRONOLOGY_AMBIGUOUS (T08)

Same disposable harness (real MCP, real coordinator, spied queue flag).
"""
from __future__ import annotations

from datetime import datetime

from terminal_mcp import work_store as ws

from tests.test_g2_red_gate_invariant import (  # noqa: F401 -- fixture
    LANE, SCOPE, _new_run, _owner_decide, h)


# -- T08: mixed aware/naive chronology HOLDs instead of raising ------------------------

def test_red_T08_mixed_timezone_history_holds(h, monkeypatch):
    real_now = ws._utcnow
    clock = {"now": lambda: datetime(2026, 12, 10, 12, 0, 0)}  # naive, as a legacy row
    monkeypatch.setattr(ws, "_utcnow", lambda: clock["now"]())
    work_id = _new_run(h)
    first = h.service.request_approval(work_id, kind="owner_scope", summary="s",
                                       requested_by="chatgpt:mcp", scope=SCOPE)
    clock["now"] = real_now  # every later row is timezone-aware
    _owner_decide(h, first["approval"]["approval_id"], "REJECTED")
    second = h.service.request_approval(work_id, kind="owner_scope", summary="again",
                                        requested_by="chatgpt:mcp", scope=SCOPE)
    assert "approval" in second, second
    _owner_decide(h, second["approval"]["approval_id"])
    verdict = h.service.authorize(work_id, kind="owner_scope", scope=SCOPE)
    assert (verdict["verdict"], verdict["code"]) == ("HOLD", "APPROVAL_CHRONOLOGY_AMBIGUOUS")
    aggregate = h.service.store.gate_aggregate(work_id)
    assert (aggregate["verdict"], aggregate["code"]) == \
        (ws.GATE_HOLD, "APPROVAL_CHRONOLOGY_AMBIGUOUS")
    assert not h.enabled_after_tick()


def test_ctrl_T08_naive_only_history_still_orders(h, monkeypatch):
    """Control: a consistent (all-naive) history is ordered, not made ambiguous."""
    stamps = iter([datetime(2026, 12, 10, 12, 0, 0), datetime(2026, 12, 10, 12, 0, 5)])
    rows = [{"requested_at": next(stamps).isoformat(), "id": i} for i in range(2)]
    newest, ambiguous = ws._newest(rows)
    assert (newest["id"], ambiguous) == (1, False)


# -- T14: an unknown run enumeration never enables, and turns an enabled lane off ------

def test_red_T14_run_list_failure_never_enables_an_eligible_lane(h, monkeypatch):
    _new_run(h)  # READY, eligible: a normal tick would enable LANE

    def broken_list_runs(*args, **kwargs):
        raise RuntimeError("run enumeration unavailable")

    monkeypatch.setattr(h.service.store, "list_runs", broken_list_runs)
    result = h.loop.tick()
    assert any(e.startswith("list_runs:") for e in result["errors"])
    assert (LANE, True) not in h.toggles, h.toggles
    assert not h.dispatch_on()
    assert LANE not in result["lanes_enabled"]


def test_red_T14_run_list_failure_disables_an_enabled_lane(h, monkeypatch):
    h.running_run()  # LANE enabled
    assert h.dispatch_on()

    def broken_list_runs(*args, **kwargs):
        raise RuntimeError("run enumeration unavailable")

    monkeypatch.setattr(h.service.store, "list_runs", broken_list_runs)
    result = h.loop.tick()
    assert any(e.startswith("list_runs:") for e in result["errors"])
    assert not h.dispatch_on(), "enabled lane left on although this tick evaluated no run"


# -- T15: a vetoed disable is attempted and confirmed, never assumed -------------------

def test_red_T15_missing_status_field_is_not_already_disabled(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    real_status = h.queue.status
    incomplete = {"on": True}

    def status(session, *args, **kwargs):
        out = real_status(session, *args, **kwargs)
        if session == LANE and incomplete["on"] and isinstance(out, dict):
            out = {k: v for k, v in out.items() if k != "auto_dispatch_enabled"}
        return out

    monkeypatch.setattr(h.queue, "status", status)
    result = h.loop.tick()
    incomplete["on"] = False
    assert (LANE, False) in h.toggles, "veto required a disable; none was attempted"
    assert not h.dispatch_on()
    # The readback could not confirm it, so it must not be reported as a clean disable.
    assert any(e.startswith(f"dispatch:{LANE}:disable:") for e in result["errors"])


def test_red_T15_readback_without_status_field_is_not_a_confirmed_disable(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    after_setter = {"on": False}

    def ignored_setter(session, enabled, *args, **kwargs):
        after_setter["on"] = True
        return {"session": session}  # the queue silently ignores the toggle

    monkeypatch.setattr(h.queue, "set_auto_dispatch", ignored_setter)
    real_status = h.queue.status

    def status(session, *args, **kwargs):
        out = real_status(session, *args, **kwargs)
        if session == LANE and after_setter["on"] and isinstance(out, dict):
            out = {k: v for k, v in out.items() if k != "auto_dispatch_enabled"}  # readback
        return out

    monkeypatch.setattr(h.queue, "status", status)
    result = h.loop.tick()
    assert LANE not in result["lanes_disabled"], "unconfirmed disable counted as success"
    assert any(e.startswith(f"dispatch:{LANE}:disable:") for e in result["errors"])


def test_red_T15_no_queue_during_vetoed_disable_is_reported(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    monkeypatch.setattr(h.service, "queue", None)
    result = h.loop.tick()
    assert any(e == f"dispatch:{LANE}:disable:NO_QUEUE" for e in result["errors"]), \
        result["errors"]


def test_ctrl_T15_status_unavailable_during_disable_still_attempts_and_verifies(h, monkeypatch):
    work_id = h.running_run()
    h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    real_status = h.queue.status
    down = {"on": True}

    def status(session, *args, **kwargs):
        if session == LANE and down["on"]:
            raise RuntimeError("queue status unavailable")
        return real_status(session, *args, **kwargs)

    monkeypatch.setattr(h.queue, "status", status)
    result = h.loop.tick()
    down["on"] = False
    assert (LANE, False) in h.toggles
    assert any(e.startswith(f"dispatch:{LANE}:disable:READBACK_") for e in result["errors"])
