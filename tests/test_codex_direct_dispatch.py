"""Idle Codex starts directly even when legacy queue submission is enabled."""

import pytest

from terminal_mcp.audit import AuditStore
from tests.test_compact_tools import service


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_MCP_ENABLE_QUEUE", "1")
    tools, terminal, controller = service(tmp_path / 'journal.db')
    terminal.audit = AuditStore(tmp_path / 'audit.db')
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


def test_idle_codex_starts_without_queue_and_observes_running(rig):
    tools, _, controller = rig
    result = start(tools)
    assert result['status'] == 'TASK_STARTED'
    assert result['mode'] == 'direct'
    assert result['task_state'] == 'RUNNING'
    assert result['submission_id'] == 'sub-1'
    assert len(controller.send_calls) == 1


def test_direct_codex_does_not_require_enabling_legacy_queue(rig, monkeypatch):
    monkeypatch.delenv('TERMINAL_MCP_ENABLE_QUEUE')
    assert start(rig[0])['status'] == 'TASK_STARTED'


@pytest.mark.parametrize('state', ['RUNNING', 'WAITING_INPUT', 'UNKNOWN'])
def test_nonidle_codex_fails_without_input_or_queue(rig, state):
    tools, _, controller = rig
    controller.statuses['codex'] = {'state': state, 'agent_type': 'codex'}
    result = start(tools)
    assert result['status'] == 'FAILED'
    assert result['error'] == 'DIRECT_TARGET_NOT_IDLE'
    assert controller.send_calls == []


def test_acceptance_without_running_fails_bounded_without_resending(rig):
    tools, _, controller = rig
    controller.statuses['codex'] = {'state': 'IDLE', 'agent_type': 'codex'}
    result = start(tools)
    assert result['status'] == 'FAILED'
    assert result['error'] == 'DIRECT_START_NOT_RUNNING'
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


def test_real_disposable_tmux_direct_start_and_replay(tmp_path, tmux_session_factory):
    import hashlib
    import shlex
    import time
    from pathlib import Path

    from terminal_mcp.compact_tools import CompactTerminalTools
    from terminal_mcp.tmux import TmuxClient
    from tests.test_codex_paste_settle import PROMPT, submit_service

    fixture = Path(__file__).parent / 'fixtures' / 'codex_bracketed_paste.py'
    command = f'exec -a codex python3 -u {shlex.quote(str(fixture))}'
    session = tmux_session_factory('test-direct-start', f'bash -c {shlex.quote(command)}')
    terminal = submit_service(tmp_path, TmuxClient())
    limit = time.monotonic() + 3
    while 'codex fixture' not in '\n'.join(terminal.tmux.capture_lines(session, 30)):
        assert time.monotonic() < limit
        time.sleep(.02)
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
    replies = iter([{'state': 'IDLE', 'agent_type': 'codex', 'exists': True}])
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


def test_preflight_reader_budget_equals_the_wait_so_no_reader_outlives_it(rig, monkeypatch):
    import threading, time
    from terminal_mcp import compact_tools
    tools, _, controller = rig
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
        result = tools.turn(action='start', target='codex', text='inert', timeout=10, request_key='hang')
        assert result['error'] == 'STATUS_PROBE_TIMEOUT' and result['dispatched'] is False
        assert time.monotonic() - began < 1.0
        assert controller.send_calls == []
        # The node-side read was told the same budget the caller waits for, not 30 s.
        assert budgets and budgets[0] <= 0.3 + 1e-6
    finally:
        release.set()


def test_immediate_retry_after_preflight_timeout_is_not_blocked_by_an_orphan_reader(rig, monkeypatch):
    import time
    from terminal_mcp import compact_tools
    tools, _, controller = rig
    _real_clock(tools)
    monkeypatch.setattr(compact_tools, 'DIRECT_START_PREFLIGHT_SECONDS', 0.3, raising=False)
    calls = []
    def first_slow(session, timeout_seconds):
        calls.append(timeout_seconds)
        if len(calls) == 1:
            time.sleep(timeout_seconds)  # honours its budget, as terminal_status_bounded does
            return {'error': 'STATUS_PROBE_TIMEOUT'}
        return {'state': 'IDLE' if len(calls) == 2 else 'RUNNING', 'agent_type': 'codex', 'exists': True}
    monkeypatch.setattr(controller, 'terminal_status_bounded', first_slow)

    first = tools.turn(action='start', target='codex', text='inert', timeout=10, request_key='r1')
    assert first['error'] == 'STATUS_PROBE_TIMEOUT' and controller.send_calls == []
    time.sleep(0.05)
    second = tools.turn(action='start', target='codex', text='inert', timeout=10, request_key='r1')
    assert second['status'] == 'TASK_STARTED', second
    assert len(controller.send_calls) == 1
