"""G1.1: re-admission is wired to the controller's real create-session admission.

Fixture/integration evidence only: temp state dirs, fake panes, a recording
create_session. No live session is created or sent to.
"""
from __future__ import annotations

import threading

import pytest

from terminal_mcp import direct_task as dt_module
from terminal_mcp.direct_task import (TASK_ID_PLACEHOLDER, DirectTaskStore,
                                      DirectTaskSupervisor)
from terminal_mcp.direct_task_admission import make_recovery_admitter, recovery_session_name


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


class Fleet:
    def __init__(self):
        self.live: set[str] = set()
        self.sent: list[tuple[str, str, str]] = []
        self.busy: dict[str, int] = {}
        self.out: dict[str, list[str]] = {}
        self.agent = "claude"

    def send(self, target, text, key):
        if target not in self.live:
            return {"status": "NOT_SENT", "reason": "session missing"}
        self.sent.append((target, text, key))
        self.out.setdefault(target, []).append(f"> {text}")
        self.busy[target] = 2
        return {"status": "SUBMIT_CONFIRMED"}

    def status(self, target):
        if target not in self.live:
            return {"error": "SESSION_NOT_FOUND"}
        if self.busy.get(target):
            self.busy[target] -= 1
            return {"state": "RUNNING", "reason": f"{self.agent} spinner"}
        return {"state": "IDLE",
                "reason": f"{self.agent} is back at its composer; current command is {self.agent!r}"}

    def tail(self, target, lines):
        return {"output": "\n".join(self.out.get(target, [])[-lines:] + ["❯ "])}


class Controller:
    """Records terminal_create_session calls with the controller's contract."""

    def __init__(self, fleet, *, result=None, errors=None):
        self.fleet, self.calls, self.result, self.errors = fleet, [], result, list(errors or [])
        self.made: set[str] = set()
        self.lock = threading.Lock()

    def terminal_create_session(self, name, agent_type="shell", cwd=None, **kw):
        with self.lock:
            self.calls.append({"name": name, "agent_type": agent_type, "cwd": cwd, **kw})
            if self.errors:
                return {"error": self.errors.pop(0), "reason": "fixture"}
            if name in self.made:
                return {"error": "SESSION_ALREADY_EXISTS", "session": name, "node_id": "dell-linux"}
            if self.result is not None:
                return self.result
            self.made.add(name)
            self.fleet.live.add(f"dell-linux/{name}")
            return {"session": name, "node_id": "dell-linux", "state": "READY"}


def _sup(tmp_path, fleet, clock, controller):
    return DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=fleet.send,
                                status=fleet.status, tail=fleet.tail, clock=clock, settle_seconds=5,
                                admit=make_recovery_admitter(controller.terminal_create_session))


def _lose(sup, clock, target="dell-linux/gone", key="k", agent="claude"):
    started = sup.start(target, text=f"work {TASK_ID_PLACEHOLDER}", mode="agent", idempotency_key=key)
    tid = started["task"]["task_id"]
    sup.store.update(tid, agent=agent)  # the CLI had been observed before the loss
    for _ in range(40):
        clock.now += 70
        sup.tick()
    return tid


# W01 the real mcp_app entrypoint wires admit to controller.terminal_create_session.
def test_w01_mcp_app_wires_admit_to_controller_create_session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TERMINAL_MCP_AUDIT_DB", str(tmp_path / "audit.db"))
    captured = {}
    real = dt_module.DirectTaskSupervisor

    class Capture(real):
        def __init__(self, *a, **kw):
            captured.update(kw)
            super().__init__(*a, **kw)

    monkeypatch.setattr(dt_module, "DirectTaskSupervisor", Capture)
    from terminal_mcp import mcp_app
    from terminal_mcp.controller import ControllerService
    calls = []
    monkeypatch.setattr(ControllerService, "terminal_create_session",
                        lambda self, *a, **kw: calls.append((a, kw)) or {"error": "NO_ELIGIBLE_NODE"})
    mcp_app.build_mcp()
    admit = captured.get("admit")
    assert callable(admit)
    decision = admit({"task_id": "dt_0123456789abcdef", "target": "dell-linux/old", "mode": "agent",
                      "agent": "claude", "dispatches": 0, "input_sent_at": None})
    assert decision["status"] == "PENDING" and decision["reason"].startswith("NO_ELIGIBLE_NODE")
    assert calls and calls[0][0][:2] == ("recover-0123456789abcdef", "claude")
    assert calls[0][1]["grant_mode"] == "none" and calls[0][1]["node"] == "dell-linux"


# W02 create path: real admission called once, successor dispatched; three receipts distinct.
def test_w02_create_replacement_then_dispatch_and_receipts(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, clock)
    view = sup.get(tid, refresh=False)["task"]["recovery"]
    assert view["readmission"].startswith("ADMITTED:")
    assert view["admission"]["created"] is True and view["admission"]["state"] == "READY"
    succ = view["successor"]
    assert succ["target"] == f"dell-linux/{recovery_session_name(tid)}"
    assert succ["input_sent"] is True
    assert isinstance(succ["execution_confirmed"], bool)
    assert len(ctl.calls) == 1 and ctl.calls[0]["grant_mode"] == "none"
    assert ctl.calls[0]["cwd"] is None and ctl.calls[0]["requested_by"] == "direct-task-recovery"
    assert {t for t, *_ in fleet.sent} == {succ["target"]}


# W03 never takes over another session: only this task's own recovery name is reused.
def test_w03_only_own_recovery_session_is_reused(tmp_path):
    fleet, clock = Fleet(), Clock()
    fleet.live.add("dell-linux/someone-else-idle")
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, clock)
    assert all(c["name"] == recovery_session_name(tid) for c in ctl.calls)
    assert not [s for s in fleet.sent if s[0] == "dell-linux/someone-else-idle"]


# W04 capacity / node rejection: same node, then auto once; then durable PENDING reason.
def test_w04_capacity_rejection_is_bounded_pending(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, errors=["NODE_OVERLOADED", "NO_ELIGIBLE_NODE"])
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, clock)
    assert [c["node"] for c in ctl.calls] == ["dell-linux", "auto"]
    rec = sup.get(tid, refresh=False)["task"]["recovery"]
    assert rec["readmission"].startswith("PENDING:1:NO_ELIGIBLE_NODE")
    assert rec["class"] == "AI_RESOLVABLE" and rec["admin"] is None
    sup.readmit(sup.store.get(tid))
    assert len(ctl.calls) == 2 and fleet.sent == []


# W05 create returns a non-usable state (permission/startup block): no dispatch, reason kept.
def test_w05_blocked_create_is_not_admitted(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, result={"session": "x", "node_id": "dell-linux",
                                    "state": "BLOCKED_PERMISSION", "reason": "owner approval"})
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, clock)
    assert sup.get(tid, refresh=False)["task"]["recovery"]["readmission"].startswith(
        "PENDING:1:CREATE_BLOCKED_PERMISSION")
    assert fleet.sent == []


# W06 concurrent duplicate admission (check-before-create race): one session, one successor.
def test_w06_concurrent_admission_one_session_one_successor(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    sup._admit = None  # fail first, then race two admitting supervisors on the same store
    tid = _lose(sup, clock)
    sup.store.set_meta(f"recovery_readmit:{tid}", "")
    a = _sup(tmp_path, fleet, clock, ctl)
    b = _sup(tmp_path, fleet, clock, ctl)
    out = []
    threads = [threading.Thread(target=lambda s=s: out.append(s.readmit(s.store.get(tid))))
               for s in (a, b)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(ctl.made) == 1
    successors = {r.get("successor") for r in out}
    assert len(successors) == 1 and None not in successors
    assert len({k.split(":")[1] for *_, k in fleet.sent}) == 1


# W07 uncertain effect: the adapter refuses even if asked directly; never creates.
def test_w07_uncertain_effect_never_admitted():
    calls = []
    admit = make_recovery_admitter(lambda *a, **kw: calls.append(a) or {})
    out = admit({"task_id": "dt_0123456789abcdef", "target": "n/s", "mode": "agent",
                 "agent": "claude", "dispatches": 1, "input_sent_at": 5.0})
    assert out["status"] == "REFUSED" and calls == []


# W08 unknown agent type: AI-owned PENDING with reason, no create, not ADMIN_BLOCKED.
def test_w08_unknown_agent_type_pending_without_create(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, clock, agent=None)
    rec = sup.get(tid, refresh=False)["task"]["recovery"]
    assert rec["readmission"].startswith("PENDING:1:AGENT_TYPE_UNKNOWN")
    assert rec["class"] == "AI_RESOLVABLE" and ctl.calls == []


@pytest.mark.parametrize("bad", [{"error": "ACCESS_DENIED"}, {"error": "CWD_NOT_ALLOWED"}])
# W09 authorization refusals from the admission path are recorded, never bypassed.
def test_w09_authorization_refusal_recorded_no_fallback(tmp_path, bad):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, errors=[bad["error"]])
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, clock)
    assert len(ctl.calls) == 1  # not a node error: no auto-placement retry
    assert sup.get(tid, refresh=False)["task"]["recovery"]["readmission"].startswith(
        f"PENDING:1:{bad['error']}")
    assert fleet.sent == []
