"""Idle Codex starts directly even when legacy queue submission is enabled."""

import pytest
from types import SimpleNamespace

from terminal_mcp.audit import AuditStore
from tests.test_compact_tools import service


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_MCP_ENABLE_QUEUE", "1")
    tools, terminal, controller = service(tmp_path / 'journal.db')
    terminal.audit = AuditStore(tmp_path / 'audit.db')
    # Production status carries the routed node_id and the controller a
    # registry row for it; supply explicit positive capacity so these tests
    # exercise direct-start behavior beyond disk admission. Negative and
    # unknown-capacity cases override the registry/status below.
    original_status = controller.terminal_status
    monkeypatch.setattr(controller, 'terminal_status', lambda target: {
        'node_id': 'macbook', **original_status(target)})
    controller.registry = SimpleNamespace(get=lambda node_id: SimpleNamespace(
        status='online', disk_used_bytes=82_662_125_568,
        disk_free_bytes=382_528_630_784) if node_id else None)
    clock = [0.0]
    tools.monotonic = lambda: clock[0]
    tools.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    controller.statuses['codex'] = [
        {'state': 'IDLE', 'agent_type': 'codex', 'exists': True},
        {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True},
    ]
    controller.send_result = {'delivery_state': 'SUBMIT_CONFIRMED', 'enter_sent': True,
                              'agent_type': 'codex', 'enter_count': 1, 'submission_id': 'sub-1'}
    tools.handlers['enqueue_task'] = lambda *a, **kw: pytest.fail('direct start must never enqueue')
    tools.handlers['legacy_task_by_request_key'] = lambda key: None
    return tools, terminal, controller


def start(tools, **kwargs):
    return tools.turn(action='start', target='codex', text='inert task', timeout=1,
                      request_key='one-request', **kwargs)


def owner_row(node_id='hp-linux', *, age=0.0, instance_id='$3@1700000000',
              created_epoch=1700000000, generation=1, state='ACTIVE'):
    """A fresh, identity-bearing ACTIVE owner row (P1 hint contract)."""
    import time
    from types import SimpleNamespace
    return SimpleNamespace(state=state, node_id=node_id,
                           last_confirmed_at=time.time() - age,
                           instance_id=instance_id, created_epoch=created_epoch,
                           generation=generation)


def hinted_statuses(controller, node_id='hp-linux', *, created_epoch=1700000000):
    controller.statuses[f'{node_id}/codex'] = [
        {'state': 'IDLE', 'agent_type': 'codex', 'exists': True, 'node_id': node_id,
         'instance_id': f'$3@{created_epoch}', 'created_epoch': created_epoch},
        {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True, 'node_id': node_id,
         'instance_id': f'$3@{created_epoch}', 'created_epoch': created_epoch},
    ]


def test_idle_codex_starts_without_queue_and_observes_running(rig):
    tools, _, controller = rig
    result = start(tools)
    assert result['status'] == 'TASK_STARTED'
    assert result['mode'] == 'direct'
    assert result['task_state'] == 'RUNNING'
    assert result['submission_id'] == 'sub-1'
    assert len(controller.send_calls) == 1


def test_queue_disabled_codex_requires_durable_supervisor(rig, monkeypatch):
    monkeypatch.delenv('TERMINAL_MCP_ENABLE_QUEUE')
    result = start(rig[0])
    assert result['error'] == 'DURABLE_SUPERVISOR_UNAVAILABLE'
    assert result['dispatched'] is False and rig[2].send_calls == []


@pytest.mark.parametrize('state', ['RUNNING', 'WAITING_INPUT', 'UNKNOWN'])
def test_nonidle_codex_fails_without_input_or_queue(rig, state):
    tools, _, controller = rig
    controller.statuses['codex'] = {'state': state, 'agent_type': 'codex'}
    result = start(tools)
    assert result['status'] == 'FAILED'
    assert result['error'] == 'DIRECT_TARGET_NOT_IDLE'
    assert controller.send_calls == []


def test_acceptance_without_running_is_dispatched_unverified_without_resending(rig):
    tools, _, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex'}
    result = start(tools)
    # Submission was confirmed, so dispatched is True even though RUNNING
    # was never observed inside the deadline (rescoped from #139).
    assert result['status'] == 'TASK_DISPATCHED'
    assert result['error'] == 'EXECUTION_UNVERIFIED'
    assert result['dispatched'] is True
    assert result['task_state'] == 'START_UNVERIFIED'
    assert result['submission_id'] == 'sub-1'
    assert len(controller.send_calls) == 1
    assert tools.monotonic() <= 1.01


def test_failed_enter_never_claims_running_even_if_status_says_running(rig):
    tools, _, controller = rig
    controller.send_result = {'delivery_state': 'TEXT_SENT', 'enter_sent': False,
                              'agent_type': 'codex', 'submission_id': 'sub-1'}
    result = start(tools)
    assert result['error'] == 'DIRECT_SUBMIT_NOT_ACCEPTED'
    assert result['dispatched'] is False
    assert len(controller.send_calls) == 1


def test_legacy_request_is_not_replayed_or_migrated(rig):
    tools, _, controller = rig
    tools.handlers['legacy_task_by_request_key'] = lambda key: {'id': 'legacy-1', 'status': 'QUEUED'}
    result = start(tools)
    assert result['error'] == 'EXISTING_QUEUE_TASK'
    assert result['task_id'] == 'legacy-1'
    assert controller.send_calls == []


def test_replay_across_restart_returns_original_receipt_without_retyping(rig):
    from terminal_mcp.compact_tools import CompactTerminalTools
    tools, terminal, controller = rig
    first = start(tools)
    restarted = CompactTerminalTools(terminal, controller, handlers=tools.handlers)
    assert start(restarted) == first
    assert len(controller.send_calls) == 1


def test_same_key_different_prompt_fails_without_input(rig):
    tools, _, controller = rig
    start(tools)
    result = tools.turn(action='start', target='codex', text='different task',
                        request_key='one-request', timeout=1)
    assert result['error'] == 'IDEMPOTENCY_CONFLICT'
    assert len(controller.send_calls) == 1


def test_idle_only_guard_is_forwarded_to_mutation(rig):
    tools, _, controller = rig
    start(tools)
    assert controller.send_calls[0][-1]['require_idle'] is True


def test_crash_after_input_leaves_durable_no_replay_receipt(rig, monkeypatch):
    tools, _, controller = rig
    original = controller.terminal_send_text
    def interrupted(*a, **kw):
        original(*a, **kw)
        raise KeyboardInterrupt('simulated process loss after injection')
    monkeypatch.setattr(controller, 'terminal_send_text', interrupted)
    with pytest.raises(KeyboardInterrupt):
        start(tools)
    result = start(tools)
    assert result['error'] == 'DIRECT_DISPATCH_IN_PROGRESS'
    assert len(controller.send_calls) == 1


def test_concurrent_distinct_starts_recheck_idle_under_the_pane_lease(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from tests.test_codex_paste_settle import ComposerTransport, submit_service

    service = submit_service(tmp_path, ComposerTransport([]))
    state = {'state': 'IDLE', 'exists': True}
    injected = []
    monkeypatch.setattr(service, '_status_payload', lambda session: dict(state))
    def activate(session, text, press_enter, **kwargs):
        injected.append(text)
        time.sleep(.03)
        state['state'] = 'RUNNING'
        return {'sent': True, 'enter_sent': True, 'delivery_state': 'SUBMIT_CONFIRMED'}
    monkeypatch.setattr(service, '_send_text_and_verify_locked', activate)
    def send(key):
        return service.terminal_send_text('test-paste', key, press_enter=True,
                                         idempotency_key=key, require_idle=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, ['first', 'second']))
    assert len(injected) == 1
    assert sum(r.get('error') == 'DIRECT_TARGET_NOT_IDLE' for r in results) == 1


def test_stalled_status_probe_has_a_bound_and_never_sends(rig, monkeypatch):
    import threading
    import time
    tools, _, controller = rig
    tools.monotonic, tools.sleep = time.monotonic, time.sleep
    release = threading.Event()
    monkeypatch.setattr(controller, 'terminal_status_bounded', lambda *a: release.wait(2))
    try:
        began = time.monotonic()
        result = tools.turn(action='start', target='codex', text='inert', timeout=.03)
        assert result['error'] == 'STATUS_PROBE_TIMEOUT'
        assert time.monotonic() - began < .5
        assert controller.send_calls == []
    finally:
        release.set()


def test_real_disposable_tmux_direct_start_and_replay(tmp_path, tmux_session_factory, monkeypatch):
    # This exercises the explicitly opted-in legacy direct path. Queue-off
    # durable starts are covered by test_issue118_durable_start.py.
    monkeypatch.setenv('TERMINAL_MCP_ENABLE_QUEUE', '1')
    import hashlib
    import shlex
    import time
    from pathlib import Path

    from terminal_mcp.compact_tools import CompactTerminalTools
    from terminal_mcp.tmux import TmuxClient
    from tests.test_codex_paste_settle import PROMPT, submit_service

    import shutil
    usage = shutil.disk_usage(tmp_path)
    if usage.free < 20 * 1024 ** 3 or usage.used * 100 >= 90 * (usage.used + usage.free):
        pytest.skip(f"BLOCKED_ENVIRONMENT: real disposable tmux target capacity is {usage.free} bytes free")

    fixture = Path(__file__).parent / 'fixtures' / 'codex_bracketed_paste.py'
    command = f'exec -a codex python3 -u {shlex.quote(str(fixture))}'
    session = tmux_session_factory('test-direct-start', f'bash -c {shlex.quote(command)}')
    terminal = submit_service(tmp_path, TmuxClient())
    limit = time.monotonic() + 3
    while 'codex fixture' not in '\n'.join(terminal.tmux.capture_lines(session, 30)):
        assert time.monotonic() < limit
        time.sleep(.02)
    node = SimpleNamespace(status='online', disk_used_bytes=usage.used,
                           disk_free_bytes=usage.free)
    monkeypatch.setattr(terminal, 'registry',
                        SimpleNamespace(get=lambda _: node), raising=False)
    original_status = terminal.terminal_status
    monkeypatch.setattr(terminal, 'terminal_status', lambda target: {
        **original_status(target), 'node_id': 'disposable-local'})
    tools = CompactTerminalTools(terminal, terminal)
    tools.handlers['enqueue_task'] = lambda *a, **kw: pytest.fail('must not enqueue')
    result = tools.turn(action='start', target=session, text=PROMPT, request_key='live-once', timeout=2)
    assert result['status'] == 'TASK_STARTED', repr(dict(result))
    assert result['task_state'] == 'RUNNING'
    assert result['send']['evidence']['enter_count'] == 1
    replay = CompactTerminalTools(terminal, terminal).turn(
        action='start', target=session, text=PROMPT, request_key='live-once', timeout=2)
    assert replay == result
    pane = '\n'.join(terminal.tmux.capture_lines(session, 30))
    assert 'SUBMITTED[1]' in pane and 'SUBMITTED[2]' not in pane
    assert hashlib.sha256(PROMPT.encode()).hexdigest() in pane


def test_remote_guard_uses_a_guarded_endpoint_with_the_idempotency_key(monkeypatch):
    from terminal_mcp.node_client import RemoteNodeClient
    client = RemoteNodeClient("http://node.test:8790", "inert-test-token")
    calls = []
    monkeypatch.setattr(client, '_request', lambda *a, **kw: calls.append((a, kw)) or {"sent": True})
    result = client.send_text('codex', 'inert', True, require_idle=True, idempotency_key='once')
    assert result == {"sent": True}
    assert calls[0][0][:2] == ('POST', '/v1/sessions/codex/send-guarded')
    assert calls[0][1]['body']['idempotency_key'] == 'once'


def test_remote_unguarded_send_keeps_the_legacy_endpoint(monkeypatch):
    from terminal_mcp.node_client import RemoteNodeClient
    client = RemoteNodeClient("http://node.test:8790", "inert-test-token")
    calls = []
    monkeypatch.setattr(client, '_request', lambda *a, **kw: calls.append((a, kw)) or {"sent": True})
    client.send_text('codex', 'inert', True, require_idle=False)
    assert calls[0][0][:2] == ('POST', '/v1/sessions/codex/send')


def test_explicit_idempotency_key_takes_precedence_over_legacy_request_key(rig):
    tools, _, controller = rig
    first = start(tools, idempotency_key='explicit')
    replay = tools.turn(action='start', target='codex', text='inert task', timeout=1,
                        request_key='changed-legacy', idempotency_key='explicit')
    assert replay == first
    assert len(controller.send_calls) == 1


# --- 2026-12-02 STATUS_PROBE_TIMEOUT on durable start (live HP 591b411) ------------------
# A cold bare-name status read measured 2.9-4.1 s live (location-cache miss -> fleet scan),
# while start's pre-observation waited only 2.0 s and gave its reader the WHOLE request
# timeout. Result: FAILED STATUS_PROBE_TIMEOUT dispatched=false on the first start, and an
# orphan reader that made a quick retry fail the same way.
def _real_clock(tools):
    import time
    tools.monotonic, tools.sleep = time.monotonic, time.sleep


def test_cold_bare_name_preflight_slower_than_two_seconds_still_starts(rig, monkeypatch):
    import time
    tools, _, controller = rig
    _real_clock(tools)
    seen = []
    replies = iter([{'state': 'IDLE', 'agent_type': 'codex', 'exists': True, 'node_id': 'macbook'}])
    def slow_then_running(session, timeout_seconds):
        seen.append(timeout_seconds)
        first = next(replies, None)
        if first is not None:
            time.sleep(2.4)  # cold fleet resolution, within the preflight budget
            return first
        return {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True}
    monkeypatch.setattr(controller, 'terminal_status_bounded', slow_then_running)

    result = tools.turn(action='start', target='codex', text='inert task', timeout=8,
                        request_key='cold-bare')

    assert result['status'] == 'TASK_STARTED', result
    assert result['dispatched'] is True
    assert len(controller.send_calls) == 1


def test_preflight_reader_budget_is_bounded_and_a_dead_target_fails_retryable(rig, monkeypatch):
    import threading, time
    from terminal_mcp import compact_tools
    tools, terminal, controller = rig
    _real_clock(tools)
    monkeypatch.setattr(compact_tools, 'DIRECT_START_PREFLIGHT_SECONDS', 0.3, raising=False)
    budgets, release = [], threading.Event()
    def hang(session, timeout_seconds):
        budgets.append(timeout_seconds)
        release.wait(min(timeout_seconds, 2))
        return {'error': 'STATUS_PROBE_TIMEOUT'}
    monkeypatch.setattr(controller, 'terminal_status_bounded', hang)
    try:
        began = time.monotonic()
        result = tools.turn(action='start', target='codex', text='inert', timeout=2, request_key='hang')
        elapsed = time.monotonic() - began
        assert result['error'] == 'STATUS_PROBE_TIMEOUT' and result['dispatched'] is False
        assert result['retryable'] is True and result['input_sent'] is False
        assert result['preflight']['attempts'] >= 2  # retried inside its own budget
        # Pre-send phase ends at timeout - reserve (2 - min(0.3, 1) = 1.7 s).
        assert elapsed < 2.0
        assert controller.send_calls == []
        # Every node-side read was told at most the per-probe budget, never 30 s.
        assert budgets and max(budgets) <= 0.3 + 1e-6
        saved = terminal.audit.get_idempotent_result(result['idempotency_key'])
        assert saved['result']['retryable'] is True  # durable, inspectable
    finally:
        release.set()


def test_retry_with_same_key_after_preflight_failure_starts_exactly_once(rig, monkeypatch):
    import time
    from terminal_mcp import compact_tools
    tools, _, controller = rig
    _real_clock(tools)
    monkeypatch.setattr(compact_tools, 'DIRECT_START_PREFLIGHT_SECONDS', 0.2, raising=False)
    healthy = [False]
    calls = []
    def flaky(session, timeout_seconds):
        calls.append(timeout_seconds)
        if not healthy[0]:
            time.sleep(timeout_seconds)
            return {'error': 'STATUS_PROBE_TIMEOUT'}
        return {'state': 'RUNNING' if controller.send_calls else 'IDLE', 'agent_type': 'codex', 'exists': True, 'node_id': 'macbook'}
    monkeypatch.setattr(controller, 'terminal_status_bounded', flaky)

    first = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='r1')
    assert first['error'] == 'STATUS_PROBE_TIMEOUT' and first['retryable'] is True
    assert controller.send_calls == []
    healthy[0] = True
    second = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='r1')
    assert second['status'] == 'TASK_STARTED', second
    third = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='r1')
    assert third['status'] == 'TASK_STARTED'  # replayed receipt, not a resend
    assert len(controller.send_calls) == 1


def test_inspect_idle_but_first_wait_expires_same_request_still_starts(rig, monkeypatch):
    """Live symptom: inspect showed IDLE, start returned STATUS_PROBE_TIMEOUT.
    The request's first wait expired while its own reader was still running;
    the old _bounded_read refused to wait on that reader again."""
    import time
    from terminal_mcp import compact_tools
    tools, _, controller = rig
    _real_clock(tools)
    monkeypatch.setattr(compact_tools, 'DIRECT_START_PREFLIGHT_SECONDS', 0.3, raising=False)
    reads = []
    def cold_then_warm(session, timeout_seconds):
        reads.append(timeout_seconds)
        if len(reads) == 1:
            time.sleep(0.7)  # cold bare-name resolution: longer than one wait slice
            return {'state': 'IDLE', 'agent_type': 'codex', 'exists': True, 'node_id': 'macbook'}
        return {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True, 'node_id': 'macbook'}
    monkeypatch.setattr(controller, 'terminal_status_bounded', cold_then_warm)
    assert tools.turn(action='inspect', target='codex').get('error') is None  # inspect path works
    reads.clear()

    result = tools.turn(action='start', target='codex', text='inert task', timeout=4, request_key='cold')
    assert result['status'] == 'TASK_STARTED', result
    assert result['preflight']['attempts'] >= 2
    assert len(reads) == 2  # waited on its own reader instead of starting a duplicate
    assert len(controller.send_calls) == 1


def test_preflight_record_is_durable_before_the_first_probe(rig, monkeypatch):
    tools, terminal, controller = rig
    seen = []
    import hashlib
    cache_key = 'codex-direct-start:' + hashlib.sha256(b'persist-first').hexdigest()
    real = controller.terminal_status_bounded
    def probe(session, timeout_seconds):
        seen.append(terminal.audit.get_idempotent_result(cache_key))
        return real(session, timeout_seconds)
    monkeypatch.setattr(controller, 'terminal_status_bounded', probe)
    result = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='persist-first')
    assert result['status'] == 'TASK_STARTED'
    assert seen[0]['result']['phase'] == 'PREFLIGHT' and seen[0]['result']['input_sent'] is False


def test_transient_node_unreachable_is_retried_inside_the_request(rig, monkeypatch):
    tools, _, controller = rig
    replies = iter([{'error': 'NODE_UNREACHABLE'},
                    {'state': 'IDLE', 'agent_type': 'codex', 'exists': True, 'node_id': 'macbook'},
                    {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True, 'node_id': 'macbook'}])
    monkeypatch.setattr(controller, 'terminal_status_bounded', lambda s, t: next(replies))
    result = tools.turn(action='start', target='codex', text='inert', timeout=4, request_key='blip')
    assert result['status'] == 'TASK_STARTED', result
    assert len(controller.send_calls) == 1


def test_definitive_error_is_not_retried(rig, monkeypatch):
    tools, _, controller = rig
    calls = []
    def gone(s, t):
        calls.append(t)
        return {'error': 'SESSION_NOT_FOUND'}
    monkeypatch.setattr(controller, 'terminal_status_bounded', gone)
    result = tools.turn(action='start', target='codex', text='inert', timeout=4, request_key='gone')
    assert result['error'] == 'SESSION_NOT_FOUND' and len(calls) == 1
    assert controller.send_calls == []


def test_concurrent_reclaim_of_a_retryable_receipt_has_one_winner(tmp_path):
    audit = AuditStore(tmp_path / 'audit.db')
    assert audit.claim_idempotency_key('k')
    saved = {'request_digest': 'd', 'result': {'retryable': True, 'input_sent': False}}
    audit.store_idempotent_result('k', saved)
    nxt = {'request_digest': 'd', 'result': {'phase': 'PREFLIGHT'}}
    assert audit.reclaim_idempotent_result('k', saved, nxt) is True
    assert audit.reclaim_idempotent_result('k', saved, nxt) is False


def test_fresh_preflight_is_in_progress_but_a_crashed_one_is_reclaimed(rig, monkeypatch):
    import hashlib, time as _time
    from terminal_mcp import compact_tools
    tools, terminal, controller = rig
    key = 'codex-direct-start:' + hashlib.sha256(b'crashed').hexdigest()
    import json
    digest = hashlib.sha256(json.dumps(['codex', 'inert'], ensure_ascii=False).encode()).hexdigest()
    assert terminal.audit.claim_idempotency_key(key)
    stuck = {'status': 'FAILED', 'error': 'DIRECT_DISPATCH_IN_PROGRESS', 'phase': 'PREFLIGHT',
             'input_sent': False, 'preflight_started_at': _time.time()}
    terminal.audit.store_idempotent_result(key, {'request_digest': digest, 'result': stuck})
    busy = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='crashed')
    assert busy['error'] == 'DIRECT_DISPATCH_IN_PROGRESS' and controller.send_calls == []
    stuck['preflight_started_at'] -= compact_tools.DIRECT_START_PREFLIGHT_STALE_SECONDS + 1
    terminal.audit.store_idempotent_result(key, {'request_digest': digest, 'result': stuck})
    resumed = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='crashed')
    assert resumed['status'] == 'TASK_STARTED', resumed
    assert len(controller.send_calls) == 1


def test_send_phase_receipt_is_never_reclaimed(rig, monkeypatch):
    import hashlib, json
    tools, terminal, controller = rig
    key = 'codex-direct-start:' + hashlib.sha256(b'sent').hexdigest()
    digest = hashlib.sha256(json.dumps(['codex', 'inert'], ensure_ascii=False).encode()).hexdigest()
    assert terminal.audit.claim_idempotency_key(key)
    terminal.audit.store_idempotent_result(key, {'request_digest': digest, 'result': {
        'status': 'FAILED', 'error': 'DIRECT_DISPATCH_IN_PROGRESS', 'phase': 'SEND',
        'preflight_started_at': 0}})
    out = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='sent')
    assert out['phase'] == 'SEND' and controller.send_calls == []


def test_non_codex_decision_is_recorded_and_replayed(rig, monkeypatch):
    tools, terminal, controller = rig
    monkeypatch.setattr(controller, 'terminal_status_bounded',
                        lambda s, t: {'state': 'IDLE', 'agent_type': 'claude', 'exists': True})
    assert tools._codex_direct_start('codex', 'inert', timeout=1, request_key='cl') is None
    assert tools._codex_direct_start('codex', 'inert', timeout=1, request_key='cl') is None
    assert controller.send_calls == []


def test_a_stalled_call_reclaimed_as_stale_never_also_sends(rig, monkeypatch):
    """Review nit: call A stalls in preflight past the stale threshold; call B
    reclaims the key. A's PREFLIGHT -> SEND step is a compare-and-swap from
    its own record, so only one of them reaches send_task."""
    import hashlib, json
    from terminal_mcp import compact_tools
    tools, terminal, controller = rig
    key = 'codex-direct-start:' + hashlib.sha256(b'stall').hexdigest()
    digest = hashlib.sha256(json.dumps(['codex', 'inert'], ensure_ascii=False).encode()).hexdigest()
    real = controller.terminal_status_bounded
    def first_probe_lets_b_reclaim(session, timeout_seconds):
        saved = terminal.audit.get_idempotent_result(key)
        if saved and saved['result'].get('phase') == 'PREFLIGHT' and not getattr(first_probe_lets_b_reclaim, 'done', False):
            first_probe_lets_b_reclaim.done = True
            # B arrives after the stale threshold and takes the key over.
            stolen = {'request_digest': digest, 'result': {**saved['result'], 'preflight_started_at': -1.0}}
            assert terminal.audit.reclaim_idempotent_result(key, saved, stolen)
        return real(session, timeout_seconds)
    monkeypatch.setattr(controller, 'terminal_status_bounded', first_probe_lets_b_reclaim)
    a = tools.turn(action='start', target='codex', text='inert', timeout=1, request_key='stall')
    assert a.get('status') != 'TASK_STARTED' and controller.send_calls == [], a


def test_keyless_non_codex_start_leaves_no_idempotency_rows(rig, monkeypatch, tmp_path):
    tools, terminal, controller = rig
    monkeypatch.setattr(controller, 'terminal_status_bounded',
                        lambda s, t: {'state': 'IDLE', 'agent_type': 'claude', 'exists': True})
    assert tools._codex_direct_start('codex', 'inert', timeout=1, request_key=None) is None
    import sqlite3
    rows = sqlite3.connect(tmp_path / 'audit.db').execute(
        "SELECT COUNT(*) FROM idempotent_sends WHERE idempotency_key LIKE 'codex-direct-start:%'").fetchone()[0]
    assert rows == 0


# ---------------------------------------------------------------------------
# Rescoped from #139 (owner-hint routing + ambiguous receipt truth).
# Everything else in #139 already landed via #158/#164/#176.
# ---------------------------------------------------------------------------

def test_direct_start_uses_durable_active_owner_hint_and_live_guard(rig):
    """A unique ACTIVE record routes bare Codex starts to its owner, then verifies live status."""
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [owner_row()])
    controller.statuses.pop("codex")
    hinted_statuses(controller)

    result = start(tools)

    assert result["status"] == "TASK_STARTED"
    assert controller.send_calls[0][0] == "hp-linux/codex"
    assert controller.status_calls == 2


def test_direct_start_does_not_guess_with_ambiguous_owners(rig):
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [
        owner_row("hp-linux"), owner_row("dell-linux"),
    ])
    controller.statuses["codex"] = {"error": "AMBIGUOUS_SESSION"}

    result = start(tools)

    assert result["error"] == "AMBIGUOUS_SESSION"
    assert controller.send_calls == []


def test_direct_start_rejects_stale_positive_owner_without_sending(rig):
    """Hinted probe fails -> bare resolution decides (here: ambiguous)."""
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [owner_row()])
    controller.statuses["hp-linux/codex"] = {"error": "SESSION_NOT_FOUND"}
    controller.statuses["codex"] = {"error": "AMBIGUOUS_SESSION"}

    result = start(tools)

    assert result["error"] == "AMBIGUOUS_SESSION"
    assert controller.send_calls == []


def test_direct_start_preserves_explicit_qualified_target(rig):
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [
        owner_row("dell-linux")])
    controller.statuses["hp-linux/codex"] = [
        {"state": "IDLE", "agent_type": "codex", "exists": True, "node_id": "hp-linux"},
        {"state": "RUNNING", "agent_type": "codex", "exists": True, "node_id": "hp-linux"},
    ]

    result = tools.turn(action="start", target="hp-linux/codex", text="inert task",
                        request_key="explicit-qualified", timeout=1)

    assert result["status"] == "TASK_STARTED"
    assert controller.send_calls[0][0] == "hp-linux/codex"


def test_direct_start_owner_lookup_failure_falls_back_to_safe_resolution(rig):
    from types import SimpleNamespace

    tools, _, controller = rig
    def fail_lookup(_session):
        raise RuntimeError("ownership unavailable")
    controller.ownership = SimpleNamespace(owners=fail_lookup)

    result = start(tools)

    assert result["status"] == "TASK_STARTED"
    assert controller.send_calls[0][0] == "codex"


def test_real_active_owner_avoids_slow_bare_fleet_resolution(tmp_path, rig):
    import time
    from terminal_mcp.session_ownership import SessionOwnershipStore

    tools, _, controller = rig
    ownership = SessionOwnershipStore(tmp_path / "ownership.db")
    ownership.record_created("codex", "hp-linux", instance_id="$3@1700000000",
                             created_epoch=1700000000)
    controller.ownership = ownership
    controller.statuses.pop("codex")
    hinted_statuses(controller)
    original = controller.terminal_status_bounded
    def slow_bare_resolution(session, timeout_seconds):
        if session == "codex":
            time.sleep(2.1)
            return {"error": "STATUS_PROBE_TIMEOUT"}
        return original(session, timeout_seconds)
    controller.terminal_status_bounded = slow_bare_resolution

    started = time.monotonic()
    result = start(tools)

    assert result["status"] == "TASK_STARTED"
    assert time.monotonic() - started < 1
    assert controller.send_calls[0][0] == "hp-linux/codex"


def test_slow_send_exhausts_overall_deadline_as_ambiguous_without_replay(rig, monkeypatch):
    import threading

    tools, _, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex', 'exists': True}
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    sends = []

    def slow_send(_target, _text, *, timeout, idempotency_key, require_idle):
        sends.append((timeout, idempotency_key, require_idle))
        entered.set()
        assert release.wait(2)
        try:
            return {'status': 'SUBMIT_CONFIRMED', 'submission_id': 'sub-late',
                    'evidence': {'delivery_state': 'SUBMIT_CONFIRMED'}}
        finally:
            finished.set()

    monkeypatch.setattr(tools, 'send_task', slow_send)
    first = tools.turn(action='start', target='codex', text='inert task', timeout=.05,
                       request_key='slow-send')
    assert entered.is_set()
    assert first['status'] == 'TASK_SUBMIT_UNCERTAIN'
    assert first['dispatch_state'] == 'AMBIGUOUS'
    assert first['dispatched'] is None
    release.set()
    assert finished.wait(1)
    # P1: the late confirmed dispatch truthfully updates the stored
    # receipt (TASK_SUBMIT_UNCERTAIN -> TASK_DISPATCHED/START_UNVERIFIED);
    # a same-key replay returns that receipt and never retypes.
    import time
    replay = None
    for _ in range(200):
        replay = tools.turn(action='start', target='codex', text='inert task', timeout=.05,
                            request_key='slow-send')
        if replay['status'] == 'TASK_DISPATCHED':
            break
        time.sleep(.01)
    assert replay['status'] == 'TASK_DISPATCHED', replay
    assert replay['dispatched'] is True
    assert replay['task_state'] == 'START_UNVERIFIED'
    assert replay['submission_id'] == 'sub-late'
    assert len(sends) == 1


def test_confirmed_send_timeout_is_truthfully_dispatched_and_same_key_is_not_replayed(rig, monkeypatch):
    tools, terminal, controller = rig
    clock = [0.0]
    tools.monotonic = lambda: clock[0]
    tools.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex', 'exists': True}
    sends = []
    probes = []

    def bounded_read(_key, read, seconds, **_kwargs):
        probes.append(seconds)
        if len(probes) == 1:
            clock[0] += 0.1
            return read()
        clock[0] = 2.0
        return {'error': 'STATUS_PROBE_TIMEOUT'}

    monkeypatch.setattr(tools, '_bounded_read', bounded_read)

    def confirmed_send(_target, _text, *, timeout, idempotency_key, require_idle):
        sends.append((timeout, idempotency_key, require_idle))
        clock[0] += 0.1
        return {'status': 'SUBMIT_CONFIRMED', 'submission_id': 'sub-confirmed',
                'evidence': {'delivery_state': 'SUBMIT_CONFIRMED'}}

    monkeypatch.setattr(tools, 'send_task', confirmed_send)
    first = tools.turn(action='start', target='codex', text='inert task', timeout=2,
                       request_key='post-send-timeout')
    assert first['status'] == 'TASK_DISPATCHED'
    assert first['error'] == 'EXECUTION_UNVERIFIED'
    assert first['dispatched'] is True
    assert first['task_state'] == 'START_UNVERIFIED'
    assert first['delivery_state'] == 'SUBMIT_CONFIRMED'
    assert first['submission_id'] == 'sub-confirmed'

    replay = tools.turn(action='start', target='codex', text='inert task', timeout=2,
                        request_key='post-send-timeout')
    assert replay == first
    assert len(sends) == 1
    assert len(probes) == 2


def test_post_submit_verification_exception_keeps_confirmed_start_unverified(rig, monkeypatch):
    tools, _, controller = rig
    calls = []

    def read(_key, operation, _seconds, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            return operation()
        raise RuntimeError("verification transport failed after confirmed send")

    monkeypatch.setattr(tools, "_bounded_read", read)
    result = start(tools)

    assert result["status"] == "TASK_DISPATCHED"
    assert result["dispatched"] is True
    assert result["delivery_state"] == "SUBMIT_CONFIRMED"
    assert result["task_state"] == "START_UNVERIFIED"
    assert result["execution_state"] == "UNVERIFIED"
    assert result["error"] == "EXECUTION_UNVERIFIED"
    assert len(controller.send_calls) == 1


def test_direct_start_owner_hint_never_bypasses_implicit_binding(rig):
    """Review P1: a bare name matching a binding is pinned to that binding
    instance (_resolve). The owner hint must not rewrite it to node/target,
    even when a unique ACTIVE owner exists on another node."""
    from types import SimpleNamespace

    tools, terminal, controller = rig
    terminal.bindings["codex"] = "pinned-codex"
    terminal.send_result = {"delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                            "agent_type": "codex", "enter_count": 1,
                            "submission_id": "sub-bound"}
    controller.statuses["pinned-codex"] = [
        {"state": "IDLE", "agent_type": "codex", "exists": True},
        {"state": "RUNNING", "agent_type": "codex", "exists": True},
    ]
    # Trap: the hinted node would also accept the start if the pin were bypassed.
    controller.statuses["hp-linux/codex"] = [
        {"state": "IDLE", "agent_type": "codex", "exists": True},
        {"state": "RUNNING", "agent_type": "codex", "exists": True},
    ]
    controller.ownership = SimpleNamespace(owners=lambda _session: [owner_row()])

    result = start(tools)

    assert result["status"] == "TASK_STARTED"
    assert result["submission_id"] == "sub-bound"
    assert len(terminal.send_calls) == 1
    assert terminal.send_calls[0][0] == "codex"  # binding name, pinned instance
    assert controller.send_calls == []  # never sent to hp-linux/codex


def test_deadline_not_started_receipt_retries_same_key_exactly_once(rig, monkeypatch):
    """Review P1: DIRECT_START_DEADLINE_EXCEEDED says retry with the same
    key, so the receipt must be reclaimable (PREFLIGHT/retryable), and the
    retry must dispatch exactly once."""
    tools, _, controller = rig
    clock = [0.0]
    tools.monotonic = lambda: clock[0]
    tools.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    original_read = tools._bounded_read
    probes = []

    def probe_past_deadline(_key, read, _seconds, **_kwargs):
        probes.append(1)
        if len(probes) == 1:
            result = read()  # IDLE codex
            clock[0] = 2.0  # deadline (timeout=1) already exceeded
            return result
        return original_read(_key, read, _seconds, **_kwargs)

    monkeypatch.setattr(tools, "_bounded_read", probe_past_deadline)
    first = start(tools)
    assert first["error"] == "DIRECT_START_DEADLINE_EXCEEDED"
    assert first["dispatch_state"] == "NOT_STARTED"
    assert first["retryable"] is True and first["phase"] == "PREFLIGHT"
    assert first["input_sent"] is False and first["dispatched"] is False
    assert controller.send_calls == []

    # Nothing was sent, so the target is still IDLE for the retry.
    controller.statuses["codex"] = [
        {"state": "IDLE", "agent_type": "codex", "exists": True},
        {"state": "RUNNING", "agent_type": "codex", "exists": True},
    ]
    retry = start(tools)
    assert retry["status"] == "TASK_STARTED", retry
    assert len(controller.send_calls) == 1
    replay = start(tools)
    assert replay == retry
    assert len(controller.send_calls) == 1


def test_capacity_not_started_receipt_retries_same_key_exactly_once(rig):
    """Review P1: DIRECT_SUBMIT_CAPACITY is NOT_STARTED (nothing attempted),
    so its receipt must likewise be reclaimable by a same-key retry."""
    from concurrent.futures import Future

    tools, _, controller = rig
    tools._dispatches = {f"busy-{i}": Future() for i in range(32)}
    first = start(tools)
    assert first["error"] == "DIRECT_SUBMIT_CAPACITY"
    assert first["dispatch_state"] == "NOT_STARTED"
    assert first["retryable"] is True and first["phase"] == "PREFLIGHT"
    assert first["input_sent"] is False and first["dispatched"] is False
    assert controller.send_calls == []

    tools._dispatches.clear()
    controller.statuses["codex"] = [
        {"state": "IDLE", "agent_type": "codex", "exists": True},
        {"state": "RUNNING", "agent_type": "codex", "exists": True},
    ]
    retry = start(tools)
    assert retry["status"] == "TASK_STARTED", retry
    assert len(controller.send_calls) == 1
    replay = start(tools)
    assert replay == retry
    assert len(controller.send_calls) == 1


# ---------------------------------------------------------------------------
# P1 #3: owner hint must not override ambiguity on stale/unverified rows.
# P1 #4: bounded dispatch fences per target, gates on deadline, and
# truthfully updates the receipt when a late dispatch lands.
# ---------------------------------------------------------------------------

def test_stale_active_owner_never_hints_past_ambiguity(rig):
    """ACTIVE never expires in the store; an old confirmation is not a hint."""
    from types import SimpleNamespace
    from terminal_mcp.compact_tools import OWNER_HINT_FRESH_SECONDS

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [
        owner_row(age=OWNER_HINT_FRESH_SECONDS + 3600)])
    hinted_statuses(controller)  # trap: hinted node would accept
    controller.statuses["codex"] = {"error": "AMBIGUOUS_SESSION"}

    result = start(tools)

    assert result["error"] == "AMBIGUOUS_SESSION"
    assert controller.send_calls == []


def test_owner_without_instance_identity_never_hints(rig):
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [
        owner_row(instance_id=None, created_epoch=None)])
    hinted_statuses(controller)
    controller.statuses["codex"] = {"error": "AMBIGUOUS_SESSION"}

    result = start(tools)

    assert result["error"] == "AMBIGUOUS_SESSION"
    assert controller.send_calls == []


def test_hinted_instance_mismatch_falls_back_to_ambiguity(rig):
    """Same name, recreated instance on the hinted node: not the recorded
    session, so the hint must not send there."""
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [owner_row()])
    hinted_statuses(controller, created_epoch=1700009999)  # different instance
    controller.statuses["codex"] = {"error": "AMBIGUOUS_SESSION"}

    result = start(tools)

    assert result["error"] == "AMBIGUOUS_SESSION"
    assert controller.send_calls == []


def test_hinted_status_without_identity_falls_back_to_ambiguity(rig):
    """Unverifiable live identity (old node build) fails closed."""
    from types import SimpleNamespace

    tools, _, controller = rig
    controller.ownership = SimpleNamespace(owners=lambda _session: [owner_row()])
    controller.statuses["hp-linux/codex"] = [
        {"state": "IDLE", "agent_type": "codex", "exists": True},
        {"state": "RUNNING", "agent_type": "codex", "exists": True},
    ]
    controller.statuses["codex"] = {"error": "AMBIGUOUS_SESSION"}

    result = start(tools)

    assert result["error"] == "AMBIGUOUS_SESSION"
    assert controller.send_calls == []


def test_owner_hint_change_before_send_fails_closed(rig):
    """Ownership flips to a second ACTIVE owner between probe and typing."""
    from types import SimpleNamespace

    tools, _, controller = rig
    calls = {"n": 0}
    def owners(_session):
        calls["n"] += 1
        if calls["n"] == 1:
            return [owner_row()]
        return [owner_row(), owner_row("dell-linux")]
    controller.ownership = SimpleNamespace(owners=owners)
    controller.statuses.pop("codex")
    hinted_statuses(controller)

    result = start(tools)

    assert result["error"] == "OWNER_HINT_STALE"
    assert result["dispatched"] is False and result["input_sent"] is False
    assert controller.send_calls == []


def test_dispatch_deadline_gate_never_types_after_deadline(rig):
    tools, _, _ = rig
    tools.monotonic = lambda: 100.0
    typed = []
    result = tools._bounded_dispatch(
        "gate-key", lambda: typed.append(1) or {"status": "SUBMIT_CONFIRMED"},
        1.0, target="codex", deadline=99.0)
    assert result["_dispatch_state"] == "NOT_STARTED"
    assert typed == []


def test_per_target_fence_blocks_second_key_until_late_dispatch_lands(rig, monkeypatch):
    """A dispatch still in flight past its deadline fences the TARGET:
    a different idempotency key must not type concurrently/after it, gets
    a truthful retryable nothing-sent receipt, and its same-key retry
    dispatches exactly once after the fence clears."""
    import threading
    import time

    tools, _, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex', 'exists': True}
    entered = threading.Event()
    release = threading.Event()
    sends = []

    def slow_then_fast(_target, _text, *, timeout, idempotency_key, require_idle):
        sends.append(idempotency_key)
        if len(sends) == 1:
            entered.set()
            assert release.wait(5)
            return {'status': 'SUBMIT_CONFIRMED', 'submission_id': 'sub-late'}
        return {'status': 'SUBMIT_CONFIRMED', 'submission_id': 'sub-second'}

    monkeypatch.setattr(tools, 'send_task', slow_then_fast)
    first = tools.turn(action='start', target='codex', text='first', timeout=.05,
                       request_key='fence-first')
    assert entered.is_set()
    assert first['status'] == 'TASK_SUBMIT_UNCERTAIN'
    assert first['dispatched'] is None

    controller.statuses['codex'] = [
        {'state': 'IDLE', 'agent_type': 'codex', 'exists': True},
        {'state': 'IDLE', 'agent_type': 'codex', 'exists': True},
        {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True},
    ]
    second = tools.turn(action='start', target='codex', text='second', timeout=1,
                        request_key='fence-second')
    assert second['status'] == 'FAILED'
    assert second['error'] == 'DIRECT_TARGET_DISPATCH_IN_PROGRESS'
    assert second['dispatched'] is False and second['input_sent'] is False
    assert second['retryable'] is True
    assert len(sends) == 1  # second key typed nothing

    release.set()
    replay_first = None
    for _ in range(200):
        replay_first = tools.turn(action='start', target='codex', text='first',
                                  timeout=.05, request_key='fence-first')
        if replay_first['status'] == 'TASK_DISPATCHED':
            break
        time.sleep(.01)
    assert replay_first['status'] == 'TASK_DISPATCHED', replay_first
    assert replay_first['submission_id'] == 'sub-late'

    retry_second = tools.turn(action='start', target='codex', text='second', timeout=1,
                              request_key='fence-second')
    assert retry_second['status'] == 'TASK_STARTED', retry_second
    assert retry_second['submission_id'] == 'sub-second'
    assert len(sends) == 2


def test_fence_key_canonicalizes_target_spellings(rig):
    """binding:/session:/bare/whitespace/node-qualified spellings of the
    same pane share one fence key; a binding alias resolves to its
    session, so it cannot bypass the fence under a different name."""
    tools, terminal, _ = rig
    terminal.bindings['alias'] = 'codex'
    for spelling in ('codex', ' codex ', 'node/codex', 'session:codex',
                     ' session: codex ', 'binding:alias', ' binding: alias ',
                     'alias'):
        assert tools._fence_key(spelling) == 'codex', spelling


def test_fence_blocks_alias_spellings_concurrently(rig):
    """While one dispatch is in flight, every alias spelling of the same
    pane is TARGET_FENCED and types nothing."""
    import threading

    tools, terminal, _ = rig
    terminal.bindings['alias'] = 'codex'
    entered = threading.Event()
    release = threading.Event()
    typed = []

    def slow():
        entered.set()
        assert release.wait(5)
        return {'status': 'SUBMIT_CONFIRMED'}

    first = tools._bounded_dispatch('alias-first', slow, 0.05,
                                    target='binding:alias')
    assert entered.is_set()
    assert first['_dispatch_state'] == 'AMBIGUOUS'
    for spelling in ('codex', ' session:codex ', 'node/codex', 'alias'):
        blocked = tools._bounded_dispatch(
            f'alias-{spelling}', lambda: typed.append(spelling) or {}, 0.05,
            target=spelling)
        assert blocked['_dispatch_state'] == 'TARGET_FENCED', spelling
    assert typed == []
    release.set()


def test_late_receipt_cas_retries_when_uncertain_write_wins_race(rig, monkeypatch):
    """Interleaving: late updater reads SEND-pending, caller's UNCERTAIN
    write lands first, one-shot CAS fails. Bounded re-read+CAS must
    still land the proven outcome instead of sticking UNCERTAIN."""
    import threading
    import time

    tools, terminal, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex',
                                    'exists': True}
    entered = threading.Event()
    release = threading.Event()

    def slow_send(_target, _text, *, timeout, idempotency_key, require_idle):
        entered.set()
        assert release.wait(5)
        return {'status': 'SUBMIT_CONFIRMED', 'submission_id': 'sub-race'}

    monkeypatch.setattr(tools, 'send_task', slow_send)
    audit = terminal.audit
    original_reclaim = audit.reclaim_idempotent_result
    raced = {'done': False}

    def racing_reclaim(key, expected, replacement):
        result = replacement.get('result') or {}
        if result.get('late_dispatch_confirmed') and not raced['done']:
            raced['done'] = True
            # Caller wins the race: UNCERTAIN lands between the late
            # updater's read and its CAS, so this swap must fail.
            uncertain = {'request_digest': replacement['request_digest'],
                         'result': {**result, 'status': 'TASK_SUBMIT_UNCERTAIN',
                                    'dispatched': None, 'input_sent': None}}
            audit.store_idempotent_result(key, uncertain)
            return False
        return original_reclaim(key, expected, replacement)

    monkeypatch.setattr(audit, 'reclaim_idempotent_result', racing_reclaim)
    first = tools.turn(action='start', target='codex', text='race',
                       timeout=.05, request_key='race-key')
    assert entered.is_set()
    assert first['status'] == 'TASK_SUBMIT_UNCERTAIN'
    release.set()
    replay = None
    for _ in range(200):
        replay = tools.turn(action='start', target='codex', text='race',
                            timeout=.05, request_key='race-key')
        if replay['status'] == 'TASK_DISPATCHED':
            break
        time.sleep(.01)
    assert raced['done']
    assert replay['status'] == 'TASK_DISPATCHED', replay
    assert replay['submission_id'] == 'sub-race'


def test_keyless_finish_cas_never_clobbers_late_truthful_receipt(rig, monkeypatch):
    """Keyless interleaving: the late updater's truthful receipt lands
    just before the caller's UNCERTAIN write. CAS (not unconditional
    store) must lose, return the truthful prior, and leave it stored."""
    import threading

    tools, terminal, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex',
                                    'exists': True}
    entered = threading.Event()
    release = threading.Event()

    def slow_send(_target, _text, *, timeout, idempotency_key, require_idle):
        entered.set()
        assert release.wait(5)
        return {'status': 'SUBMIT_CONFIRMED', 'submission_id': 'sub-keyless'}

    monkeypatch.setattr(tools, 'send_task', slow_send)
    audit = terminal.audit
    original_reclaim = audit.reclaim_idempotent_result
    raced = {'done': False, 'key': None}

    def racing_reclaim(key, expected, replacement):
        result = replacement.get('result') or {}
        if result.get('status') == 'TASK_SUBMIT_UNCERTAIN' and not raced['done']:
            raced['done'] = True
            raced['key'] = key
            truthful = {'request_digest': replacement['request_digest'],
                        'result': {**result, 'status': 'TASK_DISPATCHED',
                                   'dispatched': True, 'input_sent': True,
                                   'submission_id': 'sub-keyless',
                                   'late_dispatch_confirmed': True}}
            audit.store_idempotent_result(key, truthful)
            return False
        return original_reclaim(key, expected, replacement)

    monkeypatch.setattr(audit, 'reclaim_idempotent_result', racing_reclaim)
    result = tools.turn(action='start', target='codex', text='keyless race',
                        timeout=.05)
    assert entered.is_set()
    assert raced['done']
    assert result['status'] == 'TASK_DISPATCHED', result
    assert result['submission_id'] == 'sub-keyless'
    stored = audit.get_idempotent_result(raced['key'])
    assert stored['result']['status'] == 'TASK_DISPATCHED'
    release.set()


@pytest.mark.parametrize("used,available", [
    (225617035264, 11411779584),  # HP, df at #137 time
    (99353378816, 18583187456),   # M910 root, after migration
    (44770668544, 13670539264),   # NEC
    (None, None),
])
def test_direct_start_blocks_insufficient_or_unknown_capacity(rig, used, available):
    tools, _, controller = rig
    controller.registry = SimpleNamespace(get=lambda _: SimpleNamespace(
        status='online', disk_used_bytes=used, disk_free_bytes=available))
    result = start(tools)
    assert result['error'] == 'DISK_CAPACITY_BLOCKED'
    assert result['dispatched'] is False
    assert result['input_sent'] is False
    assert controller.send_calls == []
    # Nothing was sent, so the receipt is reclaimable: retrying while still
    # blocked sends nothing, and the same key succeeds once capacity is back.
    controller.statuses['codex'] = [
        {'state': 'IDLE', 'agent_type': 'codex', 'exists': True},
        {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True},
    ]
    assert start(tools)['error'] == 'DISK_CAPACITY_BLOCKED'
    assert controller.send_calls == []
    controller.registry = SimpleNamespace(get=lambda _: SimpleNamespace(
        status='online', disk_used_bytes=82_662_125_568,
        disk_free_bytes=382_528_630_784))
    controller.statuses['codex'] = [
        {'state': 'IDLE', 'agent_type': 'codex', 'exists': True},
        {'state': 'RUNNING', 'agent_type': 'codex', 'exists': True},
    ]
    assert start(tools)['status'] == 'TASK_STARTED'
    assert len(controller.send_calls) == 1


def test_direct_start_blocks_missing_target_identity(rig):
    tools, _, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex', 'node_id': None}
    assert start(tools)['error'] == 'DISK_CAPACITY_BLOCKED'
    assert controller.send_calls == []
