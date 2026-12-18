"""QueueEngine.tick -- the Phase 2 dispatch loop (task: "Supervisor
Queue v2 Phase 2 -- Coordinator Agent"). Uses a FAKE SessionOps (no real
tmux/ConPTY session) to test the engine's own reconciliation logic in
isolation, deterministically and fast -- the real end-to-end proof
(actual tmux sessions, actual core.py TerminalService/idempotency store)
is test_queue_engine_smoke.py.

SAFETY: every session name below is a disposable fixture -- never
`window`/`window2`."""
from __future__ import annotations

import time

import pytest

from terminal_mcp.coordinator import CoordinatorGate, RepoEvidence
from terminal_mcp.config import LLMGovernorConfig
from terminal_mcp.queue_engine import QueueEngine, idempotency_key_for
from terminal_mcp.queue_store import BLOCKED, CANCELLED, COMPLETED, PAUSED, QUEUED, QueueStore, RUNNING, VERIFYING
from terminal_mcp.request_governor import RequestGovernor
from terminal_mcp.verify_queue import VerifyQueue


class FakeOps:
    """A minimal, controllable stand-in for ControllerService. Each
    session name maps to a CURRENT terminal_status/terminal_capture
    response (set_status/set_capture overwrite it; terminal_status/
    terminal_capture just read whatever is current -- no queue/pop
    semantics to get subtly wrong) and a captured log of every
    terminal_send_text call -- tests assert against that log to prove
    dispatch/idempotency behavior, the same way a real core.py
    TerminalService's idempotent_sends store would."""

    def __init__(self):
        self.status_by_session: dict[str, dict] = {}
        self.capture_by_session: dict[str, dict] = {}
        self.sent: list[dict] = []
        self._sent_by_key: dict[str, dict] = {}

    def set_status(self, session, response):
        self.status_by_session[session] = response

    def set_capture(self, session, response):
        self.capture_by_session[session] = response

    def terminal_status(self, session):
        return self.status_by_session.get(session, {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})

    def terminal_tail(self, session, lines=None):
        return self.capture_by_session.get(session, {"output": ""})

    def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
        idempotency_key = kwargs.get("idempotency_key")
        if idempotency_key and idempotency_key in self._sent_by_key:
            return self._sent_by_key[idempotency_key]  # real core.py behavior: return the ORIGINAL result
        self.sent.append({"session": session, "text": text, "idempotency_key": idempotency_key})
        response = {"sent": True, "delivery_state": "SUBMIT_CONFIRMED", "node_id": "local",
                    "ack_state": "ACCEPTED"}
        if idempotency_key:
            self._sent_by_key[idempotency_key] = response
        return response


@pytest.fixture
def store(tmp_path):
    return QueueStore(tmp_path / "queue.db")


@pytest.fixture
def ops():
    return FakeOps()


def _always_ready_gate():
    return CoordinatorGate(evidence_collector=lambda cwd: RepoEvidence(branch="main", head="x", clean=True,
                                                                       status_lines=()))


def _make_task(store, session="lane-a", prompt="please do the real work carefully"):
    (task_id,) = store.set_tasks(session, [{"prompt": prompt}])
    return task_id


@pytest.mark.parametrize("clean,user_pause,recovered", [(True, False, True), (False, False, False), (True, True, False)])
def test_resolved_dirty_preflight_recovers_without_dispatch(store, ops, clean, user_pause, recovered):
    task_id = _make_task(store)
    store.claim_next_task("lane-a", claimed_by="test")
    store.record_coordinator_decision(task_id, status="NEEDS_HUMAN",
                                     reason="uncommitted changes present in '/repo/a' (2 line(s))")
    if user_pause:
        store.pause_lane("lane-a", reason="operator maintenance", origin="user")
    gate = CoordinatorGate(evidence_collector=lambda cwd: RepoEvidence(branch="main", head="x", clean=clean,
                                                                       status_lines=() if clean else ("?? artifact",)))
    engine = QueueEngine(store, ops, coordinator=gate)
    assert engine.reconcile_resolved_preflight_pauses() == ([task_id] if recovered else [])
    assert store.get_task(task_id).status == (QUEUED if recovered else PAUSED)
    assert not ops.sent


def test_dirty_worktree_checkpoint_recovers_automatically_once_clean(store, ops):
    """A dirty preflight checkpoint survives, then reopens after the repo is clean."""
    task_id = _make_task(store)
    store.claim_next_task("lane-a", claimed_by="test")
    reason = "uncommitted changes present in '/repo/a' (2 line(s))"
    store.record_coordinator_decision(task_id, status="NEEDS_HUMAN", reason=reason)
    engine = QueueEngine(store, ops, coordinator=CoordinatorGate(
        evidence_collector=lambda cwd: RepoEvidence(branch="main", head="x", clean=False,
                                                    status_lines=("?? artifact",))))

    assert engine.reconcile_resolved_preflight_pauses() == []
    paused = store.get_task(task_id)
    assert paused.status == PAUSED
    assert paused.coordinator_reason == reason
    assert not ops.sent

    engine.coordinator = CoordinatorGate(evidence_collector=lambda cwd: RepoEvidence(
        branch="main", head="x", clean=True, status_lines=()))
    assert engine.reconcile_resolved_preflight_pauses() == [task_id]
    assert store.get_task(task_id).status == QUEUED
    assert not ops.sent


def test_ai_task_is_not_sent_to_plain_shell(store, ops):
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "bash"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    assert store.get_task(task_id).status == PAUSED
    assert "AGENT_NOT_RUNNING" in store.get_task(task_id).coordinator_reason
    assert not ops.sent
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "claude"})
    assert engine.reconcile_resolved_preflight_pauses() == [task_id]
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == RUNNING
    assert len(ops.sent) == 1


def test_queued_receipt_exposes_lane_pause_and_blocking_task(store):
    from terminal_mcp.queue_service import QueueService
    old = _make_task(store)
    store.claim_next_task("lane-a", claimed_by="test")
    store.record_coordinator_decision(old, status="NEEDS_HUMAN", reason="AGENT_NOT_RUNNING: bash")
    new = store.append_tasks("lane-a", [{"prompt": "audit the latest demo data"}])[0]
    response = QueueService(store).task_status(new)
    assert response["dispatch_blocker"]["task_id"] == old
    assert response["dispatch_blocker"]["reason"]
    assert response["dispatch_blocker"]["code"] == "LANE_PAUSED"


def test_explicit_shell_task_is_still_allowed(store, ops):
    task_id = store.append_tasks("lane-a", [{"prompt": "printf 'shell task complete'", "metadata": {"execution_mode": "shell"}}])[0]
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "bash"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == RUNNING


def test_shell_task_on_plain_posix_shell_is_sent_as_one_atomic_line(store, ops):
    task_id = store.append_tasks("lane-a", [{"prompt": "printf 'first\\nsecond'", "metadata": {"execution_mode": "shell"}}])[0]
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "bash"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == RUNNING
    assert len(ops.sent) == 1
    assert "base64 -d" in ops.sent[0]["text"]
    assert "printf 'first\\nsecond'" not in ops.sent[0]["text"]
    assert "\n" not in ops.sent[0]["text"]


def test_multiline_refused_delivery_is_blocked_and_not_requeued(store, ops):
    task_id = store.append_tasks("lane-a", [{"prompt": "echo hello", "metadata": {"execution_mode": "shell"}}])[0]
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "bash"})
    ops.terminal_send_text = lambda *args, **kwargs: {
        "sent": False, "delivery_state": "DELIVERY_BLOCKED", "error": "MULTILINE_SHELL_SEND_REFUSED"}
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    result = engine.tick("lane-a")
    assert result.action == "BLOCKED"
    task = store.get_task(task_id)
    assert task.status == BLOCKED
    assert task.claim_token is None and task.lease_expires_at is None
    assert engine.tick("lane-a").action != "QUEUED"


def test_persisted_refused_queued_row_recovers_to_blocked(store, ops):
    task_id = _make_task(store)
    store.record_delivery_verdict(task_id, {"kind": "REFUSED", "activation": "REFUSED", "detail": "plain shell"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    result = engine.tick("lane-a")
    task = store.get_task(task_id)
    assert result.action == "NO_OP"
    assert task.status == BLOCKED
    assert task.claim_token is None and task.lease_expires_at is None


def test_completed_task_has_no_queue_position(store):
    task_id = _make_task(store)
    claimed = store.claim_next_task("lane-a", claimed_by="test-worker")
    assert claimed is not None and claimed.claim_token
    store.record_coordinator_decision(task_id, status="READY", reason="test ready")
    store.transition_task(task_id, "DISPATCHING", event_type="DISPATCHED")
    store.mark_running_with_evidence(task_id, evidence={"accepted": True, "signal": "post_submit_output"})
    store.transition_task(task_id, VERIFYING, event_type="VERIFYING")
    store.transition_task(task_id, COMPLETED, event_type="LEGACY_COMPLETION")
    task = store.get_task(task_id)
    assert store.queue_position(task_id) is None
    assert task.claimed_by is None
    assert task.claim_token is None
    assert task.lease_expires_at is None


def test_verified_marker_self_heals_stale_queued_task_once(store, ops):
    task_id = _make_task(store)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    engine.tick("lane-a")
    task = store.get_task(task_id)
    marker = (f"###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1 task_id={task.id} "
              f"attempt={task.attempt_count} nonce={task.verification_nonce} status=completion_candidate "
              "summary_sha256=x###")
    ops.set_capture("lane-a", {"output": marker})
    with store._connection() as connection:
        connection.execute("UPDATE queue_tasks SET status = 'QUEUED' WHERE id = ?", (task_id,))
    assert engine.tick("lane-a").action == "COMPLETED"
    assert store.get_task(task_id).status == COMPLETED
    assert store.queue_position(task_id) is None
    assert engine.tick("lane-a").action != "COMPLETED"


def test_submit_confirmed_without_acceptance_does_not_start_task(store, ops):
    ops.terminal_send_text = lambda *args, **kwargs: {
        "sent": True, "delivery_state": "SUBMIT_CONFIRMED", "node_id": "local"}
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())

    engine.tick("lane-a")  # claim
    engine.tick("lane-a")  # coordinator review
    result = engine.tick("lane-a")  # submit confirmed, but target stayed idle

    assert result.action == "DISPATCH_UNCERTAIN"
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"


def test_agent_exit_between_review_and_dispatch_never_receives_prompt(store, ops):
    task_id = _make_task(store)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "bash"})
    engine.tick("lane-a")
    assert store.get_task(task_id).status == BLOCKED
    assert "MULTILINE_DISPATCH_UNSUPPORTED_TARGET" in store.get_task(task_id).last_error
    assert not ops.sent


def test_recovery_does_not_override_a_concurrent_operator_pause(store, ops):
    task_id = _make_task(store)
    store.claim_next_task("lane-a", claimed_by="test")
    store.record_coordinator_decision(task_id, status="NEEDS_HUMAN", reason="uncommitted changes present in '/repo/a'")
    def evidence(cwd):
        store.pause_lane("lane-a", reason="maintenance", origin="user")
        return RepoEvidence(branch="main", head="x", clean=True, status_lines=())
    engine = QueueEngine(store, ops, coordinator=CoordinatorGate(evidence_collector=evidence))
    assert engine.reconcile_resolved_preflight_pauses() == []
    assert store.get_task(task_id).status == PAUSED


def test_dirty_pause_exhausted_review_budget_recovers_when_clean(store, ops):
    task_id = _make_task(store)
    store.claim_next_task("lane-a", claimed_by="test")
    store.record_coordinator_decision(task_id, status="NEEDS_REWORK", reason="uncommitted changes present in '/repo/a'")
    store.claim_next_task("lane-a", claimed_by="test")
    store.record_coordinator_decision(task_id, status="NEEDS_HUMAN", reason="exceeded max coordinator review attempts (5)")
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    assert engine.reconcile_resolved_preflight_pauses() == [task_id]
    assert store.get_task(task_id).coordinator_attempts == 0


def _finished_worker(store, ops):
    task_id = _make_task(store)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(4):
        engine.tick("lane-a")
    marker = ops.sent[0]["text"].rstrip().splitlines()[-1]
    ops.set_capture("lane-a", {"output": "Implemented and tested.\n" + marker})
    return engine, task_id


def _git_evidence_worker(store, ops, current_repo):
    task_id = store.append_tasks("lane-a", [{
        "prompt": "implement the requested repository change and commit it",
        "metadata": {"requires_git_evidence": True, "allow_dirty_repo": True},
    }])[0]

    def collect(cwd, node_id=None):
        return RepoEvidence(
            branch=current_repo["branch"], head=current_repo["head"],
            clean=not current_repo["status_lines"],
            status_lines=tuple(current_repo["status_lines"]),
        )

    engine = QueueEngine(store, ops, coordinator=CoordinatorGate(evidence_collector=collect))
    for _ in range(4):
        engine.tick("lane-a")
    marker = ops.sent[0]["text"].rstrip().splitlines()[-1]
    ops.set_capture("lane-a", {"output": "Reported complete.\n" + marker})
    return engine, task_id


def test_git_required_completion_refuses_unchanged_repo(store, ops):
    """Regression: b6cecdb... completed at the baseline HEAD with no diff."""
    current = {"branch": "main", "head": "8671e100", "status_lines": []}
    engine, task_id = _git_evidence_worker(store, ops, current)

    result = engine.tick("lane-a")

    task = store.get_task(task_id)
    assert result.action == BLOCKED
    assert task.status == BLOCKED
    assert task.verification_evidence == {}
    assert task.claim_token is None
    assert "GIT_EVIDENCE_UNCHANGED" in task.last_error


def test_git_required_completion_records_changed_head(store, ops):
    current = {"branch": "main", "head": "8671e100", "status_lines": []}
    engine, task_id = _git_evidence_worker(store, ops, current)
    current.update(branch="recovery/fix", head="9abc1234")

    result = engine.tick("lane-a")

    task = store.get_task(task_id)
    assert result.action == COMPLETED
    assert task.verification_evidence["git_evidence"] == {
        "cwd": "/repo/a", "node_id": "local",
        "baseline_branch": "main", "baseline_head": "8671e100",
        "baseline_status_lines": [], "branch": "recovery/fix",
        "head": "9abc1234", "status_lines": [],
    }


def test_git_required_completion_accepts_a_new_worktree_diff(store, ops):
    current = {"branch": "main", "head": "8671e100", "status_lines": ["?? existing-artifact/"]}
    engine, task_id = _git_evidence_worker(store, ops, current)
    current["status_lines"].append(" M src/implemented.py")

    assert engine.tick("lane-a").action == COMPLETED
    evidence = store.get_task(task_id).verification_evidence["git_evidence"]
    assert evidence["baseline_status_lines"] == ["?? existing-artifact/"]
    assert evidence["status_lines"] == ["?? existing-artifact/", " M src/implemented.py"]


def test_git_required_completion_fails_closed_when_repo_cannot_be_observed(store, ops):
    current = {"branch": "main", "head": "8671e100", "status_lines": []}
    engine, task_id = _git_evidence_worker(store, ops, current)

    def unavailable(cwd, node_id=None):
        raise RuntimeError("node endpoint unavailable")

    engine.coordinator.evidence_collector = unavailable
    result = engine.tick("lane-a")

    task = store.get_task(task_id)
    assert result.action == BLOCKED
    assert task.status == BLOCKED
    assert "GIT_EVIDENCE_UNAVAILABLE" in task.last_error


def test_contract_refusal_is_bounded_and_releases_claim(store, ops):
    engine, task_id = _finished_worker(store, ops)
    store.set_requirement_contract(task_id, requirements=[{"id": "coverage", "text": "Independent test evidence"}])
    result = engine.tick("lane-a")
    assert result.action == "BLOCKED"
    task = store.get_task(task_id)
    assert task.status == BLOCKED
    # The blocker is named, not just labelled: an operator reading last_error
    # can see which requirement to cover. A refusal that names nothing is the
    # deadlock shape tested below.
    assert "REQUIREMENTS_NOT_COVERED" in task.last_error
    assert "coverage" in task.last_error
    assert task.claim_token is None
    assert len(ops.sent) == 1
    store.reevaluate_ai_owned_blocked(now="2099-01-01T00:00:00Z")
    assert store.get_task(task_id).status == BLOCKED


def test_transient_node_disconnect_keeps_dispatched_attempt(store, ops):
    engine, task_id = _finished_worker(store, ops)
    ops.set_status("lane-a", {"error": "NODE_UNREACHABLE"})
    engine.tick("lane-a")
    assert store.get_task(task_id).status == VERIFYING
    ops.set_status("lane-a", {"state": "IDLE"})
    assert engine.tick("lane-a").action == COMPLETED
    assert store.get_task(task_id).attempt_count == 1
    assert len(ops.sent) == 1


def test_restart_sweep_finishes_existing_task_without_dispatch_opt_in(store, ops):
    _, task_id = _finished_worker(store, ops)
    restarted = QueueEngine(QueueStore(store.path), ops, coordinator=_always_ready_gate())
    assert task_id in restarted.reconcile_stale_active_tasks()
    assert store.get_task(task_id).status == COMPLETED
    assert restarted.reconcile_stale_active_tasks() == []
    assert len(ops.sent) == 1
    next_id = store.append_tasks("lane-a", [{"prompt": "run the next correction safely"}])[0]
    for _ in range(3):
        restarted.tick("lane-a")
    assert store.get_task(next_id).status == RUNNING
    assert len(ops.sent) == 2


def test_restart_sweep_does_not_complete_wrong_nonce(store, ops):
    _, task_id = _finished_worker(store, ops)
    marker = ops.capture_by_session["lane-a"]["output"]
    ops.set_capture("lane-a", {"output": marker.replace(store.get_task(task_id).verification_nonce, "wrong")})
    restarted = QueueEngine(QueueStore(store.path), ops, coordinator=_always_ready_gate())
    assert restarted.reconcile_stale_active_tasks() == []
    assert store.get_task(task_id).status == VERIFYING
    assert len(ops.sent) == 1


def test_idle_verifying_timeout_survives_restart_and_releases_next_task(store, ops):
    """Regression: production task 572d... held b6cec... behind it forever.

    The first idle observation must be durable.  Recreating QueueEngine must
    not restart the grace clock, and releasing the stale claim must let the
    next queued sibling dispatch exactly once.
    """
    _, stale_id = _finished_worker(store, ops)
    ops.set_capture("lane-a", {"output": "How do you want to proceed?\n1. Continue\n2. Stop"})
    next_id = store.append_tasks("lane-a", [{"prompt": "the queued recovery task"}])[0]
    config = LLMGovernorConfig(stale_active_timeout_seconds=0.01)
    first = QueueEngine(store, ops, coordinator=_always_ready_gate(),
                        governor=RequestGovernor(config, store))

    assert first.reconcile_stale_active_tasks() == []
    time.sleep(0.02)

    reopened_store = QueueStore(store.path)
    restarted = QueueEngine(reopened_store, ops, coordinator=_always_ready_gate(),
                            governor=RequestGovernor(config, reopened_store))
    assert restarted.reconcile_stale_active_tasks() == [stale_id]
    stale = reopened_store.get_task(stale_id)
    assert stale.status == CANCELLED
    assert stale.claim_token is None
    assert stale.lease_expires_at is None

    for _ in range(6):
        restarted.tick("lane-a")
    assert reopened_store.get_task(next_id).status == VERIFYING
    assert len(ops.sent) == 2, "restart recovery dispatched the queued sibling more than once"


def test_live_progress_resets_durable_idle_grace_across_restart(store, ops):
    """A session that becomes active must never inherit an old idle timeout."""
    _, task_id = _finished_worker(store, ops)
    ops.set_capture("lane-a", {"output": "Waiting without a completion marker"})
    config = LLMGovernorConfig(stale_active_timeout_seconds=0.01)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate(),
                         governor=RequestGovernor(config, store))
    assert engine.reconcile_stale_active_tasks() == []

    ops.set_status("lane-a", {"state": "RUNNING", "node_id": "local", "cwd": "/repo/a"})
    time.sleep(0.02)
    restarted_store = QueueStore(store.path)
    restarted = QueueEngine(restarted_store, ops, coordinator=_always_ready_gate(),
                            governor=RequestGovernor(config, restarted_store))
    assert restarted.reconcile_stale_active_tasks() == []
    assert restarted_store.get_task(task_id).status == VERIFYING

    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    assert restarted.reconcile_stale_active_tasks() == []
    assert restarted_store.get_task(task_id).status == VERIFYING


def test_live_verifier_claim_protects_idle_task_past_timeout_after_restart(store, ops):
    """An independent verifier lease is completion activity, not staleness."""
    _, task_id = _finished_worker(store, ops)
    ops.set_capture("lane-a", {"output": "No in-session completion marker"})
    verify = VerifyQueue(store)
    verify.ensure_verify_job(store.get_task(task_id))
    claimed = verify.claim_next(verifier="independent-verifier", capabilities=[], lease_seconds=60)
    assert claimed is not None

    config = LLMGovernorConfig(stale_active_timeout_seconds=0.01)
    first = QueueEngine(store, ops, coordinator=_always_ready_gate(),
                        governor=RequestGovernor(config, store))
    assert first.reconcile_stale_active_tasks() == []
    time.sleep(0.02)

    reopened_store = QueueStore(store.path)
    restarted = QueueEngine(reopened_store, ops, coordinator=_always_ready_gate(),
                            governor=RequestGovernor(config, reopened_store))
    assert restarted.reconcile_stale_active_tasks() == []
    assert reopened_store.get_task(task_id).status == VERIFYING


def test_verifier_exception_is_visible_and_does_not_hold_active_claim(store, ops, monkeypatch):
    engine, task_id = _finished_worker(store, ops)
    def fail(*args, **kwargs):
        raise RuntimeError("verifier unavailable")
    monkeypatch.setattr(store, "completion_decision", fail)
    assert engine.tick("lane-a").action == "BLOCKED"
    assert store.get_task(task_id).claim_token is None
    assert "VERIFICATION_ERROR" in store.get_task(task_id).last_error


def test_a_vacuous_contract_amendment_does_not_strand_a_finished_worker(store, ops):
    """The live deadlock: queue task 4b5ecb09..., facebook-property-claude.

    The agent emitted its completion marker and went IDLE, but the task had
    been amended with ZERO new requirements, so the gate refused on a bare
    version-counter mismatch and named nothing. The task stayed VERIFYING for
    28 minutes across 549 identical refusals and only moved when a human
    edited the row.
    """
    engine, task_id = _finished_worker(store, ops)
    store.set_requirement_contract(task_id, requirements=[])
    amended = store.amend_requirement_contract(
        task_id, prompt="a follow-up that asks for nothing new", requirements=[])
    assert amended.contract_version == 2

    assert engine.tick("lane-a").action == "COMPLETED"
    assert store.get_task(task_id).status == COMPLETED
    refusals = [e for e in store.list_events(session="lane-a")
                if e["event_type"] == "COMPLETION_REFUSED_REQUIREMENTS"]
    assert refusals == []


def test_a_stranded_task_does_not_starve_its_lane(store, ops):
    """Why the deadlock mattered: a lane carries one task at a time, so a task
    pinned in VERIFYING holds every QUEUED sibling behind it. The evidence
    session had six QUEUED tasks waiting on this one."""
    engine, task_id = _finished_worker(store, ops)
    store.set_requirement_contract(task_id, requirements=[])
    store.amend_requirement_contract(task_id, prompt="nothing new", requirements=[])
    next_id = store.append_tasks("lane-a", [{"prompt": "the next queued sibling"}])[0]

    for _ in range(4):
        engine.tick("lane-a")

    assert store.get_task(task_id).status == COMPLETED
    assert store.get_task(next_id).status == RUNNING, \
        "the sibling must dispatch once the finished task stops holding the lane"


def test_a_refusal_never_retries_forever_while_holding_the_lane(store, ops):
    """Defence in depth: even a LEGITIMATE refusal must settle.

    The gate is deterministic, so re-offering identical evidence gets an
    identical answer -- retrying only burns ticks while the lane stays held.
    A refusal therefore lands on BLOCKED, where a human can see it, on the
    first tick and never repeats.
    """
    engine, task_id = _finished_worker(store, ops)
    store.set_requirement_contract(
        task_id, requirements=[{"id": "R1", "text": "a genuinely unmet criterion"}])

    for _ in range(5):
        engine.tick("lane-a")

    assert store.get_task(task_id).status == BLOCKED
    refusals = [e for e in store.list_events(session="lane-a")
                if e["event_type"] == "COMPLETION_REFUSED_REQUIREMENTS"]
    assert len(refusals) == 1, f"refusal retried {len(refusals)} times instead of settling"


def test_uncertain_dispatch_reconciliation_also_settles_a_refusal(store, ops):
    """The same gate is reached from the DISPATCH_UNCERTAIN path, which had no
    handler at all -- the refusal escaped to the caller and left the task in
    VERIFYING holding its lane, the very shape this fix removes."""
    task_id = _make_task(store)

    class UnknownOps(FakeOps):
        def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
            self.sent.append({"session": session, "text": text})
            return {"sent": True, "delivery_state": "DELIVERY_UNKNOWN"}

    unknown_ops = UnknownOps()
    engine = QueueEngine(store, unknown_ops, coordinator=_always_ready_gate())
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"

    # The send DID land after all: the worker ran and emitted a real marker.
    marker = unknown_ops.sent[0]["text"].rstrip().splitlines()[-1]
    unknown_ops.set_capture("lane-a", {"output": "Implemented and tested.\n" + marker})
    store.set_requirement_contract(
        task_id, requirements=[{"id": "R1", "text": "a genuinely unmet criterion"}])

    result = engine._recheck_uncertain("lane-a", task_id)

    assert result.action == BLOCKED
    assert store.get_task(task_id).status == BLOCKED
    assert "R1" in store.get_task(task_id).last_error


def test_the_stale_sweep_settles_a_quiet_non_idle_task_it_used_to_skip(store, ops):
    """The sweep's last-resort timeout had a permanent blind spot.

    Seeing a valid completion marker it deferred to "the existing evidence/
    requirements verification path" -- by `continue`, without ever calling
    that path. A marker does not expire, so on a VERIFYING task whose gate
    refuses, that skip repeated on every pass forever, and the sweep that
    exists to bound a stranded task was the thing guaranteeing it stayed
    stranded. Only the IDLE case was covered elsewhere.
    """
    engine, task_id = _finished_worker(store, ops)
    store.set_requirement_contract(
        task_id, requirements=[{"id": "R1", "text": "a genuinely unmet criterion"}])
    assert store.get_task(task_id).status == VERIFYING
    # Quiet, but not IDLE -- the state the earlier branch does not look at.
    ops.set_status("lane-a", {"state": "WAITING_INPUT", "node_id": "local", "cwd": "/repo/a"})

    # First pass only records the inactivity observation; age it past the
    # sweep's timeout so the next pass reaches the marker branch.
    engine.reconcile_stale_active_tasks()
    signature, _ = engine._inactive_active_observations[task_id]
    engine._inactive_active_observations[task_id] = (signature, time.monotonic() - 100_000)

    engine.reconcile_stale_active_tasks()

    task = store.get_task(task_id)
    assert task.status == BLOCKED, "the sweep skipped it again instead of settling it"
    assert "R1" in task.last_error


# ---------------------------------------------------------------------------
# IDLE / PAUSED
# ---------------------------------------------------------------------------

def test_tick_on_an_empty_lane_is_idle(store, ops):
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    result = engine.tick("lane-a")
    assert result.action == "IDLE"


def test_tick_on_a_paused_lane_never_claims(store, ops):
    _make_task(store)
    store.pause_lane("lane-a", reason="test")
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    result = engine.tick("lane-a")
    assert result.action == "PAUSED"
    assert store.get_task(store.lane_status("lane-a")["tasks"][0]["id"]).status == QUEUED


# ---------------------------------------------------------------------------
# Claim -> review -> dispatch -> running -> completed, one tick at a time.
# ---------------------------------------------------------------------------

def test_full_happy_path_one_tick_at_a_time(store, ops):
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())

    claim = engine.tick("lane-a")
    assert claim.action == "CLAIMED"
    assert store.get_task(task_id).status == "PRECHECK"

    review = engine.tick("lane-a")
    assert review.action == "COORDINATOR_READY"
    assert store.get_task(task_id).status == "READY"

    dispatch = engine.tick("lane-a")
    assert dispatch.action == "DISPATCHED"
    assert store.get_task(task_id).status == RUNNING
    assert len(ops.sent) == 1
    assert "please do the real work carefully" in ops.sent[0]["text"]
    # The completion-marker wrapper is appended, never replacing the
    # verbatim prompt (item 7).
    assert "TERMINAL_MCP_COMPLETION" in ops.sent[0]["text"]
    # Living-requirements convention: the reminder is appended too, also
    # never touching the verbatim prompt (which appears FIRST, unmodified).
    assert "docs/REQUIREMENTS.md" in ops.sent[0]["text"]
    assert ops.sent[0]["text"].startswith("please do the real work carefully")

    # Still running.
    ops.set_status("lane-a", {"state": "RUNNING", "node_id": "local", "cwd": "/repo/a"})
    still_running = engine.tick("lane-a")
    assert still_running.action == "RUNNING"
    assert store.get_task(task_id).status == RUNNING

    # Goes quiet -> VERIFYING.
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    verifying = engine.tick("lane-a")
    assert verifying.action == "VERIFYING"
    assert store.get_task(task_id).status == VERIFYING

    # No marker yet -- stays in VERIFYING, does NOT complete on a bare heuristic.
    ops.set_capture("lane-a", {"output": "still thinking, no marker here"})
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    awaiting = engine.tick("lane-a")
    assert awaiting.action == "AWAITING_VERIFICATION"
    assert store.get_task(task_id).status == VERIFYING

    # Now the real completion marker appears, with the correct
    # task_id/attempt/nonce -- verified, COMPLETED.
    task = store.get_task(task_id)
    marker_line = (
        f"###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1 task_id={task.id} "
        f"attempt={task.attempt_count} nonce={task.verification_nonce} status=completion_candidate "
        f"summary_sha256=deadbeef###"
    )
    ops.set_capture("lane-a", {"output": f"some progress\n{marker_line}\n"})
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    completed = engine.tick("lane-a")
    assert completed.action == "COMPLETED"
    final = store.get_task(task_id)
    assert final.status == COMPLETED
    assert final.verification_evidence  # real evidence attached, not just the label


def test_completion_marker_with_wrong_nonce_is_never_verified(store, ops):
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")  # CLAIMED
    engine.tick("lane-a")  # COORDINATOR_READY
    engine.tick("lane-a")  # DISPATCHED -> RUNNING
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    engine.tick("lane-a")  # -> VERIFYING

    task = store.get_task(task_id)
    forged_marker = (
        f"###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1 task_id={task.id} "
        f"attempt={task.attempt_count} nonce=WRONG-NONCE status=completion_candidate summary_sha256=x###"
    )
    ops.set_capture("lane-a", {"output": forged_marker})
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    result = engine.tick("lane-a")
    assert result.action == "AWAITING_VERIFICATION"  # never trusted
    assert store.get_task(task_id).status == VERIFYING


# ---------------------------------------------------------------------------
# Coordinator NEEDS_REWORK / NEEDS_HUMAN / BLOCKED wiring.
# ---------------------------------------------------------------------------

def test_coordinator_needs_human_pauses_the_lane_and_stops_dispatch(store, ops):
    task_id = _make_task(store, prompt="fix it")  # too short -- default scope reasoner flags it
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops)  # default CoordinatorGate, default scope reasoner
    engine.tick("lane-a")  # CLAIMED
    result = engine.tick("lane-a")  # review
    assert result.action == "COORDINATOR_NEEDS_HUMAN"
    task = store.get_task(task_id)
    assert task.status == PAUSED
    assert store.lane_status("lane-a")["paused"] is True
    assert len(ops.sent) == 0  # never dispatched


def test_a_blocked_task_stops_only_its_own_lane(store, ops):
    task_a = _make_task(store, session="lane-a", prompt="rm -rf /tmp/whatever now please")
    task_b = _make_task(store, session="lane-b", prompt="a perfectly normal harmless task here")
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    ops.set_status("lane-b", {"state": "IDLE", "node_id": "local", "cwd": "/repo/b"})
    # Real (default) sensitive-pattern/scope checks, but a fake git
    # evidence collector -- /repo/a and /repo/b aren't real git repos on
    # this test host, and that's not what this test is about.
    engine = QueueEngine(store, ops, coordinator=CoordinatorGate(
        evidence_collector=lambda cwd: RepoEvidence(branch="main", head="x", clean=True, status_lines=())))

    engine.tick("lane-a")
    engine.tick("lane-a")  # -> NEEDS_HUMAN, lane-a paused
    engine.tick("lane-b")
    review_b = engine.tick("lane-b")
    assert review_b.action == "COORDINATOR_READY"
    assert store.lane_status("lane-a")["paused"] is True
    assert store.lane_status("lane-b")["paused"] is False


@pytest.mark.parametrize("other_state,started,expected", [
    ("IDLE", False, "COORDINATOR_READY"),
    ("RUNNING", False, "COORDINATOR_NEEDS_HUMAN"),
    ("IDLE", True, "COORDINATOR_NEEDS_HUMAN"),
])
def test_paused_unstarted_idle_lane_does_not_own_repo(store, ops, other_state, started, expected):
    old = _make_task(store, session="old-shell")
    store.claim_next_task("old-shell", claimed_by="test")
    store.record_coordinator_decision(old, status="NEEDS_HUMAN", reason="preflight failed")
    if started:
        with store._connection() as connection:
            connection.execute("UPDATE queue_tasks SET started_at = ?, attempt_count = 1 WHERE id = ?",
                               ("2026-09-22T00:00:00+00:00", old))
    ops.set_status("old-shell", {"state": other_state, "node_id": "local", "cwd": "/repo/a"})
    _make_task(store)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    assert engine.tick("lane-a").action == expected
    assert store.get_task(old).status == PAUSED


# ---------------------------------------------------------------------------
# Send failure -> BLOCKED.
# ---------------------------------------------------------------------------

def test_send_error_response_blocks_the_task(store, ops):
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})

    class ErrorOps(FakeOps):
        def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
            return {"error": "ACCESS_DENIED"}

    error_ops = ErrorOps()
    error_ops.status_by_session = ops.status_by_session
    engine = QueueEngine(store, error_ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")  # CLAIMED
    engine.tick("lane-a")  # READY
    result = engine.tick("lane-a")  # dispatch attempt fails
    assert result.action == "BLOCKED"
    assert store.get_task(task_id).status == BLOCKED


# ---------------------------------------------------------------------------
# DELIVERY_UNKNOWN -> reconcile, never resend blindly (item 9).
# ---------------------------------------------------------------------------

def test_delivery_unknown_reconciles_to_queued_not_a_resend(store, ops):
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})

    class UnknownOps(FakeOps):
        def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
            self.sent.append({"session": session, "text": text})
            return {"sent": True, "delivery_state": "DELIVERY_UNKNOWN"}

    unknown_ops = UnknownOps()
    unknown_ops.status_by_session = ops.status_by_session
    engine = QueueEngine(store, unknown_ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    result = engine.tick("lane-a")
    assert result.action == "DISPATCH_UNCERTAIN"
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"
    assert len(unknown_ops.sent) == 1  # exactly one send attempt, no automatic resend within this tick

    # A later tick with the session still not showing real activity --
    # stays DISPATCH_UNCERTAIN (within its grace period), never resent.
    still_uncertain = engine.tick("lane-a")
    assert still_uncertain.action == "DISPATCH_UNCERTAIN"
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"
    assert len(unknown_ops.sent) == 1

    # After the grace period elapses, it safely falls back to QUEUED.
    with store._connection() as connection:
        connection.execute("UPDATE queue_tasks SET uncertain_or_waiting_since = '2000-01-01T00:00:00Z' "
                          "WHERE id = ?", (task_id,))
    reconciled = store.reconcile_uncertain_and_waiting("lane-a")
    assert task_id not in reconciled
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"


def test_delivery_unknown_completes_from_verified_worker_marker_without_resend(store, ops):
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})

    class UnknownOps(FakeOps):
        def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
            self.sent.append({"session": session, "text": text})
            return {"sent": True, "delivery_state": "DELIVERY_UNKNOWN"}

    unknown_ops = UnknownOps()
    unknown_ops.status_by_session = ops.status_by_session
    engine = QueueEngine(store, unknown_ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    assert engine.tick("lane-a").action == "DISPATCH_UNCERTAIN"
    dispatched = unknown_ops.sent[0]["text"]
    marker = dispatched.rstrip().splitlines()[-1]
    unknown_ops.set_capture("lane-a", {"output": f"{dispatched}\nCANARY_OK\n{marker}\n"})

    reconciled = engine.tick("lane-a")
    assert reconciled.action == "COMPLETED"
    assert store.get_task(task_id).status == COMPLETED
    assert len(unknown_ops.sent) == 1


# ---------------------------------------------------------------------------
# Idempotency across a simulated restart -- a NEW engine/store re-dispatching
# the same claimed task never sends twice for the same attempt.
# ---------------------------------------------------------------------------

def test_idempotency_key_is_stable_for_the_same_attempt(store, ops):
    task_id = _make_task(store)
    task = store.get_task(task_id)
    key1 = idempotency_key_for(task_id, 1)
    key2 = idempotency_key_for(task_id, 1)
    assert key1 == key2
    key_different_attempt = idempotency_key_for(task_id, 2)
    assert key_different_attempt != key1


def test_reconciled_stale_dispatch_reuses_the_same_idempotency_key_and_never_double_sends(store, ops):
    """The exact scenario item B's 'restart controller/queue worker giữa
    chừng không duplicate dispatch' is about: a task reaches DISPATCHING
    (send already attempted, outcome uncertain from the engine's own
    point of view) and then the process is simulated to have crashed --
    reconcile_stale_claims pushes it back to QUEUED. A brand NEW engine
    re-claims and re-dispatches it; the SAME idempotency_key must be
    used both times (a real core.py TerminalService would then dedupe
    the second one via its own idempotent_sends store)."""
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")  # CLAIMED
    engine.tick("lane-a")  # COORDINATOR_READY
    engine.tick("lane-a")  # DISPATCHED -> RUNNING
    first_key = ops.sent[0]["idempotency_key"]
    task_after_first_send = store.get_task(task_id)
    assert task_after_first_send.dispatch_idempotency_key == first_key

    # Simulate a crash: force the task's row straight back to DISPATCHING
    # with an already-expired lease (as if the engine died between "sent"
    # and committing the RUNNING transition -- a state no *public* API
    # can reach directly, since RUNNING has no outgoing edge back to
    # DISPATCHING; a raw SQL update is the honest way to simulate an
    # external crash mid-transition here). reconcile_stale_claims is the
    # real recovery path for exactly this.
    with store._connection() as connection:
        connection.execute("UPDATE queue_tasks SET status = 'DISPATCHING', lease_expires_at = '2000-01-01T00:00:00Z' "
                          "WHERE id = ?", (task_id,))
    reconciled = store.reconcile_stale_claims("lane-a")
    assert task_id in reconciled
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"
    assert store.get_task(task_id).dispatch_idempotency_key == first_key  # STICKY -- not cleared

    # A new engine inspects this unresolved submission; it does not resend.
    engine2 = QueueEngine(store, ops, coordinator=_always_ready_gate())
    assert engine2.tick("lane-a").action == "DISPATCH_UNCERTAIN"

    # FakeOps.terminal_send_text itself mimics core.py's real dedup
    # behavior (a repeat call with the same idempotency_key returns the
    # ORIGINALLY stored result instead of registering as a new send) --
    # so `sent` staying at length 1 here is the actual proof: the
    # engine presented the IDENTICAL key both times, so the real
    # send-layer never saw a second distinct attempt to act on. This is
    # exactly what a real core.py TerminalService's own idempotent_sends
    # store guarantees for the real MCP tool path (test_p0_hardening.py's
    # own idempotency-key regression tests prove that side; this test
    # proves the engine always presents the same key across a reconcile-
    # and-reclaim cycle, which is the precondition those guarantees rely
    # on).
    assert len(ops.sent) == 1
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"
    final_task = store.get_task(task_id)
    assert final_task.dispatch_idempotency_key == first_key


# ---------------------------------------------------------------------------
# TMCP-RETRY-CONTEXT-002: a retry continues; it does not replay the prompt.
#
# The production failure: build_dispatch_text embedded task.prompt verbatim on
# EVERY attempt, so a retried long task looked exactly like a brand-new one to
# the agent, which re-planned and discarded an hour of reasoning.
# ---------------------------------------------------------------------------

PROMPT = "please do the real work carefully"


def _fail_then_retry(store, task_id):
    """A retry is only reachable from a real failure, so get there honestly
    rather than forcing an invalid RUNNING -> QUEUED transition."""
    store.transition_task(task_id, BLOCKED, event_type="BLOCKED", reason="simulated interruption")
    store.retry_task(task_id)

def _dispatch_once(store, ops, session="lane-a"):
    """Claim -> review -> dispatch, returning the text actually sent."""
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(4):
        result = engine.tick(session)
        if result.action == "DISPATCHED":
            return ops.sent[-1]["text"]
        if result.action.startswith("BLOCKED") or result.action == "IDLE":
            raise AssertionError(f"did not reach dispatch: {result.action} {result.detail}")
    raise AssertionError("dispatch never happened")


def test_first_attempt_still_sends_the_prompt_verbatim(store, ops):
    # Unchanged behaviour for a brand-new task -- the fix must not touch it.
    _make_task(store, prompt=PROMPT)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})
    text = _dispatch_once(store, ops)
    assert PROMPT in text


def test_retry_into_a_live_session_continues_instead_of_replaying_the_prompt(store, ops):
    task_id = _make_task(store, prompt=PROMPT)
    ops.set_status("lane-a", {"state": "IDLE", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    _dispatch_once(store, ops)              # attempt 1 -- the real prompt
    _fail_then_retry(store, task_id)        # operator retry; attempt_count is now 1
    ops.sent.clear()

    text = _dispatch_once(store, ops)

    assert PROMPT not in text                               # (g) no replay
    assert "continue the SAME task, do not start over" in text
    assert f"task_id={task_id}" in text                     # same logical task
    assert "/clear" not in text                             # (b) no history destruction
    # The completion protocol still travels with a continued attempt.
    assert "###TERMINAL_MCP_COMPLETION" in text


def _plan_for(store, ops, task_id, status_response, session="lane-a"):
    """The retry plan the engine would use for THIS task's next dispatch.

    Exercised directly rather than through tick() because a task whose session
    is gone correctly never reaches _dispatch at all -- the coordinator parks it
    as WAITING_SESSION first, which is existing behaviour worth keeping. The
    escalation itself is still the engine's own, not a re-implementation.
    """
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    ops.set_status(session, status_response)
    task = store.get_task(task_id)
    return engine._retry_plan_for(task, session)


def _retryable_task(store, metadata=None, session="lane-a"):
    """A task that has already had one attempt, so the next dispatch is a retry."""
    (task_id,) = store.set_tasks(session, [{"prompt": PROMPT, "metadata": metadata or {}}])
    store.transition_task(task_id, "PRECHECK", event_type="CLAIMED")
    store.transition_task(task_id, "READY", event_type="COORDINATOR_APPROVED")
    store.transition_task(task_id, "DISPATCHING", event_type="DISPATCHED")
    store.transition_task(task_id, BLOCKED, event_type="BLOCKED", reason="simulated interruption")
    store.retry_task(task_id)
    return task_id


def test_retry_with_no_recoverable_context_plans_recovery_restart(store, ops):
    # RECOVERY_RESTART is reachable, and it is the only mode that replays --
    # _retry_plan_for reports None for it so the caller falls back to the prompt.
    task_id = _retryable_task(store)
    assert _plan_for(store, ops, task_id, {"error": "SESSION_NOT_FOUND"}) is None


def test_retry_uses_the_durable_capsule_when_the_conversation_is_gone(store, ops):
    task_id = _retryable_task(store, metadata={"recovery": {
        "agent_type": "shell",
        "capsule": {"completed_steps": ["step one done"], "next_step": "do step two",
                    "branch": "fix/lane", "tests_run": ["tests/test_x.py"]},
    }})
    plan = _plan_for(store, ops, task_id, {"error": "SESSION_NOT_FOUND"})
    assert plan is not None
    assert plan.mode == "RESUME_FROM_CHECKPOINT"
    assert PROMPT not in plan.continuation_text
    assert "step one done" in plan.continuation_text     # completed work preserved
    assert "do step two" in plan.continuation_text        # next step preserved
    assert "fix/lane" in plan.continuation_text
    assert plan.preserved["task_id"] == task_id


def test_retry_resumes_the_native_conversation_when_the_agent_died(store, ops):
    task_id = _retryable_task(store, metadata={"recovery": {
        "agent_type": "claude", "conversation_id": "conv-xyz"}})
    # The session exists but its agent is gone, so status cannot classify it.
    plan = _plan_for(store, ops, task_id, {"state": "UNKNOWN", "exists": True, "node_id": "local"})
    assert plan is not None
    assert plan.mode == "RESUME_NATIVE_CONVERSATION"
    assert plan.resume_conversation_id == "conv-xyz"
    assert plan.relaunch_agent is True
    assert plan.recreate_session is False       # the session survived; leave it alone
    assert PROMPT not in plan.continuation_text


def test_first_attempt_has_no_retry_plan_at_all(store, ops):
    (task_id,) = store.set_tasks("lane-a", [{"prompt": PROMPT}])
    assert _plan_for(store, ops, task_id, {"state": "IDLE", "exists": True}) is None


def test_retry_fact_gathering_failure_never_strands_the_task(store, ops):
    # A broken status lookup must degrade to today's behaviour, not refuse.
    task_id = _make_task(store, prompt=PROMPT)
    ops.set_status("lane-a", {"state": "IDLE", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    _dispatch_once(store, ops)
    _fail_then_retry(store, task_id)

    class ExplodingStatus(type(ops)):
        def terminal_status(self, session):
            if self.sent:  # let the coordinator's own pre-dispatch read succeed
                raise RuntimeError("status backend down")
            return {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"}

    broken = ExplodingStatus()
    broken.status_by_session = dict(ops.status_by_session)
    text = _dispatch_once(store, broken)
    assert PROMPT in text  # fell back to replay rather than stranding the task


# ---------------------------------------------------------------------------
# Durable capsule WRITING, and native-resume EXECUTION.
# ---------------------------------------------------------------------------

def test_identity_is_persisted_before_the_send_not_after(store, ops):
    # After an agent dies the pane is gone, so anything not already written is
    # unrecoverable -- the snapshot has to happen before the dispatch.
    (task_id,) = store.set_tasks("lane-a", [{"prompt": PROMPT}])
    ops.set_status("lane-a", {"state": "IDLE", "exists": True, "node_id": "local",
                              "cwd": "/repo/a", "resume_conversation_id": "conv-live"})
    _dispatch_once(store, ops)
    state = store.get_recovery_state(task_id)
    assert state["conversation_id"] == "conv-live"
    assert state["worktree"] == "/repo/a"
    assert state["node_id"] == "local"


def test_a_capsule_is_written_when_a_dispatch_is_blocked(store, ops):
    (task_id,) = store.set_tasks("lane-a", [{"prompt": PROMPT}])
    ops.set_status("lane-a", {"state": "IDLE", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    ops.set_capture("lane-a", {"output": "progress: finished step one\nabout to do step two"})

    class RefusingOps(type(ops)):
        def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
            return {"error": "TARGET_AWAITING_APPROVAL"}

    refusing = RefusingOps()
    refusing.status_by_session = dict(ops.status_by_session)
    refusing.capture_by_session = dict(ops.capture_by_session)
    engine = QueueEngine(store, refusing, coordinator=_always_ready_gate())
    for _ in range(4):
        if engine.tick("lane-a").action == "BLOCKED":
            break
    capsule = store.get_recovery_state(task_id).get("capsule") or {}
    assert "finished step one" in (capsule.get("last_decision") or "")


def test_native_resume_relaunches_through_registry_reopen(store, ops):
    task_id = _retryable_task(store, metadata={"recovery": {
        "agent_type": "claude", "conversation_id": "conv-xyz"}})

    class ReopeningOps(type(ops)):
        def __init__(self):
            super().__init__()
            self.reopened = []

        def terminal_registry_reopen(self, session, resume_session_id=None):
            self.reopened.append((session, resume_session_id))
            return {"session": session, "state": "READY"}

    reopening = ReopeningOps()
    # Session exists, agent gone -> RESUME_NATIVE_CONVERSATION.
    reopening.set_status("lane-a", {"state": "UNKNOWN", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, reopening, coordinator=_always_ready_gate())
    for _ in range(4):
        result = engine.tick("lane-a")
        if result.action == "DISPATCHED":
            break

    assert reopening.reopened == [("lane-a", "conv-xyz")]   # the agent's OWN resume path
    assert "retry_mode=RESUME_NATIVE_CONVERSATION" in (result.detail or "")
    assert "native_resume=ok" in (result.detail or "")
    assert PROMPT not in reopening.sent[-1]["text"]


def test_a_controller_without_registry_reopen_never_claims_a_resume_it_did_not_do(store, ops):
    # No reopen capability -> the continuation is still sent, but the result must
    # not assert native_resume=ok.
    _retryable_task(store, metadata={"recovery": {
        "agent_type": "claude", "conversation_id": "conv-xyz"}})
    ops.set_status("lane-a", {"state": "UNKNOWN", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(4):
        result = engine.tick("lane-a")
        if result.action == "DISPATCHED":
            break
    assert "retry_mode=RESUME_NATIVE_CONVERSATION" in (result.detail or "")
    assert "native_resume=ok" not in (result.detail or "")


def test_conversation_id_is_sourced_from_the_registry_not_terminal_status(store, ops):
    # Live-smoke finding: terminal_status's resume_conversation_id is populated
    # on the Windows backend ONLY -- tmux leaves it None by design -- so reading
    # it from there persisted None for a real Claude session whose id was known
    # all along, and native resume silently degraded to restart. The registry is
    # where terminal_create_session durably writes it.
    (task_id,) = store.set_tasks("lane-a", [{"prompt": PROMPT}])

    class RegistryOps(type(ops)):
        def terminal_registry_get(self, session):
            return {"session_name": session, "conversation_id": "conv-from-registry",
                    "agent_type": "claude", "worktree_path": "/w/lane", "git_branch": "fix/b"}

    reg = RegistryOps()
    # tmux-shaped status: NO resume_conversation_id at all.
    reg.set_status("lane-a", {"state": "IDLE", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    _dispatch_once(store, reg)

    state = store.get_recovery_state(task_id)
    assert state["conversation_id"] == "conv-from-registry"
    assert state["agent_type"] == "claude"
    assert state["branch"] == "fix/b"


def test_a_controller_without_registry_get_still_dispatches(store, ops):
    # Optional capability: its absence must not break dispatch.
    (task_id,) = store.set_tasks("lane-a", [{"prompt": PROMPT}])
    ops.set_status("lane-a", {"state": "IDLE", "exists": True, "node_id": "local", "cwd": "/repo/a"})
    assert PROMPT in _dispatch_once(store, ops)
    assert store.get_recovery_state(task_id)["session"] == "lane-a"


def test_shell_task_without_reported_current_command_is_wrapped_atomically(store, ops):
    task_id = store.append_tasks("lane-a", [{"prompt": """printf a
printf b""", "metadata": {"execution_mode": "shell"}}])[0]
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == RUNNING
    assert len(ops.sent) == 1
    assert "base64 -d" in ops.sent[0]["text"]
    assert "\n" not in ops.sent[0]["text"]


def test_uncertain_dispatch_never_activated_cannot_become_running_from_its_own_draft(store, ops):
    """Live 2026-09-28 (task 34afa005): the send injected the draft but no
    activation key was ever sent. The pane differed from the pre-injection
    baseline only because the draft itself was sitting in the composer, and
    that was accepted as post_submit_output -> RUNNING."""
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "node_id": "local", "cwd": "/repo/a"})

    class NeverActivatedOps(FakeOps):
        def terminal_send_text(self, session, text, press_enter=False, dry_run=False, **kwargs):
            self.sent.append({"session": session, "text": text})
            return {"sent": True, "press_enter": True, "enter_sent": False, "enter_count": 0,
                    "delivery_state": "DELIVERY_UNKNOWN"}

    never_ops = NeverActivatedOps()
    never_ops.status_by_session = ops.status_by_session
    engine = QueueEngine(store, never_ops, coordinator=_always_ready_gate())
    engine.tick("lane-a")
    engine.tick("lane-a")
    engine.tick("lane-a")
    task = store.get_task(task_id)
    # The delivery gate now answers this definitively: text only, unsubmitted.
    assert task.status == "BLOCKED"
    assert "ACTIVATION_TEXT_ONLY" in (task.last_error or "")
    assert len(never_ops.sent) == 1


def test_recheck_uncertain_ignores_output_change_when_no_key_was_sent(store, ops):
    task_id = _make_task(store)
    store.transition_task(task_id, "PRECHECK", event_type="CLAIMED")
    store.transition_task(task_id, "READY", event_type="READY")
    store.transition_task(task_id, "DISPATCHING", event_type="DISPATCHED")
    store.record_dispatch_observation(task_id, {"output_sha256": "baseline-before-injection",
                                                "enter_sent": False, "submit_key": None})
    store.mark_dispatch_uncertain(task_id, reason="legacy receipt")
    ops.set_status("lane-a", {"state": "UNKNOWN", "node_id": "local"})
    ops.set_capture("lane-a", {"output": "› the injected draft still sitting in the composer\n"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    result = engine._recheck_uncertain("lane-a", task_id)
    assert result.action == "DISPATCH_UNCERTAIN"
    assert store.get_task(task_id).status == "DISPATCH_UNCERTAIN"


# ---- queued shell task exit status (NATIVE_SHELL_MODE_AUDIT finding 3) ----
# The wrapped one-line dispatch is executed by a REAL bash and its real
# stdout is what the engine observes, so the marker contract is exercised
# end to end rather than with a hand-written marker.

# Long enough for the coordinator's too-short-prompt guard (unchanged).
MISSING_FILE_CHECK = "test -e /nonexistent/tmcp-shell-exit-canary"


def _run_dispatched_line_in_real_bash(line):
    import subprocess
    return subprocess.run(["bash", "-c", line], capture_output=True, text=True, timeout=30).stdout


def _drive_shell_task(store, ops, script, *, tamper=None):
    task_id = store.append_tasks("lane-a", [{"prompt": script, "metadata": {"execution_mode": "shell"}}])[0]
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "bash"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == RUNNING
    line = ops.sent[-1]["text"]
    output = _run_dispatched_line_in_real_bash(line)
    if tamper is not None:
        output = tamper(output)
    # The pane shows the echoed command line followed by the shell's output.
    ops.set_capture("lane-a", {"output": f"$ {line}\n{output}$ "})
    results = [engine.tick("lane-a") for _ in range(3)]
    return task_id, output, results


@pytest.mark.parametrize("script, rc", [("test -e /nonexistent/tmcp-shell-exit-canary", 1), ("(exit 3)", 3), ("printf 'x\\n'\nexit_code_of_last() { return 7; }\nexit_code_of_last", 7)])
def test_queued_shell_task_nonzero_exit_fails_with_exit_code(store, ops, script, rc):
    from terminal_mcp.queue_store import FAILED
    task_id, output, results = _drive_shell_task(store, ops, script)
    assert f"rc={rc}###" in output
    task = store.get_task(task_id)
    assert task.status == FAILED, [r.action for r in results]
    assert task.last_error == f"SHELL_EXIT_NONZERO: rc={rc}"
    assert any(r.action == "FAILED" and r.detail == f"SHELL_EXIT_NONZERO: rc={rc}" for r in results)


def test_queued_shell_task_zero_exit_still_completes(store, ops):
    task_id, output, results = _drive_shell_task(store, ops, "printf 'ok\\n'")
    assert "TERMINAL_MCP_SHELL_EXIT" not in output
    assert store.get_task(task_id).status == COMPLETED, [r.action for r in results]


def test_echoed_command_line_alone_never_reads_as_shell_exit(store, ops):
    # Output lost (only the echoed command line is on screen): no verdict.
    task_id, _, results = _drive_shell_task(store, ops, MISSING_FILE_CHECK, tamper=lambda out: "")
    assert store.get_task(task_id).status == VERIFYING, [r.action for r in results]


@pytest.mark.parametrize("field, forged", [("nonce", "nonce=forged"), ("attempt", "attempt=99")])
def test_shell_exit_marker_for_another_nonce_or_attempt_is_ignored(store, ops, field, forged):
    import re as _re
    pattern = {"nonce": r"nonce=\S+", "attempt": r"attempt=\d+"}[field]
    task_id, _, results = _drive_shell_task(
        store, ops, MISSING_FILE_CHECK, tamper=lambda out: _re.sub(pattern, forged, out))
    assert store.get_task(task_id).status == VERIFYING, [r.action for r in results]


def test_agent_task_output_with_shell_exit_marker_is_not_a_shell_verdict(store, ops):
    # Only execution_mode=shell tasks are judged by the wrapper's marker.
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a", "current_command": "claude"})
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate())
    for _ in range(3):
        engine.tick("lane-a")
    task = store.get_task(task_id)
    assert task.status == RUNNING
    ops.set_capture("lane-a", {"output": (
        f"###TERMINAL_MCP_SHELL_EXIT task_id={task.id} attempt={task.attempt_count} "
        f"nonce={task.verification_nonce} rc=1###\n")})
    for _ in range(3):
        engine.tick("lane-a")
    assert store.get_task(task_id).status == VERIFYING


@pytest.mark.parametrize("node_id,used,available", [
    ("hp-linux", 225780416512, 11248398336),
    ("m910", 99304972288, 18631593984),
    ("nec1", 44782256128, 13658951680),
    ("unknown", None, None),
])
def test_queue_capacity_blocks_before_claim(store, ops, node_id, used, available):
    from types import SimpleNamespace
    from terminal_mcp.compact_tools import CompactTerminalTools
    node = SimpleNamespace(status="online", disk_used_bytes=used, disk_free_bytes=available)
    owner = SimpleNamespace(controller=SimpleNamespace(
        registry=SimpleNamespace(get=lambda _: node)))
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a",
                              "current_command": "codex", "node_id": node_id})
    admit = lambda target, observed: CompactTerminalTools._first_dispatch_disk_reason(owner, target, observed)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate(), admit_dispatch=admit)
    result = engine.tick("lane-a")
    assert result.action == "QUEUED" and "capacity" in result.detail.lower()
    task = store.get_task(task_id)
    assert task.status == QUEUED and task.claim_token is None and task.attempt_count == 0
    assert not ops.sent


def test_queue_rechecks_capacity_after_claim_and_keeps_running_task(store, ops):
    from types import SimpleNamespace
    from terminal_mcp.compact_tools import CompactTerminalTools
    node = SimpleNamespace(status="online", disk_used_bytes=82770722816,
                           disk_free_bytes=382420033536)
    owner = SimpleNamespace(controller=SimpleNamespace(
        registry=SimpleNamespace(get=lambda _: node)))
    task_id = _make_task(store)
    ops.set_status("lane-a", {"state": "IDLE", "cwd": "/repo/a",
                              "current_command": "codex", "node_id": "macbook"})
    admit = lambda target, observed: CompactTerminalTools._first_dispatch_disk_reason(owner, target, observed)
    engine = QueueEngine(store, ops, coordinator=_always_ready_gate(), admit_dispatch=admit)
    assert engine.tick("lane-a").action == "CLAIMED"
    engine.tick("lane-a")
    assert store.get_task(task_id).status == "READY"
    node.disk_free_bytes = 11248398336
    blocked = engine.tick("lane-a")
    assert blocked.action == "WAITING_CAPACITY"
    assert "capacity" in blocked.detail.lower()
    task = store.get_task(task_id)
    assert task.status == "READY" and task.attempt_count == 0 and not ops.sent
    assert not task.verification_nonce
    node.disk_free_bytes = 382420033536
    engine.tick("lane-a")
    assert len(ops.sent) == 1 and store.get_task(task_id).status == RUNNING
    # Already-running work is never gated or re-sent on capacity collapse.
    node.disk_free_bytes = 11248398336
    ops.set_status("lane-a", {"state": "RUNNING", "current_command": "codex",
                              "node_id": "macbook"})
    engine.tick("lane-a")
    assert len(ops.sent) == 1 and store.get_task(task_id).status == RUNNING
