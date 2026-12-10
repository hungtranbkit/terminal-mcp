"""Regression: a turn ending (IDLE/composer) is not the task ending.

Reproduces the 2026-09-30 incident shapes:
  * command finishes -> composer -> pane observed IDLE while the task is
    incomplete; the controller must resume it and only finish on an explicit
    DONE;
  * every send_wait/wait left a PENDING wait_* continuation behind (521 live),
    which accumulated and permanently blocked delete_session.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from terminal_mcp.compact_tools import CompactTerminalTools
from terminal_mcp.direct_task import (DirectTaskStore, DirectTaskSupervisor,
                                      completion_instruction, continuation_prompt,
                                      find_marker)
from terminal_mcp.models import SessionInfo
from terminal_mcp.run_journal import RunJournalStore
from terminal_mcp.session_deletion import deletion_preflight
from terminal_mcp.status import classify_status


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


class FakePane:
    """A pane whose agent works for `busy_ticks` observations per prompt.

    `script` decides what each completed turn prints; the default is an
    unfinished turn that just returns to the composer.
    """

    def __init__(self, *, agent="claude", busy_ticks=2, script=None):
        self.agent = agent
        self.busy_ticks = busy_ticks
        self.script = script or (lambda n, text: "turn finished, more work remains")
        self.sent: list[tuple[str, str]] = []
        self.output: list[str] = []
        self.busy = 0
        self.waiting_input = False
        self.exists = True
        self.send_status = "SUBMIT_CONFIRMED"
        # Issue #52: when True the agent never receives the prompt -- it stays
        # in the composer although the send reported SUBMIT_CONFIRMED.
        self.swallow = False
        self.draft = ""
        self.activations: list[str] = []
        self.send_attempts = 0

    @property
    def is_agent(self):
        return self.agent in ("claude", "codex")

    def send(self, target, text, key):
        self.send_attempts += 1
        if self.send_status != "SUBMIT_CONFIRMED":
            return {"status": self.send_status, "reason": "guard refused"}
        self.sent.append((text, key))
        if self.swallow:
            self.draft = text  # false ACK: still sitting in the composer
            return {"status": "SUBMIT_CONFIRMED"}
        # the transcript echoes the submitted prompt (shell: the command line)
        self.output.append(f"> {text}" if self.is_agent else f"$ {text}")
        self.busy = self.busy_ticks
        return {"status": "SUBMIT_CONFIRMED"}

    def activate(self, target, key):
        self.activations.append(key)
        if self.draft and not self.swallow:
            self.output.append(f"> {self.draft}")
            self.draft = ""
            self.busy = self.busy_ticks
        return {"status": "SUBMIT_CONFIRMED"}

    def status(self, target):
        if not self.exists:
            return {"error": "SESSION_NOT_FOUND"}
        if self.waiting_input:
            return {"state": "WAITING_INPUT", "reason": "permission prompt"}
        if self.busy > 0:
            self.busy -= 1
            if self.busy == 0:
                self.output.append(self.script(len(self.sent), self.sent[-1][0]))
            return {"state": "RUNNING", "reason": f"{self.agent} spinner"}
        return {"state": "IDLE", "reason": f"{self.agent} is back at its composer; current command is {self.agent!r}"}

    def tail(self, target, lines):
        rows = list(self.output)
        if self.is_agent:
            rows.append(f"❯ {self.draft}".rstrip())  # the live composer, bottom row
        return {"output": "\n".join(rows[-lines:])}


def _supervisor(tmp_path, pane, clock, **kwargs):
    return DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=pane.send,
                                status=pane.status, tail=pane.tail, clock=clock,
                                settle_seconds=5, **kwargs)


def _run(sup, clock, ticks, step=3.0):
    for _ in range(ticks):
        clock.now += step
        sup.tick()


def test_idle_after_turn_is_not_done_and_controller_resumes_until_explicit_done(tmp_path):
    clock = Clock()
    # Turns 1 and 2 end at the composer unfinished; turn 3 prints the marker.
    pane = FakePane(script=lambda n, text: (
        f"● All checks pass.\n● TMCP-DONE:{TASK['id']}" if n == 3 else "● Ran tests; 2 still failing"))
    sup = _supervisor(tmp_path, pane, clock)
    started = sup.start("pos-hotfix", text="Fix the offline POS sync bug and make tests pass")
    TASK["id"] = started["task"]["task_id"]
    assert started["status"] == "OK" and started["task"]["mode"] == "agent"
    assert len(pane.sent) == 1

    _run(sup, clock, 5)  # turn 1 ends -> pane IDLE, settle elapses
    task = sup.get(TASK["id"], refresh=False)["task"]
    # Submit acceptance is distinct from independent execution evidence.
    assert task["state"] == "EXECUTION_ACCEPTED" and not task["business_complete"]
    assert task["receipt"] == "SUBMIT_CONFIRMED" and task["running_confirmed"] is False
    assert len(pane.sent) == 2, "controller must re-dispatch after a normal turn end"
    assert "continuation 1/6" in pane.sent[1][0]
    _run(sup, clock, 1)
    task = sup.get(TASK["id"], refresh=False)["task"]
    assert task["state"] == "RUNNING" and task["receipt"] == "EXECUTION_ACCEPTED"

    _run(sup, clock, 30)
    task = sup.get(TASK["id"], refresh=False)["task"]
    assert task["state"] == "DONE" and task["business_complete"] is True
    assert len(pane.sent) == 3
    _run(sup, clock, 10)
    assert len(pane.sent) == 3, "no dispatch after explicit DONE"
    # idempotency keys are unique per dispatch
    assert len({key for _text, key in pane.sent}) == 3


def test_dead_pane_unknown_does_not_complete_or_redispatch_supervised_task(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("codex-session", mode="agent", text="continue the task")["task"]["task_id"]
    sup.store.update(task_id, state="RUNNING", receipt="EXECUTION_ACCEPTED", dispatches=1,
                     accepted_at=clock.now, last_dispatch_at=clock.now, agent="codex")
    sends_before = pane.send_attempts
    pane.output = ["Do you want to continue? [y/N]", "esc to interrupt · old turn"]
    sup._status = lambda _target: {
        "state": "UNKNOWN", "reason": "tmux reports the active pane is dead; task outcome is unknown",
        "agent_type": "codex", "exists": True,
    }

    sup.tick()
    task = sup.get(task_id, refresh=False)["task"]

    assert task["state"] == "RUNNING"
    assert task["business_complete"] is False
    assert task["dispatches"] == 1
    assert pane.send_attempts == sends_before


TASK: dict[str, str] = {}


def test_prompt_echo_never_completes_its_own_task():
    task_id = "dt_0123456789abcdef"
    echoed = "\n".join([f"> goal {completion_instruction(task_id)}",
                        f"> {continuation_prompt(task_id, 1, 6)}"])
    assert find_marker(echoed, task_id) is None
    assert find_marker("$ printf 'TMCP-%s:%s\\n' DONE " + task_id, task_id) is None
    assert find_marker(f"⏺ TMCP-DONE:{task_id}", task_id) == ("DONE", "")
    assert find_marker(f"• TMCP-BLOCKED:{task_id} need prod creds", task_id) == ("BLOCKED", "need prod creds")
    assert find_marker(f"TMCP-DONE:{task_id}ff", task_id) is None


def test_permission_prompt_clear_does_not_automatically_retry_task(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    started = sup.start("permission-check", text="Read the referenced file")
    task_id = started["task"]["task_id"]
    attempts_before_wait = pane.send_attempts
    sup.store.update(task_id, state="WAITING_INPUT", wait_reason="SESSION_INPUT_BEFORE_DISPATCH",
                     receipt="PERSISTED", dispatches=0, next_step=0, completed_at=None)

    sup.tick()
    task = sup.get(task_id, refresh=False)["task"]
    assert task["state"] == "WAITING_INPUT"
    assert task["wait_reason"] == "EXPLICIT_RESUME_REQUIRED"
    assert pane.send_attempts == attempts_before_wait


def test_generic_finished_text_is_not_a_completion_receipt(tmp_path):
    task_id = "dt_0123456789abcdef"
    assert find_marker("● FINISHED\nThe task is complete.", task_id) is None
    assert find_marker(f"TMCP-DONE:{task_id}", task_id) == ("DONE", "")


def test_continuation_limit_stops_without_spinning(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("s", text="never finishes", max_continuations=2)["task"]["task_id"]
    _run(sup, clock, 60)
    task = sup.get(task_id, refresh=False)["task"]
    assert task["state"] == "FAILED" and "CONTINUATION_LIMIT_REACHED" in task["reason"]
    assert len(pane.sent) == 3  # initial + 2 continuations
    _run(sup, clock, 20)
    assert len(pane.sent) == 3


def test_waiting_input_pauses_then_resumes(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("s", text="goal")["task"]["task_id"]
    pane.waiting_input = True
    _run(sup, clock, 20)
    task = sup.get(task_id, refresh=False)["task"]
    assert task["state"] == "WAITING_INPUT" and task["wait_reason"] == "SESSION_INPUT"
    assert len(pane.sent) == 1, "never auto-answer or continue over an input prompt"
    pane.waiting_input = False
    _run(sup, clock, 6)
    assert sup.get(task_id, refresh=False)["task"]["state"] == "RUNNING"
    assert len(pane.sent) == 2


def test_blocked_marker_ends_task(tmp_path):
    clock = Clock()
    ids = {}
    pane = FakePane(script=lambda n, text: f"● TMCP-BLOCKED:{ids['id']} missing DB password")
    sup = _supervisor(tmp_path, pane, clock)
    ids["id"] = sup.start("s", text="deploy")["task"]["task_id"]
    _run(sup, clock, 10)
    task = sup.get(ids["id"], refresh=False)["task"]
    assert task["state"] == "BLOCKED" and task["reason"] == "missing DB password"
    assert len(pane.sent) == 1


def test_codex_rate_limit_menu_after_current_done_marker_keeps_completion(tmp_path):
    """A post-turn model-switch menu is UI attention, not lost task completion."""
    clock = Clock()
    ids = {}
    advisory = "\n".join((
        "Approaching rate limits",
        "Switch to gpt-6-luna for lower credit usage?",
        "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier",
        "   tasks.",
        "2. Keep current model",
        "3. Keep current model (never show again)  Hide future rate limit reminders",
        "   about switching models",
        "enter select · esc back",
    ))
    pane = FakePane(
        agent="codex", busy_ticks=2,
        script=lambda _n, _text: f"● All acceptance checks pass.\n● TMCP-DONE:{ids['id']}\n{advisory}")
    # The real model-choice overlay owns the bottom pane rows, including its
    # footer; it replaces the normal composer instead of rendering a second
    # empty composer below the menu as FakePane.tail normally does.
    pane.tail = lambda _target, lines: {"output": "\n".join(pane.output[-lines:])}
    advance_fixture = pane.status

    def status(target):
        advance_fixture(target)  # advance only the synthetic pane script
        output = "\n".join(pane.output)
        state, required, reason = classify_status(
            SessionInfo(target, False, 80, 24, 0, 123, "codex", False),
            output, now=int(clock.now))
        return {"state": state, "input_required": required, "reason": reason,
                "agent_type": "codex", "exists": True}

    pane.status = status
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=pane.send,
                               status=pane.status, tail=pane.tail, clock=clock,
                               settle_seconds=5)
    ids["id"] = sup.start("codex-session", text="finish the requested implementation")["task"]["task_id"]

    _run(sup, clock, 4)
    task = sup.get(ids["id"], refresh=False)["task"]
    observed = status("codex-session")

    assert observed["state"] == "WAITING_INPUT"
    assert observed["input_required"] is True
    assert "owner selection required" in observed["reason"]
    assert task["state"] == "DONE"
    assert task["business_complete"] is True
    assert task["turn_state"] == "WAITING_INPUT"  # UI attention stays visible
    assert task["wait_reason"] == "POST_COMPLETION_ADVISORY"
    assert task["attention_state"] == "POST_COMPLETION_ADVISORY"
    assert task["dispatches"] == 1
    assert len(pane.sent) == 1
    assert "owner attention" in task["next_action"]
    sup.tick()
    assert len(pane.sent) == 1, "completed tasks must never receive a duplicate continuation"
    restarted = DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=pane.send,
                                     status=pane.status, tail=pane.tail, clock=clock,
                                     settle_seconds=5)
    restarted.tick()
    assert restarted.get(ids["id"], refresh=False)["task"]["state"] == "DONE"
    assert len(pane.sent) == 1, "reopening the store must not continue a completed task"


@pytest.mark.parametrize(("case", "turn_state"), [
    ("wrong_task_id", "WAITING_INPUT"),
    ("stale_marker", "WAITING_INPUT"),
    ("missing_echo", "WAITING_INPUT"),
    ("stale_menu", "WAITING_INPUT"),
    ("menu_before_marker", "WAITING_INPUT"),
    ("permission_prompt", "WAITING_INPUT"),
    ("login_prompt", "WAITING_INPUT"),
    ("transport_unknown", "UNKNOWN"),
    ("still_running", "RUNNING"),
    ("wrong_pane", "WAITING_INPUT"),
])
def test_rate_limit_menu_does_not_settle_unbound_or_active_completion(tmp_path, case, turn_state):
    clock = Clock()
    class ControlledPane(FakePane):
        forced_state = None
        observed_agent = "codex"

        def status(self, target):
            if self.forced_state is not None:
                return {"state": self.forced_state, "reason": "synthetic status",
                        "agent_type": self.observed_agent}
            return super().status(target)

    pane = ControlledPane(agent="codex")
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("codex-session", mode="agent", text="finish the implementation")["task"]["task_id"]
    task = sup.store.get(task_id)
    marker_id = "dt_ffffffffffffffff" if case == "wrong_task_id" else task_id
    marker = f"● TMCP-DONE:{marker_id}"
    echo = f"> {task['dispatch_needle']}"
    advisory = "\n".join((
        "Approaching rate limits",
        "Switch to gpt-6-luna for lower credit usage?",
        "› 1. Switch to gpt-6-luna Fast and affordable model for easier tasks.",
        "2. Keep current model",
        "3. Keep current model (never show again) Hide future rate limit reminders",
        "about switching models",
        "enter select · esc back",
    ))
    if case == "stale_marker":
        pane.output = [marker, echo, advisory]
    elif case == "missing_echo":
        pane.output = [marker, advisory]
    elif case == "stale_menu":
        pane.output = [echo, marker, advisory, *[f"old output {n}" for n in range(14)]]
    elif case == "menu_before_marker":
        pane.output = [echo, advisory, marker]
    elif case == "permission_prompt":
        pane.output = [echo, marker, advisory,
                       "› 1. Allow once", "2. Always allow", "3. Cancel", "Esc to cancel"]
    elif case == "login_prompt":
        pane.output = [echo, marker, advisory, "Not logged in · Run /login"]
    else:
        pane.output = [echo, marker, advisory]
    sup.store.update(task_id, state="RUNNING", receipt="EXECUTION_ACCEPTED", dispatches=1,
                     accepted_at=clock.now, last_dispatch_at=clock.now, agent="codex")
    pane.forced_state = turn_state
    if case == "wrong_pane":
        pane.observed_agent = "claude"

    sup.tick()
    current = sup.get(task_id, refresh=False)["task"]

    assert current["state"] != "DONE", case
    assert current["business_complete"] is False
    assert current["dispatches"] == 1
    assert len(pane.sent) == 1


def test_actual_rate_limit_menu_does_not_settle_while_timed_background_work_runs(tmp_path):
    clock = Clock()
    ids = {}
    advisory = "\n".join((
        "Approaching rate limits",
        "Switch to gpt-6-luna for lower credit usage?",
        "› 1. Switch to gpt-6-luna Fast and affordable model for easier tasks.",
        "2. Keep current model",
        "3. Keep current model (never show again) Hide future rate limit reminders",
        "about switching models",
        "enter select · esc back",
    ))
    pane = FakePane(
        agent="codex", busy_ticks=2,
        script=lambda _n, _text: (
            f"● TMCP-DONE:{ids['id']}\n{advisory}\n"
            "• Working (15m 10s • esc to interrupt) · 1 background terminal running · /ps to view"))
    advance_fixture = pane.status

    def status(target):
        advance_fixture(target)
        state, required, reason = classify_status(
            SessionInfo(target, False, 80, 24, 0, 123, "codex", False),
            "\n".join(pane.output), now=int(clock.now))
        return {"state": state, "input_required": required, "reason": reason,
                "agent_type": "codex", "exists": True}

    pane.status = status
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=pane.send,
                               status=pane.status, tail=pane.tail, clock=clock,
                               settle_seconds=5)
    ids["id"] = sup.start("codex-session", text="finish the requested implementation")["task"]["task_id"]

    _run(sup, clock, 4)
    task = sup.get(ids["id"], refresh=False)["task"]
    observed = status("codex-session")

    assert observed["state"] == "RUNNING"
    assert observed["input_required"] is False
    assert task["state"] == "RUNNING"
    assert task["business_complete"] is False
    assert task["dispatches"] == 1
    assert len(pane.sent) == 1


def test_shell_steps_run_sequentially_and_end_only_on_explicit_completion(tmp_path):
    clock = Clock()
    ids = {}

    def script(n, text):
        return f"TMCP-DONE:{ids['id']}" if "printf" in text else f"step {n} ok"

    pane = FakePane(agent="bash", busy_ticks=1, script=script)
    sup = _supervisor(tmp_path, pane, clock)
    started = sup.start("sh", steps=["echo one", "echo two", "echo three"])
    ids["id"] = started["task"]["task_id"]
    assert started["task"]["mode"] == "shell"
    assert pane.sent[0][0] == "echo one", "shell steps are sent verbatim"
    _run(sup, clock, 20)
    assert [t for t, _ in pane.sent] == ["echo one", "echo two", "echo three"]
    task = sup.get(ids["id"], refresh=False)["task"]
    assert task["state"] == "WAITING_INPUT" and task["wait_reason"] == "AWAITING_EXPLICIT_COMPLETION"
    assert not task["business_complete"], "running out of steps is not DONE"
    done = sup.complete(ids["id"])
    assert done["task"]["state"] == "DONE"


def test_unconfirmed_continuation_becomes_dispatch_uncertain(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("s", text="goal")["task"]["task_id"]
    pane.send_status = "BLOCKED"
    _run(sup, clock, 60)
    task = sup.get(task_id, refresh=False)["task"]
    assert task["state"] == "DISPATCH_UNCERTAIN"
    assert "submit not confirmed" in task["reason"]


def test_text_sent_is_dispatch_uncertain_and_never_auto_retried(tmp_path):
    clock = Clock()
    pane = FakePane()
    pane.send_status = "TEXT_SENT"
    sup = _supervisor(tmp_path, pane, clock)

    started = sup.start("s", text="goal", idempotency_key="text-sent-once")
    task_id = started["task"]["task_id"]
    _run(sup, clock, 60)
    task = sup.get(task_id, refresh=True)["task"]

    assert started["status"] == "BLOCKED"
    assert task["state"] == "DISPATCH_UNCERTAIN"
    assert task["completed_at"] is None
    assert task["dispatches"] == 1, "uncertain text must be consumed to prevent replay"
    assert pane.send_attempts == 1
    retry = sup.start("s", text="goal", idempotency_key="text-sent-once")
    assert retry["status"] == "BLOCKED"
    assert retry["task"]["task_id"] == task_id
    assert pane.send_attempts == 1


def test_submit_confirmed_is_not_running_until_execution_evidence(tmp_path):
    clock = Clock()
    pane = FakePane(busy_ticks=0)
    sup = _supervisor(tmp_path, pane, clock)

    started = sup.start("s", text="goal")
    assert started["task"]["state"] == "EXECUTION_ACCEPTED"
    _run(sup, clock, 1)
    task = sup.get(started["task"]["task_id"], refresh=False)["task"]
    assert task["state"] == "EXECUTION_ACCEPTED"
    assert task["turn_state"] == "IDLE"


def test_execution_acceptance_times_out_after_five_minutes_without_retry(tmp_path):
    clock = Clock()
    pane = FakePane(busy_ticks=0)
    sup = _supervisor(tmp_path, pane, clock)

    started = sup.start("s", text="goal")
    task_id = started["task"]["task_id"]
    _run(sup, clock, 101, step=3.0)
    task = sup.get(task_id, refresh=True)["task"]

    assert task["state"] == "BLOCKED" and task["completed_at"] is None
    assert task["wait_reason"] == "DISPATCH_ACK_TIMEOUT"
    assert pane.send_attempts == 1
    assert sup.start("s", text="duplicate")["error"] == "TARGET_HAS_ACTIVE_SUPERVISED_TASK"


def test_supervision_survives_controller_restart(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("s", text="goal")["task"]["task_id"]
    restarted = _supervisor(tmp_path, pane, clock)
    _run(restarted, clock, 5)
    assert len(pane.sent) == 2
    assert restarted.get(task_id, refresh=False)["task"]["continuations"] == 1


def test_one_active_task_per_target_and_idempotent_start(tmp_path):
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    first = sup.start("s", text="goal", idempotency_key="k1")
    again = sup.start("s", text="goal", idempotency_key="k1")
    assert again["deduplicated"] and again["task"]["task_id"] == first["task"]["task_id"]
    assert sup.start("s", text="other")["error"] == "TARGET_HAS_ACTIVE_SUPERVISED_TASK"
    assert len(pane.sent) == 1


# -- wait continuations ---------------------------------------------------------

def _wait(journal, target):
    return journal.start_wait(target=target, target_type="session",
                              desired_states=["IDLE", "WAITING_INPUT"], tail_lines=20,
                              requested_timeout_seconds=20)


def test_new_wait_supersedes_old_pending_waits_so_they_cannot_accumulate(tmp_path):
    journal = RunJournalStore(tmp_path / "journal.db")
    tokens = [_wait(journal, "pos")["resume_token"] for _ in range(50)]
    _wait(journal, "other")
    assert journal.pending_wait_count("pos") == 1
    assert journal.pending_wait_count() == 2
    old = journal.get_wait(tokens[0])
    assert old["status"] == "SUPERSEDED" and old["completed_at"] is not None
    # a late observation cannot resurrect a finalized wait
    again = journal.record_wait_observation(tokens[0], status="PENDING", last_observed_state="RUNNING",
                                            input_required=False, reason=None, polls=1, waited_ms=10)
    assert again["status"] == "SUPERSEDED"


def test_stale_waits_are_reaped_and_never_block_delete(tmp_path):
    journal = RunJournalStore(tmp_path / "journal.db")
    token = _wait(journal, "pos")["resume_token"]
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    with journal._connection() as connection:
        connection.execute("UPDATE wait_continuations SET updated_at = ?", (old,))
    assert journal.reap_stale_waits() == 1
    assert journal.get_wait(token)["status"] == "EXPIRED"
    assert journal.active_for_session("pos") == []


def test_delete_preflight_cancels_orphan_waits_and_blocks_only_live_supervision(tmp_path):
    journal = RunJournalStore(tmp_path / "journal.db")
    # Legacy shape: hundreds of PENDING waits created before supersession.
    for _ in range(300):
        _wait(journal, "pos")
    with journal._connection() as connection:
        connection.execute("UPDATE wait_continuations SET status = 'PENDING', completed_at = NULL")
        connection.execute("UPDATE journal_runs SET completed_at = NULL")
    clock = Clock()
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, clock)
    task_id = sup.start("pos", text="goal")["task"]["task_id"]

    blocked = deletion_preflight("pos", queue=None, run_journal=journal, direct_tasks=sup)
    assert blocked["error"] == "SESSION_HAS_ACTIVE_SUPERVISED_TASK"
    assert blocked["references"]["active_runs"] == [], "passive waits are not active runs"

    sup.cancel(task_id)
    ok = deletion_preflight("pos", queue=None, run_journal=journal, direct_tasks=sup)
    assert ok["ok"] is True and ok["references"]["cancelled_waits"] == 300
    assert journal.pending_wait_count("pos") == 0
    assert journal.active_session_index() == {}


# -- compact surface --------------------------------------------------------------

class _Controller:
    def __init__(self, pane):
        self.pane = pane

    def terminal_status(self, session):
        return {"session": session, "exists": True, "input_required": False, **self.pane.status(session)}

    def terminal_tail(self, session, lines):
        return {"session": session, "truncated": False, **self.pane.tail(session, lines)}

    def terminal_send_text(self, session, text, press_enter, dry_run, **kwargs):
        self.pane.send(session, text, kwargs.get("idempotency_key"))
        return {"session": session, "delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                "press_enter": True}


class _Terminal:
    def terminal_get_binding(self, binding):
        return {"error": "BINDING_NOT_FOUND"}


def test_compact_wait_matching_idle_reports_task_not_complete(tmp_path):
    pane = FakePane(busy_ticks=0)
    controller = _Controller(pane)
    tools = CompactTerminalTools(_Terminal(), controller,
                                 run_journal=RunJournalStore(tmp_path / "j.db"),
                                 sleep=lambda _s: None)
    clock = Clock()
    tools.direct_tasks = DirectTaskSupervisor(
        DirectTaskStore(tmp_path / "d.db"),
        send=lambda t, text, key: tools.send_task(t, text, idempotency_key=key),
        status=lambda t: tools._status(t), tail=lambda t, n: tools._tail(t, n),
        clock=clock, settle_seconds=5)
    started = tools.turn(action="supervise", target="pos", text="long task")
    assert started["status"] == "OK" and started["action"] == "supervise"
    task_id = started["task"]["task_id"]

    waited = tools.turn(action="wait", target="pos", timeout=2)
    assert waited["status"] == "MATCHED"
    assert waited["business_complete"] is False
    assert waited["supervised_task"]["task_id"] == task_id

    # The pane never started a turn: a confirmed submit alone is not RUNNING.
    status = tools.turn(action="supervise_status", task_id=task_id)["task"]
    assert status["state"] == "EXECUTION_ACCEPTED" and status["running_confirmed"] is False
    cancelled = tools.turn(action="supervise_cancel", task_id=task_id)
    assert cancelled["task"]["state"] == "CANCELLED"
    assert "supervised_task" not in tools.turn(action="wait", target="pos", timeout=2)


def test_shell_task_self_completes_via_task_id_placeholder(tmp_path):
    clock = Clock()

    def script(n, text):
        # a real shell prints printf's output, not the command line
        return text.replace("printf 'TMCP-%s:%s\\n' DONE ", "TMCP-DONE:") if "printf" in text else f"out {n}"

    pane = FakePane(agent="bash", busy_ticks=1, script=script)
    sup = _supervisor(tmp_path, pane, clock)
    started = sup.start("sh", steps=["echo a", "echo b", "echo c",
                                     "printf 'TMCP-%s:%s\\n' DONE {TMCP_TASK_ID}"])
    task_id = started["task"]["task_id"]
    _run(sup, clock, 30)
    assert pane.sent[-1][0] == f"printf 'TMCP-%s:%s\\n' DONE {task_id}"
    task = sup.get(task_id, refresh=False)["task"]
    assert task["state"] == "DONE" and len(pane.sent) == 4


def test_supervised_title_and_instance_persist_before_input(tmp_path):
    pane = FakePane()
    clock = Clock()
    store = DirectTaskStore(tmp_path / "direct.db")
    instance = "a" * 64
    current = {"instance": instance}

    def observe(target):
        return {**pane.status(target), "session_instance": current["instance"]}

    def send(target, text, key):
        [task] = store.active(target)
        assert task["title"] == "Exact owner title"
        assert task["session_instance"] == instance
        return pane.send(target, text, key)

    sup = DirectTaskSupervisor(store, send=send, status=observe, tail=pane.tail, clock=clock,
                               pinned_send=lambda target, text, key, token: send(target, text, key))
    result = sup.start("one", text="objective", title="Exact owner title", mode="agent")
    task_id = result["task"]["task_id"]
    assert pane.send_attempts == 1
    assert sup.annotation("one", session_instance=instance)["task_id"] == task_id
    assert sup.annotation("one", session_instance="b" * 64) is None
    current["instance"] = "b" * 64
    restarted = DirectTaskSupervisor(DirectTaskStore(store.path), send=send, status=observe,
                                      tail=pane.tail, clock=clock)
    restarted.tick()
    assert restarted.get(task_id, refresh=False)["task"]["state"] == "BLOCKED"
    assert pane.send_attempts == 1


def test_failed_inspect_does_not_disclose_supervised_task(tmp_path):
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, Clock())
    assert sup.start("one", text="private work")["status"] == "OK"
    tools = CompactTerminalTools(_Terminal(), _Controller(pane))
    tools.direct_tasks = sup
    tools.batch_inspect = lambda *args, **kwargs: {"targets": [{"target": "one", "error": "READ_RESTRICTED"}]}
    result = tools.turn(action="inspect", target="one")
    assert "supervised_task" not in result["result"]["targets"][0]


def test_same_supervise_key_cannot_relabel_or_dispatch_a_different_request(tmp_path):
    pane = FakePane()
    supervisor = _supervisor(tmp_path, pane, Clock())
    before = supervisor.start("one", text="objective", title="Original", idempotency_key="owner-1")
    retry = supervisor.start("one", text="objective", title="Original", idempotency_key="owner-1")
    assert retry["deduplicated"] is True
    assert retry["task"]["task_id"] == before["task"]["task_id"]
    conflict = supervisor.start("one", text="objective", title="Spoofed", idempotency_key="owner-1")
    assert conflict == {"status": "FAILED", "error": "IDEMPOTENCY_CONFLICT"}
    assert pane.send_attempts == 1


def test_managed_supervise_never_falls_back_to_unpinned_input(tmp_path):
    pane = FakePane()
    sup = _supervisor(tmp_path, pane, Clock(), require_instance=True)
    result = sup.start("one", text="managed objective")
    assert result["task"]["receipts"]["submit_confirmed_at"] is None
    assert result["task"]["receipt"] == "PERSISTED"
    assert result["task"]["wait_reason"] == "SESSION_INSTANCE_UNAVAILABLE"
    assert pane.send_attempts == 0


def test_supervised_attribution_comes_from_server_context_only(tmp_path):
    from types import SimpleNamespace

    from terminal_mcp.dispatch_principal import DispatchPrincipal

    pane = FakePane()
    sup = _supervisor(tmp_path, pane, Clock())
    tools = CompactTerminalTools(_Terminal(), _Controller(pane))
    tools.direct_tasks = sup
    token = SimpleNamespace(client_id="verified-service", subject="could-be-a-service")
    principal = DispatchPrincipal.from_authenticated_mcp(token)
    response = tools.turn(action="supervise", target="one", text="managed work",
                          metadata={"requester": "spoofed", "dispatcher": "spoofed"},
                          args={"principal": "spoofed"}, principal=principal)
    row = sup.store.get(response["task"]["task_id"])
    assert row["dispatch_service"] == "verified-service"
    assert row["dispatch_channel"] == "mcp"
    assert row["verified_requester"] is None
    trusted = DispatchPrincipal.from_authenticated_mcp(token, human_subject=lambda _: "operator-42")
    assert trusted.requester == "operator-42" and trusted.service == "verified-service"


def test_two_route_names_cannot_claim_the_same_managed_instance(tmp_path):
    pane = FakePane()
    clock = Clock()
    instance = "d" * 64
    store = DirectTaskStore(tmp_path / "direct.db")
    sup = DirectTaskSupervisor(
        store, send=pane.send, status=lambda target: {**pane.status(target), "session_instance": instance},
        tail=pane.tail, clock=clock, require_instance=True,
        pinned_send=lambda target, text, key, _: pane.send(target, text, key),
    )
    first = sup.start("first-alias", text="first")
    second = sup.start("second-alias", text="second")
    assert second["task"]["state"] == "BLOCKED"
    assert second["task"]["reason"] == "SESSION_INSTANCE_CONFLICT"
    assert sup.annotation("another-alias", session_instance=instance)["task_id"] == first["task"]["task_id"]
    assert pane.send_attempts == 1
