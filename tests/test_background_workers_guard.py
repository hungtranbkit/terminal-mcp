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
    sent = len(pane.sent)
    pane.workers = 3
    _run(sup, clock, 100)                            # 5 min of composer-idle + live workers
    task = sup.store.get(tid)
    assert len(pane.sent) == sent and pane.guard_calls.count(None) == 0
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
