"""Live pilot regression (2026-12-22, HP ZGH dt_8118e66e28e64e09): the
registry said BLOCKED IDLE_GUARD_REFUSED / DIRECT_TARGET_NOT_IDLE while
Claude's footer listed running background agents and the composer was back.
Isolated fixture only: background workers are not idle, a continuation
refused by the node guard is "not now" (nothing typed, step not consumed),
no duplicate dispatch, never a blind Enter; the first dispatch keeps the
issue #118 contract (terminal)."""

import pytest

from tests.test_direct_task_lifecycle import Clock, FakePane, _run
from terminal_mcp.direct_task import (DirectTaskStore, DirectTaskSupervisor, MAX_GUARD_REFUSALS,
                                      WORKERS_ATTENTION_SECONDS)


def worker(name, what, secs):
    return f"  ◯ {name}  {what}    {secs // 60}m {secs % 60}s · ↓ {secs / 10:.1f}k tokens"


class WorkersPane(FakePane):
    """Claude whose main turn is back at the composer while background
    agents keep running (their timers move every observation)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.workers = 0
        self.frozen = False
        self.elapsed = 0
        self.guard_calls = []
        self.enters = 0

    def footer(self):
        if not self.workers:
            return []
        if not self.frozen:
            self.elapsed += 3
        rows = ["  ● main"] + [worker("general-purpose", f"Running suite part {i}", 300 + self.elapsed)
                                for i in range(self.workers)]
        return rows + ["  ⏵⏵ auto mode on (shift+tab to cycle) · ↓ to manage"]

    def tail(self, target, lines):
        rows = list(self.output) + [f"❯ {self.draft}".rstrip()] + self.footer()
        return {"output": "\n".join(rows[-lines:])}

    def guarded(self, target, text, key):
        """The node's atomic guard: types text+Enter only when truly idle."""
        self.guard_calls.append(key)
        if self.workers and not self.frozen:
            return {"status": "BLOCKED", "error": "DIRECT_TARGET_NOT_IDLE",
                    "evidence": {"delivery_state": "BLOCKED"}}
        return self.send(target, text, key)

    def activate(self, target, key):                 # a bare Enter: must never happen here
        self.enters += 1
        return super().activate(target, key)


def world(tmp_path, *, require_idle=True, **kw):
    clock = Clock()
    holder = {}
    # Turn 1 leaves work; the first continuation's turn finishes the task.
    kw.setdefault("script", lambda n, text: (f"TMCP-DONE:{holder['tid']}" if n >= 2 else "more to do"))
    pane = WorkersPane(**kw)
    store = DirectTaskStore(tmp_path / "direct.db")
    sup = DirectTaskSupervisor(store, send=pane.send, send_guarded=pane.guarded, status=pane.status,
                               tail=pane.tail, clock=clock, settle_seconds=5, activate=pane.activate)
    res = sup.start("hp-linux/zgh", steps=["implement the UX step"], mode="agent",
                    require_idle=require_idle)
    tid = res.get("task_id") or res["task"]["task_id"]
    holder["tid"] = tid
    return sup, pane, clock, tid


def first_turn(sup, pane, clock):
    """Run until the first step's turn has finished -- before the settle
    window elapses, so no continuation has been decided yet."""
    for _ in range(20):
        _run(sup, clock, 1)
        if pane.sent and pane.busy == 0 and "more to do" in pane.output:
            break
    assert len(pane.sent) == 1


def test_running_background_workers_hold_the_continuation_without_sending(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    sent, guards = len(pane.sent), len(pane.guard_calls)
    pane.workers = 3
    _run(sup, clock, 100)                            # 5 min of composer-idle + live workers
    task = sup.store.get(tid)
    assert len(pane.sent) == sent and len(pane.guard_calls) == guards   # not even attempted
    assert task["state"] not in ("BLOCKED", "FAILED") and task["completed_at"] is None
    assert task["wait_reason"] == "BACKGROUND_WORKERS"
    assert pane.enters == 0


def test_workers_finishing_lets_exactly_one_continuation_through(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    sent = len(pane.sent)
    pane.workers = 2
    _run(sup, clock, 40)
    pane.workers = 0
    _run(sup, clock, 20)
    assert len(pane.sent) == sent + 1                # one continuation, after they finished
    assert sup.store.get(tid)["state"] == "DONE"
    assert len(set(k for _, k in pane.sent)) == len(pane.sent)
    assert pane.enters == 0


def test_continuation_refused_by_the_guard_is_not_terminal_and_not_duplicated(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    sent = len(pane.sent)
    before = sup.store.get(tid)
    pane.workers = 1
    pane.frozen = True                               # supervisor sees a frozen list (not live)...
    real_guard = pane.guarded

    def busy_guard(target, text, key):               # ...but the node guard sees the pane busy
        pane.guard_calls.append(key)
        return {"status": "BLOCKED", "error": "DIRECT_TARGET_NOT_IDLE",
                "evidence": {"delivery_state": "BLOCKED"}}
    sup._send_guarded = busy_guard
    _run(sup, clock, 300)                            # 15 min of refusals, paced
    task = sup.store.get(tid)
    assert task["completed_at"] is None and task["state"] == "RUNNING", task
    assert 3 <= len(pane.guard_calls) <= 7            # backoff, not one per tick
    assert task["wait_reason"] == "TARGET_NOT_IDLE"
    assert task["continuations"] == before["continuations"]           # step not consumed
    assert task["dispatches"] == before["dispatches"]
    assert task["dispatch_needle"] == before["dispatch_needle"]       # needle restored
    assert len(pane.sent) == sent and pane.enters == 0
    assert len(set(pane.guard_calls)) == len(pane.guard_calls)        # fresh key per attempt
    sup._send_guarded = real_guard
    pane.workers = 0
    pane.frozen = False
    _run(sup, clock, 250)                                             # past the current backoff
    assert len(pane.sent) == sent + 1                                 # exactly one, once truly idle
    assert sup.store.get(tid)["state"] == "DONE"


def test_guard_refusals_are_bounded(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    sup._send_guarded = lambda t, x, k: {"status": "BLOCKED", "error": "DIRECT_TARGET_NOT_IDLE",
                                         "evidence": {"delivery_state": "BLOCKED"}}
    _run(sup, clock, 1500, step=3)                   # 75 min
    task = sup.store.get(tid)
    assert task["state"] == "BLOCKED" and f"{MAX_GUARD_REFUSALS}x" in task["reason"]
    # nine paced back-offs before the 10th refusal: 30+60+120+240+480+600*4 = 3330 s
    assert task["completed_at"] - 1_000 >= 3_330
    assert pane.enters == 0


def test_first_dispatch_refusal_keeps_the_issue_118_contract(tmp_path):
    clock = Clock()
    pane = WorkersPane()
    pane.workers = 1
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "d.db"), send=pane.send,
                               send_guarded=pane.guarded, status=pane.status, tail=pane.tail,
                               clock=clock, settle_seconds=5)
    res = sup.start("hp-linux/zgh", steps=["x"], mode="agent", require_idle=True)
    tid = res.get("task_id") or res["task"]["task_id"]
    _run(sup, clock, 20)
    task = sup.store.get(tid)
    assert task["state"] == "BLOCKED" and "IDLE_GUARD_REFUSED" in task["reason"]
    assert len(pane.guard_calls) == 1 and not pane.sent


def test_frozen_worker_list_is_stale_display_not_work(tmp_path):
    sup, pane, clock, tid = world(tmp_path, require_idle=False)
    first_turn(sup, pane, clock)
    sent = len(pane.sent)
    pane.workers = 1
    pane.frozen = True
    _run(sup, clock, 40)                             # > WORKERS_FROZEN_SECONDS
    assert len(pane.sent) == sent + 1 and sup.store.get(tid)["state"] == "DONE"


def test_workers_alive_for_hours_are_surfaced_never_entered(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    sent = len(pane.sent)
    pane.workers = 1
    _run(sup, clock, int(WORKERS_ATTENTION_SECONDS / 60) + 5, step=60)
    task = sup.store.get(tid)
    assert task["wait_reason"] == "BACKGROUND_WORKERS_STALLED" and task["completed_at"] is None
    assert len(pane.sent) == sent and pane.enters == 0


def test_composer_draft_is_never_submitted_by_a_bare_enter(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    pane.draft = "continue"                          # what the live pane showed
    pane.workers = 2
    _run(sup, clock, 60)
    assert pane.enters == 0 and pane.draft == "continue"


@pytest.mark.parametrize("row, live", [
    ("  ◯ general-purpose  Running runsuite.sh test suite    6m 3s · ↓ 121.6k tokens", True),
    ("  ◯ general-purpose  Scanning dashboard.html nav CSS … 6m 3s · ↓ 136.0k tokens", True),
    ("  ● main", False),
    ("◯ just a bullet in prose", False),
    ("  Running 1 shell command · 23s…", False),
])
def test_worker_row_shape(row, live):
    from terminal_mcp.direct_task import _WORKER_ROW
    assert bool(_WORKER_ROW.match(row)) is live


# --- independent review 16 regressions ----------------------------------------

def refusing(pane, gate):
    def guard(target, text, key):
        pane.guard_calls.append(key)
        if gate["refuse"]:
            return {"status": "BLOCKED", "error": "DIRECT_TARGET_NOT_IDLE",
                    "evidence": {"delivery_state": "BLOCKED"}}
        return pane.send(target, text, key)
    return guard


def test_marker_printed_after_a_refused_continuation_still_completes(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    gate = {"refuse": True}
    sup._send_guarded = refusing(pane, gate)
    before = sup.store.get(tid)
    _run(sup, clock, 6)                              # one continuation refused
    task = sup.store.get(tid)
    assert pane.guard_calls and task["completed_at"] is None
    for name in ("accepted_at", "receipt", "dispatch_needle", "dispatch_key"):
        assert task[name] == before[name], name      # every claim field restored
    pane.output.append(f"TMCP-DONE:{tid}")           # the previous turn's agent finishes
    _run(sup, clock, 3)
    assert sup.store.get(tid)["state"] == "DONE"
    assert len(pane.sent) == 1                       # nothing more was sent


def test_refused_dependency_resume_keeps_the_pending_resume(tmp_path):
    from tests.test_autonomy_vnext import World, _two_tasks
    w = World(tmp_path)
    dep = _two_tasks(w)
    holder = {}
    w.pane.script = lambda n, text: (f"TMCP-WAITING:{holder['tid']} task:{dep}" if n == 1 else
                                     ("TMCP-DONE:" + holder["tid"] if ", resume 1/" in text else "working"))
    gate = {"refuse": False}
    w.pane.guard_calls = []
    w.sup._send_guarded = refusing(w.pane, gate)
    r = w.sup.start("hp-linux/work", text="do the work", mode="agent", autonomy=True, require_idle=True)
    holder["tid"] = tid = r["task"]["task_id"]
    w.run(10)
    assert w.task(tid)["state"] == "WAITING_DEPENDENCY"
    gate["refuse"] = True
    w.sup.complete(dep, outcome="DONE", reason="dependency finished")
    w.run(3)
    t = w.task(tid)
    assert t["completed_at"] is None and t["state"] == "WAITING_DEPENDENCY", t
    assert not [x for x, _ in w.pane.sent if ", resume 1/" in x]
    gate["refuse"] = False
    w.run(30, step=5)                                # past the first back-off
    resumes = [x for x, _ in w.pane.sent if ", resume 1/" in x]
    assert len(resumes) == 1 and "dependency DONE" in resumes[0]   # outcome not lost
    w.run(10)
    assert w.task(tid)["state"] == "DONE"


def test_usage_limit_notice_wins_over_live_workers(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    pane.workers = 2
    pane.output.append("You've hit your limit · resets 3pm (Asia/Saigon)")
    _run(sup, clock, 10)
    task = sup.store.get(tid)
    assert task["state"] == "BLOCKED" and "AGENT_USAGE_LIMIT" in task["reason"], task
    assert len(pane.sent) == 1 and pane.enters == 0


# --- independent review 17 regressions ----------------------------------------

def test_claim_rejects_a_stale_refusal_count_or_a_running_backoff(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    gate = {"refuse": True}
    sup._send_guarded = refusing(pane, gate)
    _run(sup, clock, 6)
    task = sup.store.get(tid)
    meta = "guard_refusals:" + tid
    assert sup._refusals(tid)["n"] == 1
    # a second supervisor that decided before the refusal (n=0) cannot claim
    assert sup.store.claim_dispatch(tid, task["dispatches"], task["receipt"], None,
                                    refusal_gate=(meta, 0, clock.now + 10_000),
                                    receipt="INPUT_SENT") is None
    # one that read n=1 cannot claim while the back-off runs
    assert sup.store.claim_dispatch(tid, task["dispatches"], task["receipt"], None,
                                    refusal_gate=(meta, 1, clock.now),
                                    receipt="INPUT_SENT") is None
    assert sup.store.get(tid)["receipt"] == task["receipt"]


def test_a_second_supervisor_cannot_skip_the_backoff(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    gate = {"refuse": True}
    sup._send_guarded = refusing(pane, gate)
    other = DirectTaskSupervisor(sup.store, send=pane.send, send_guarded=refusing(pane, gate),
                                 status=pane.status, tail=pane.tail, clock=clock, settle_seconds=5)
    _run(sup, clock, 6)
    calls = len(pane.guard_calls)
    gate["refuse"] = False
    for _ in range(3):                               # well inside the 30 s back-off
        clock.now += 3
        other.tick()
    assert len(pane.guard_calls) == calls and len(pane.sent) == 1


def test_restore_only_undoes_this_claim(tmp_path):
    sup, pane, clock, tid = world(tmp_path)
    first_turn(sup, pane, clock)
    assert sup.store.restore_refused_claim(tid, "direct-task:not-this-claim", "guard_refusals:" + tid,
                                           '{"n": 5}', state="BLOCKED") is None
    assert sup.store.get(tid)["state"] != "BLOCKED" and not sup._refusals(tid)


def test_in_flight_resume_claim_is_not_settled_by_a_sweep(tmp_path):
    from tests.test_autonomy_vnext import World
    w = World(tmp_path)
    calls = []
    w.engine._settle_resume = lambda task, episode: calls.append(task["receipt"])
    w.engine.store.open_episodes = lambda task_id: [{"episode_id": "ep1"}]
    w.engine._dep = lambda episode: {"pending_resume": {"needle": "n", "text": "t", "why": "w"}}
    w.engine._sweep_claimed({"task_id": "dt_x", "receipt": "INPUT_SENT", "dispatch_needle": "n"})
    assert calls == []                               # claim in flight: not evidence
    w.engine._sweep_claimed({"task_id": "dt_x", "receipt": "DISPATCH_UNCERTAIN", "dispatch_needle": "n"})
    assert calls == ["DISPATCH_UNCERTAIN"]           # crash-recovered claim still settles (review 2)


# --- independent review 18 regressions ----------------------------------------

def test_dependency_resume_waits_for_live_background_workers(tmp_path):
    from tests.test_autonomy_vnext import World, _two_tasks
    w = World(tmp_path)
    dep = _two_tasks(w)
    holder = {}
    w.pane.script = lambda n, text: (f"TMCP-WAITING:{holder['tid']} task:{dep}" if n == 1 else
                                     ("TMCP-DONE:" + holder["tid"] if ", resume 1/" in text else "working"))
    holder["tid"] = tid = w.sup.start("hp-linux/work", text="do the work", mode="agent",
                                      autonomy=True)["task"]["task_id"]
    w.run(10)
    assert w.task(tid)["state"] == "WAITING_DEPENDENCY"
    ticks = {"n": 0}
    main_tail = w.pane.tail

    def tail_with_workers(target, lines):               # timers move on every read
        ticks["n"] += 1
        out = main_tail(target, lines)
        if ticks.get("live", True):
            out = {"output": out["output"] + "\n" + worker("general-purpose", "Running suite", 300 + ticks["n"])}
        return out
    w.sup._tail = lambda target, lines: (w.other.tail(target, lines) if target.endswith("dep")
                                         else tail_with_workers(target, lines))
    w.sup.complete(dep, outcome="DONE", reason="dependency finished")
    w.run(20)
    assert not [x for x, _ in w.pane.sent if ", resume 1/" in x]
    assert w.task(tid)["state"] == "WAITING_DEPENDENCY"
    ticks["live"] = False
    w.run(10)
    resumes = [x for x, _ in w.pane.sent if ", resume 1/" in x]
    assert len(resumes) == 1 and "dependency DONE" in resumes[0]


def test_settled_dispatch_is_bound_to_the_row_it_was_decided_on(tmp_path):
    clock = Clock()
    pane = WorkersPane()
    store = DirectTaskStore(tmp_path / "d.db")
    sup = DirectTaskSupervisor(store, send=pane.send, status=pane.status, tail=pane.tail,
                               clock=clock, settle_seconds=5)
    tid = sup.start("hp-linux/w", steps=["A", "B", "C"], mode="agent")["task"]["task_id"]
    for _ in range(30):
        _run(sup, clock, 1)
        if pane.sent and pane.busy == 0 and pane.output and pane.output[-1].startswith("turn finished"):
            break
    assert len(pane.sent) == 1
    real_status = sup._status
    fired = {"done": False}

    def racing_status(target):                       # another supervisor sends B meanwhile,
        row = sup.store.get(tid)                     # after this tick read the row
        if (not fired["done"] and row["idle_since"] is not None
                and clock.now - row["idle_since"] >= 5):
            fired["done"] = True
            sup.store.update(tid, dispatches=row["dispatches"] + 1, receipt="SUBMIT_CONFIRMED")
        return real_status(target)
    sup._status = racing_status
    for _ in range(6):
        _run(sup, clock, 1)
        if fired["done"]:
            break
    assert fired["done"] and len(pane.sent) == 1     # this supervisor did not chain step C


# --- independent review 19 regressions ----------------------------------------

def test_no_terminal_decision_from_a_row_another_supervisor_advanced(tmp_path):
    clock = Clock()
    pane = WorkersPane()
    store = DirectTaskStore(tmp_path / "d.db")
    sup = DirectTaskSupervisor(store, send=pane.send, status=pane.status, tail=pane.tail,
                               clock=clock, settle_seconds=5)
    tid = sup.start("hp-linux/w", text="do it", mode="agent", max_continuations=1)["task"]["task_id"]
    for _ in range(30):
        _run(sup, clock, 1)
        if pane.sent and pane.busy == 0 and pane.output and pane.output[-1].startswith("turn finished"):
            break
    real_status = sup._status
    fired = {"done": False}

    def racing_status(target):                       # B sends the LAST continuation meanwhile
        row = sup.store.get(tid)
        if (not fired["done"] and row["idle_since"] is not None
                and clock.now - row["idle_since"] >= 5):
            fired["done"] = True
            sup.store.update(tid, dispatches=row["dispatches"] + 1, receipt="SUBMIT_CONFIRMED",
                             continuations=row["continuations"] + 1)
        return real_status(target)
    sup._status = racing_status
    for _ in range(6):
        _run(sup, clock, 1)
        if fired["done"]:
            break
    task = sup.store.get(tid)
    assert fired["done"] and task["state"] != "FAILED" and task["completed_at"] is None, task


def test_resume_fails_closed_when_the_pane_cannot_be_read(tmp_path):
    sup, pane, clock, tid = world(tmp_path, require_idle=False)
    task = sup.store.get(tid)
    sup._tail = lambda target, lines: {"error": "timeout"}
    sends = len(pane.sent)
    out = sup._send_resume(tid, {}, {"resume": "r", "needle": "n", "episode": "e"}, clock.now,
                           (task["dispatches"], task.get("receipt"), task["state"]))
    assert len(pane.sent) == sends and out["dispatches"] == task["dispatches"]
    assert "pane tail unreadable (timeout)" in out["reason"]
