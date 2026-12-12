"""Recovery re-admission through the controller's create-session admission.

G1.2 closes the G1.1 independent-review P1s: name collision is not ownership,
payload-bound successor, fenced create, crash/resume by recorded identity,
original cwd/node/agent context, and readiness before the first send.

Fixture/integration evidence only: temp state dirs, a simulated controller
(create_session + ownership registry), fake panes. No live session is created.
"""
from __future__ import annotations

import threading

import pytest

from terminal_mcp import direct_task as dt_module
from terminal_mcp.direct_task import (TASK_ID_PLACEHOLDER, DirectTaskStore,
                                      DirectTaskSupervisor)
from terminal_mcp.direct_task_admission import make_recovery_admitter, recovery_session_name

NODE = "dell-linux"
CWD = "/home/dell/workspace/.worktrees/some-lane"


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


class Fleet:
    """Panes by target. A pane reports its agent, state and cwd."""

    def __init__(self):
        self.panes: dict[str, dict] = {}
        self.sent: list[tuple[str, str, str]] = []

    def add(self, target, agent="claude", cwd=CWD, state="IDLE"):
        self.panes[target] = {"agent": agent, "cwd": cwd, "state": state, "busy": 0, "out": []}

    def send(self, target, text, key):
        pane = self.panes.get(target)
        if pane is None:
            return {"status": "NOT_SENT", "reason": "session missing"}
        self.sent.append((target, text, key))
        pane["out"].append(f"> {text}")
        pane["busy"] = 2
        return {"status": "SUBMIT_CONFIRMED"}

    def status(self, target):
        pane = self.panes.get(target)
        if pane is None:
            return {"error": "SESSION_NOT_FOUND"}
        agent = pane["agent"]
        if pane["busy"]:
            pane["busy"] -= 1
            return {"state": "RUNNING", "reason": f"{agent} spinner", "cwd": pane["cwd"]}
        return {"state": pane["state"], "cwd": pane["cwd"],
                "reason": f"{agent} is back at its composer; current command is {agent!r}"}

    def tail(self, target, lines):
        pane = self.panes.get(target) or {"out": []}
        return {"output": "\n".join(pane["out"][-lines:] + ["❯ "])}


class Controller:
    """Simulated controller: create_session + ownership registry contract."""

    def __init__(self, fleet, *, errors=None, state="READY", pane_agent=None, node=NODE,
                 crash_after_create=False):
        self.fleet, self.errors, self.state = fleet, list(errors or []), state
        self.pane_agent, self.node, self.crash = pane_agent, node, crash_after_create
        self.calls: list[dict] = []
        self.rows: dict[tuple[str, str], dict] = {}
        self.lock = threading.Lock()
        self.generation = 0

    def terminal_create_session(self, name, agent_type="shell", cwd=None, **kw):
        with self.lock:
            self.calls.append({"name": name, "agent_type": agent_type, "cwd": cwd, **kw})
            if self.errors:
                return {"error": self.errors.pop(0), "reason": "fixture"}
            if (name, self.node) in self.rows or any(n == name for n, _ in self.rows):
                return {"error": "SESSION_ALREADY_EXISTS", "session": name, "node_id": self.node}
            self.generation += 1
            row = {"state": "ACTIVE", "generation": self.generation,
                   "instance_id": f"$9@{self.generation}"}
            self.rows[(name, self.node)] = row
            self.fleet.add(f"{self.node}/{name}", agent=self.pane_agent or agent_type, cwd=cwd)
            if self.crash:
                self.crash = False
                raise RuntimeError("controller crashed after create")
            return {"session": name, "node_id": self.node, "state": self.state,
                    "ownership": {"node_id": self.node, **row}}

    def ownership_get(self, session, node_id):
        return self.rows.get((session, node_id))

    #: Read-only node repo evidence by cwd; None = the node cannot answer.
    repos: dict = {}

    def repo(self, node_id, cwd):
        if self.repos is None:
            return None
        return self.repos.get(cwd, {"exists": True, "repo_valid": True, "clean": True,
                                    "status_lines": [], "head": "a" * 40, "branch": "feat/lane"})


def _admitter(ctl, allowed=True):
    kw = {"ownership": ctl.ownership_get, "input_allowed": lambda name: allowed,
          "repo_probe": ctl.repo}
    # Older signatures are tried in turn so a RED run against an earlier
    # candidate exercises that candidate's real behavior, not a TypeError.
    for drop in ((), ("repo_probe",), ("repo_probe", "ownership", "input_allowed")):
        try:
            return make_recovery_admitter(ctl.terminal_create_session,
                                          **{k: v for k, v in kw.items() if k not in drop})
        except TypeError:
            continue
    raise AssertionError("no compatible make_recovery_admitter signature")


def _sup(tmp_path, fleet, clock, ctl, allowed=True):
    kw = {"admit": _admitter(ctl, allowed)}
    try:
        return DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=fleet.send,
                                    status=fleet.status, tail=fleet.tail, clock=clock,
                                    settle_seconds=5, repo_probe=ctl.repo, **kw)
    except TypeError:  # pre-G1.3 signature (RED baseline)
        return DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=fleet.send,
                                    status=fleet.status, tail=fleet.tail, clock=clock,
                                    settle_seconds=5, **kw)


def _ticks(sup, clock, n=40, step=70.0):
    for _ in range(n):
        clock.now += step
        sup.tick()


def _lose(sup, fleet, clock, *, observe=True, key="k", target=f"{NODE}/orig"):
    """Original observed (agent + cwd pinned) while BUSY, then lost before any send."""
    if observe:
        fleet.add(target)
        fleet.panes[target]["state"] = "RUNNING"
        fleet.panes[target]["busy"] = 10**6  # never idle -> nothing is sent
    started = sup.start(target, text=f"work {TASK_ID_PLACEHOLDER}", mode="agent", idempotency_key=key)
    tid = started["task"]["task_id"]
    _ticks(sup, clock, n=2, step=3)
    fleet.panes.pop(target, None)
    sup.store.update(tid, agent="claude")
    for _ in range(60):  # until the original fails; then stop (successor not aged)
        clock.now += 70.0
        sup.tick()
        if sup.store.get(tid)["state"] == "FAILED":
            break
    assert sup.store.get(tid)["state"] == "FAILED"
    assert sup.store.get(tid)["dispatches"] == 0
    return tid


def _rec(sup, tid):
    return sup.get(tid, refresh=False)["task"]["recovery"]


# B01 name collision is never ownership proof (foreign same-name session).
def test_b01_foreign_same_name_session_is_not_admitted(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid_probe = "dt_" + "0" * 16
    # someone else already holds a session under the name this task will want
    real_start = sup.start

    def start_and_squat(*a, **kw):
        out = real_start(*a, **kw)
        task_id = (out.get("task") or {}).get("task_id")
        if task_id and not kw.get("idempotency_key", "").startswith(("dt-recovery:", "k:readmit")):
            ctl.rows[(recovery_session_name(task_id), NODE)] = {
                "state": "ACTIVE", "generation": 99, "instance_id": "$1@1"}
            fleet.add(f"{NODE}/{recovery_session_name(task_id)}")
        return out

    sup.start = start_and_squat
    tid = _lose(sup, fleet, clock)
    assert tid != tid_probe
    assert not _rec(sup, tid)["readmission"].startswith("ADMITTED")
    assert fleet.sent == []


# B02 successor dedup is payload-bound: an occupied key with another payload is refused.
def test_b02_occupied_successor_key_with_other_payload_is_not_admitted(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = None
    real_start = sup.start

    def start_and_occupy(*a, **kw):
        nonlocal tid
        out = real_start(*a, **kw)
        if tid is None and out.get("task"):
            tid = out["task"]["task_id"]
            for key in (f"dt-recovery:{tid}", "k:readmit-1"):
                fleet.add(f"{NODE}/unrelated-{key[-4:]}")
                real_start(f"{NODE}/unrelated-{key[-4:]}", text="UNRELATED PAYLOAD", mode="agent",
                           idempotency_key=key)
        return out

    sup.start = start_and_occupy
    tid = None
    _lose(sup, fleet, clock)
    rec = _rec(sup, tid)
    assert not rec["readmission"].startswith("ADMITTED")


# B03 crash after controller create, before durable evidence: no second create, no send.
def test_b03_crash_between_create_and_persist_is_not_retried_blindly(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, crash_after_create=True)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    sup.readmit(sup.store.get(tid))
    sup.readmit(sup.store.get(tid))
    assert len(ctl.calls) == 1
    assert not _rec(sup, tid)["readmission"].startswith("ADMITTED")
    assert fleet.sent == []


# B04 crash after evidence is durable: resume re-verifies the SAME identity, no new create.
def test_b04_resume_after_recorded_identity_reverifies_and_dispatches_once(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    real_start, crashed = sup.start, []

    def crash_once(*a, **kw):
        if str(kw.get("idempotency_key", "")).startswith("dt-recovery:") and not crashed:
            crashed.append(1)
            raise RuntimeError("crash before successor persisted")
        return real_start(*a, **kw)

    sup.start = crash_once
    tid = _lose(sup, fleet, clock)
    out = sup.readmit(sup.store.get(tid))
    assert out["status"] == "ADMITTED" and len(ctl.calls) == 1
    _ticks(sup, clock, n=3, step=3)
    assert len({k.split(":")[1] for *_, k in fleet.sent}) == 1


# B05 stale incarnation: recorded identity no longer current -> PENDING, no send.
def test_b05_replaced_incarnation_is_identity_unverified(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    real_start, crashed = sup.start, []

    def crash_once(*a, **kw):
        if str(kw.get("idempotency_key", "")).startswith("dt-recovery:") and not crashed:
            crashed.append(1)
            for row in ctl.rows.values():
                row["generation"] += 1  # recreated under the same name meanwhile
            raise RuntimeError("crash")
        return real_start(*a, **kw)

    sup.start = crash_once
    tid = _lose(sup, fleet, clock)
    out = sup.readmit(sup.store.get(tid))
    assert out["status"] == "PENDING" and out["reason"].startswith("IDENTITY_UNVERIFIED")
    assert fleet.sent == []


# B06 original cwd and node are carried to the replacement.
def test_b06_original_cwd_and_node_preserved(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    _lose(sup, fleet, clock)
    assert ctl.calls and ctl.calls[0]["cwd"] == CWD and ctl.calls[0]["node"] == NODE
    assert all(c["node"] == NODE for c in ctl.calls)


# B07 context never observed -> no create, AI-owned PENDING CONTEXT_UNKNOWN.
def test_b07_unobserved_context_is_pending_without_create(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock, observe=False)
    rec = _rec(sup, tid)
    assert ctl.calls == []
    assert rec["readmission"].startswith("PENDING:1:CONTEXT_UNKNOWN")
    assert rec["class"] == "AI_RESOLVABLE" and rec["admin"] is None


# B08 context changed between observations -> ambiguous -> no create.
def test_b08_ambiguous_context_fails_closed(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    target = f"{NODE}/orig"
    fleet.add(target, state="RUNNING")
    fleet.panes[target]["busy"] = 10**6
    tid = sup.start(target, text="x", mode="agent", idempotency_key="k8")["task"]["task_id"]
    _ticks(sup, clock, n=2, step=3)
    fleet.panes[target]["cwd"] = "/home/dell/workspace/other-repo"
    _ticks(sup, clock, n=2, step=3)
    fleet.panes.pop(target)
    _ticks(sup, clock)
    assert ctl.calls == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_AMBIGUOUS")


# B09 CREATED is not READY: zero send until the expected agent is idle at its composer.
def test_b09_no_send_before_verified_agent_readiness(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, state="CREATED", pane_agent="shell")
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    rec = _rec(sup, tid)
    assert rec["readmission"].startswith("ADMITTED")
    succ_target = rec["successor"]["target"]
    _ticks(sup, clock, n=1, step=3)
    assert fleet.sent == []
    assert sup.store.get(rec["successor"]["task_id"])["wait_reason"] == "READINESS_UNVERIFIED"
    fleet.panes[succ_target]["agent"] = "claude"  # the CLI finished starting
    _ticks(sup, clock, n=2, step=3)
    assert [t for t, *_ in fleet.sent][:1] == [succ_target]


# B10 permission: a name the policy will not accept input for is never created.
def test_b10_input_not_authorized_creates_nothing(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl, allowed=False)
    tid = _lose(sup, fleet, clock)
    assert ctl.calls == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:INPUT_NOT_AUTHORIZED")


# B11 concurrent admission: claim fence -> one create, one successor.
def test_b11_concurrent_readmit_single_create_single_successor(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    sup = _sup(tmp_path, fleet, clock, ctl)
    sup._admit = None
    tid = _lose(sup, fleet, clock)
    for key in (f"recovery_claim:{tid}", f"recovery_readmit:{tid}"):
        with sup.store._connection() as connection:
            connection.execute("DELETE FROM direct_task_meta WHERE key = ?", (key,))
    racers = [_sup(tmp_path, fleet, clock, ctl) for _ in range(4)]
    out = []
    threads = [threading.Thread(target=lambda s=s: out.append(s.readmit(s.store.get(tid))))
               for s in racers]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(ctl.calls) == 1
    assert len({r.get("successor") for r in out if r["status"] == "ADMITTED"}) == 1


# B12 created on another node than the original context -> not admitted.
def test_b12_cross_node_creation_is_refused(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, node="hp-linux")
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    assert not _rec(sup, tid)["readmission"].startswith("ADMITTED")
    assert fleet.sent == []


# B13 uncertain effect: the adapter refuses even if asked directly; never creates.
def test_b13_uncertain_effect_never_admitted():
    calls = []
    admit = make_recovery_admitter(lambda *a, **kw: calls.append(a) or {})
    out = admit({"task_id": "dt_0123456789abcdef", "target": "n/s", "mode": "agent",
                 "agent": "claude", "dispatches": 1, "input_sent_at": 5.0})
    assert out["status"] == "REFUSED" and calls == []


@pytest.mark.parametrize("code", ["ACCESS_DENIED", "CWD_NOT_ALLOWED", "NODE_OVERLOADED"])
# B14 admission refusals are recorded once; no fallback placement, no bypass.
def test_b14_refusal_recorded_no_fallback(tmp_path, code):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet, errors=[code])
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    sup.readmit(sup.store.get(tid))
    assert len(ctl.calls) == 1
    assert _rec(sup, tid)["readmission"].split(":", 2)[2].startswith(code)
    assert fleet.sent == []


# W01 the real mcp_app entrypoint wires admit to the controller's create + ownership.
def test_w01_mcp_app_wires_admit_to_controller(tmp_path, monkeypatch):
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
    evidence = {"exists": True, "repo_valid": True, "clean": True, "status_lines": [],
                "head": "c" * 40, "branch": "feat/lane"}
    monkeypatch.setattr(ControllerService, "node_repo_evidence",
                        lambda self, node_id, cwd: dict(evidence))
    mcp_app.build_mcp()
    admit = captured["admit"]
    assert captured["repo_probe"](NODE, CWD)["head"] == "c" * 40
    task = {"task_id": "dt_0123456789abcdef", "target": f"{NODE}/old", "mode": "agent",
            "agent": "claude", "dispatches": 0, "input_sent_at": None,
            "recovery_context": {"cwd": CWD, "agent": "claude", "node": NODE,
                                 "repo": {"repo_valid": True, "head": "c" * 40,
                                          "branch": "feat/lane", "clean": True,
                                          "status_lines": []}}}
    decision = admit(task)
    # the static policy in an empty test config denies input -> nothing created
    assert decision["status"] == "PENDING"
    assert decision["reason"].startswith(("INPUT_NOT_AUTHORIZED", "NO_ELIGIBLE_NODE"))
    if calls:
        assert calls[0][0] == ("recover-0123456789abcdef", "claude", CWD)
        assert calls[0][1]["grant_mode"] == "none" and calls[0][1]["node"] == NODE
    assert callable(getattr(admit, "verify", None))
    assert admit.verify({"session": "recover-0123456789abcdef", "node_id": NODE,
                         "instance_id": "$1@1", "generation": 1}) is False


# B15 same path, different commit at admission -> CONTEXT_CHANGED, nothing created.
def test_b15_head_changed_at_same_path_is_not_admitted(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    ctl.repos = {}
    sup = _sup(tmp_path, fleet, clock, ctl)
    target = f"{NODE}/orig"
    fleet.add(target, state="RUNNING")
    fleet.panes[target]["busy"] = 10**6
    tid = sup.start(target, text="x", mode="agent", idempotency_key="k15")["task"]["task_id"]
    for _ in range(3):
        clock.now += 3
        sup.tick()
    # the worktree at the SAME path is now checked out at another commit
    ctl.repos = {CWD: {"exists": True, "repo_valid": True, "clean": True, "status_lines": [],
                       "head": "b" * 40, "branch": "feat/lane"}}
    fleet.panes.pop(target)
    for _ in range(60):
        clock.now += 70
        sup.tick()
        if sup.store.get(tid)["state"] == "FAILED":
            break
    assert ctl.calls == [] and fleet.sent == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_CHANGED")


# B16 node cannot prove the repository at admission -> CONTEXT_UNVERIFIED, nothing created.
def test_b16_repo_evidence_unavailable_at_admission(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    ctl.repos = {}
    sup = _sup(tmp_path, fleet, clock, ctl)
    real_readmit = sup.readmit

    def readmit(task):
        ctl.repos = None  # node agent stopped answering repo evidence
        return real_readmit(task)

    sup.readmit = readmit
    tid = _lose(sup, fleet, clock)
    assert ctl.calls == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_UNVERIFIED")


# B17 no repository snapshot could be pinned for the original -> never admitted.
def test_b17_no_pinned_repo_snapshot_is_unverified(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    ctl.repos = None
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    assert ctl.calls == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_UNVERIFIED")


def _run_with_repo_change(tmp_path, change):
    """Pin a clean repo on the original, apply `change` to the node's answer, lose the target."""
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    ctl.repos = {}
    sup = _sup(tmp_path, fleet, clock, ctl)
    target = f"{NODE}/orig"
    fleet.add(target, state="RUNNING")
    fleet.panes[target]["busy"] = 10**6
    tid = sup.start(target, text="x", mode="agent", idempotency_key="kr")["task"]["task_id"]
    for _ in range(3):
        clock.now += 3
        sup.tick()
    ctl.repos = {CWD: change}
    fleet.panes.pop(target)
    for _ in range(60):
        clock.now += 70
        sup.tick()
        if sup.store.get(tid)["state"] == "FAILED":
            break
    return sup, ctl, fleet, tid


# B18 same head/branch but uncommitted edits appeared -> never admitted.
def test_b18_dirty_worktree_at_same_head_is_not_admitted(tmp_path):
    sup, ctl, fleet, tid = _run_with_repo_change(tmp_path, {
        "exists": True, "repo_valid": True, "clean": False, "status_lines": [" M app.py"],
        "head": "a" * 40, "branch": "feat/lane"})
    assert ctl.calls == [] and fleet.sent == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_DIRTY_UNPROVEN")


# B19 a non-git directory cannot prove content -> never admitted.
def test_b19_non_repo_directory_is_unverified(tmp_path):
    sup, ctl, fleet, tid = _run_with_repo_change(tmp_path, {"exists": True, "repo_valid": False})
    assert ctl.calls == [] and fleet.sent == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_")


# B20 positive control: clean, identical head/branch -> admitted with repo evidence recorded.
def test_b20_clean_identical_repo_is_admitted_with_evidence(tmp_path):
    sup, ctl, fleet, tid = _run_with_repo_change(tmp_path, {
        "exists": True, "repo_valid": True, "clean": True, "status_lines": [],
        "head": "a" * 40, "branch": "feat/lane"})
    rec = _rec(sup, tid)
    assert rec["readmission"].startswith("ADMITTED:")
    assert rec["admission"]["repo"]["head"] == "a" * 40 and rec["admission"]["repo"]["clean"] is True
    assert len(ctl.calls) == 1 and ctl.calls[0]["cwd"] == CWD


@pytest.mark.parametrize("evidence", [
    {"exists": True, "repo_valid": True, "clean": True, "head": "a" * 40, "branch": "feat/lane"},
    {"exists": True, "repo_valid": True, "clean": True, "status_lines": None,
     "head": "a" * 40, "branch": "feat/lane"},
    {"exists": True, "repo_valid": True, "clean": True, "status_lines": "",
     "head": "a" * 40, "branch": "feat/lane"},
    {"exists": True, "repo_valid": True, "clean": True, "status_lines": [" M x.py"],
     "head": "a" * 40, "branch": "feat/lane"},
    {"exists": True, "repo_valid": True, "clean": True, "status_lines": [], "dirty": True,
     "head": "a" * 40, "branch": "feat/lane"},
    {"exists": True, "repo_valid": True, "clean": "yes", "status_lines": [],
     "head": "a" * 40, "branch": "feat/lane"},
], ids=["missing", "null", "malformed", "clean_with_lines", "dirty_flag_conflict", "clean_not_bool"])
# B21 absent/malformed/contradictory status evidence is UNKNOWN, never clean.
def test_b21_untrusted_status_evidence_is_unknown_not_clean(tmp_path, evidence):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    ctl.repos = {CWD: evidence}  # untrusted from the very first observation onward
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    assert ctl.calls == [] and fleet.sent == []
    assert _rec(sup, tid)["readmission"].startswith("PENDING:1:CONTEXT_UNVERIFIED")


# B22 explicit empty status on both sides still admits (positive control for B21).
def test_b22_explicit_empty_status_is_trusted(tmp_path):
    fleet, clock = Fleet(), Clock()
    ctl = Controller(fleet)
    ctl.repos = {CWD: {"exists": True, "repo_valid": True, "clean": True, "dirty": False,
                       "status_lines": [], "head": "a" * 40, "branch": "feat/lane"}}
    sup = _sup(tmp_path, fleet, clock, ctl)
    tid = _lose(sup, fleet, clock)
    assert _rec(sup, tid)["readmission"].startswith("ADMITTED:")
