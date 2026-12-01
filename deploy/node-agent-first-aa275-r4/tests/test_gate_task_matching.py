"""Gate task-to-node matching (kit r4). Offline: drives hp_side.gate() with a fake
controller tool layer and a throwaway direct_tasks.db. KIT_DIR may point at another
kit revision to reproduce the r3 defect (RED) against its exact source."""
import asyncio, json, os, sqlite3, sys, time
from datetime import datetime, timezone
from pathlib import Path
import pytest

KIT = Path(os.environ.get('KIT_DIR') or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(KIT))
import hp_side as hs  # noqa: E402

COLS = ('task_id', 'target', 'state', 'pending_advance', 'input_sent_at', 'submit_confirmed_at',
        'last_dispatch_at', 'observe_failures')
SESSIONS = {'macbook': ['pf-b19', 'shared-name'], 'nec1': ['pf97-b21', 'shared-name'], 'dell-linux': ['arch-91']}


def task(tid, target, state='RUNNING', dispatched_ago=None, pending=0, sent=None, confirmed=None):
    t = time.time()
    return (tid, target, state, pending, sent, confirmed, None if dispatched_ago is None else t - dispatched_ago, 0)


def run_gate(monkeypatch, tmp_path, node, tasks, sessions=SESSIONS, unreachable=()):
    db = tmp_path / 'direct_tasks.db'
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE direct_tasks (%s)' % ','.join(COLS))
        c.executemany('INSERT INTO direct_tasks VALUES (%s)' % ','.join('?' * len(COLS)), tasks)
    monkeypatch.setattr(hs, 'STATE', tmp_path)
    monkeypatch.setattr(hs, 'node_row', lambda n: {'last_heartbeat_at': datetime.now(timezone.utc).isoformat(),
                                                    'agent_version': '0.14.0'})

    async def tool(name, args, timeout=40):
        if name == 'terminal_resource_locks':
            return {'locks': []}
        assert name == 'terminal_list_sessions'
        return {'sessions': [{'name': s, 'node_id': n} for n, ss in sessions.items() for s in ss],
                'unreachable_nodes': list(unreachable)}
    monkeypatch.setattr(hs, 'tool', tool)
    return asyncio.run(hs.gate(node))


def refused(monkeypatch, tmp_path, node, tasks, code, **kw):
    with pytest.raises(SystemExit) as e:
        run_gate(monkeypatch, tmp_path, node, tasks, **kw)
    v = json.loads(str(e.value))
    assert v['verdict'] == 'REFUSE' and v['reason'].startswith(code), v


def passed(monkeypatch, tmp_path, node, tasks, capsys, **kw):
    run_gate(monkeypatch, tmp_path, node, tasks, **kw)
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out['verdict'] == 'PASS'
    return out


# --- the r3 defect: a qualified target on this node must be seen -------------------------
def test_qualified_recent_dispatch_on_node_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'macbook', [task('dt_q', 'macbook/pf-b19', dispatched_ago=39)],
            'TASK_DISPATCHED_UNDER_60S:dt_q')


def test_qualified_pending_advance_on_node_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'nec1', [task('dt_p', 'nec1/pf97-b21', pending=1)], 'TASK_PENDING_ADVANCE:dt_p')


def test_qualified_submit_in_flight_on_node_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'nec1', [task('dt_s', 'nec1/pf97-b21', sent=time.time() - 5)], 'TASK_SUBMIT_IN_FLIGHT:dt_s')


def test_qualified_task_reported_as_active_on_node(monkeypatch, tmp_path, capsys):
    out = passed(monkeypatch, tmp_path, 'macbook', [task('dt_q', 'macbook/pf-b19', dispatched_ago=600)], capsys)
    assert [t['task_id'] for t in out['active_tasks_on_node']] == ['dt_q']


def test_qualified_target_whose_session_is_gone_still_counts(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'macbook', [task('dt_g', 'macbook/no-longer-listed', dispatched_ago=1)],
            'TASK_DISPATCHED_UNDER_60S:dt_g')


# --- cross-node: the other node's work must not block this node ----------------------------
def test_qualified_task_on_other_node_ignored(monkeypatch, tmp_path, capsys):
    out = passed(monkeypatch, tmp_path, 'nec1', [task('dt_m', 'macbook/pf-b19', dispatched_ago=1)], capsys)
    assert out['active_tasks_on_node'] == []


def test_bare_task_on_other_node_ignored(monkeypatch, tmp_path, capsys):
    out = passed(monkeypatch, tmp_path, 'nec1', [task('dt_b', 'pf-b19', dispatched_ago=1)], capsys)
    assert out['active_tasks_on_node'] == []


def test_terminal_states_ignored(monkeypatch, tmp_path, capsys):
    rows = [task('dt_%d' % i, 'macbook/pf-b19', state=s, dispatched_ago=1) for i, s in
            enumerate(('DONE', 'FAILED', 'CANCELLED', 'BLOCKED'))]
    assert passed(monkeypatch, tmp_path, 'macbook', rows, capsys)['active_tasks_on_node'] == []


# --- bare names (unchanged behaviour) ----------------------------------------------------
def test_bare_recent_dispatch_on_node_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'nec1', [task('dt_b', 'pf97-b21', dispatched_ago=10)], 'TASK_DISPATCHED_UNDER_60S:dt_b')


def test_bare_settled_task_on_node_passes(monkeypatch, tmp_path, capsys):
    out = passed(monkeypatch, tmp_path, 'nec1', [task('dt_b', 'pf97-b21', dispatched_ago=600)], capsys)
    assert [t['task_id'] for t in out['active_tasks_on_node']] == ['dt_b']


# --- fail closed: malformed, unknown, ambiguous ------------------------------------------
@pytest.mark.parametrize('target', ['', '/pf-b19', 'macbook/', 'macbook/a/b', ' macbook/pf-b19', None])
def test_malformed_active_target_refused(monkeypatch, tmp_path, target):
    refused(monkeypatch, tmp_path, 'macbook', [task('dt_x', target, dispatched_ago=600)], 'TASK_TARGET_MALFORMED:dt_x')


def test_bare_unknown_active_target_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'macbook', [task('dt_u', 'nowhere-session', dispatched_ago=600)],
            'TASK_TARGET_UNRESOLVED:dt_u')


def test_bare_target_on_unreachable_other_node_cannot_be_excluded(monkeypatch, tmp_path):
    # pf-b19 is not listed anywhere because macbook (its node) is unreachable: unknown -> refuse
    sess = {'nec1': ['pf97-b21'], 'macbook': []}
    refused(monkeypatch, tmp_path, 'nec1', [task('dt_u', 'pf-b19', dispatched_ago=600)], 'TASK_TARGET_UNRESOLVED:dt_u',
            sessions=sess, unreachable=['macbook'])


def test_bare_ambiguous_active_target_including_this_node_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'nec1', [task('dt_a', 'shared-name', dispatched_ago=600)], 'TASK_TARGET_AMBIGUOUS:dt_a')


def test_unknown_node_qualified_target_is_not_this_node(monkeypatch, tmp_path, capsys):
    out = passed(monkeypatch, tmp_path, 'nec1', [task('dt_z', 'ghost-node/x', dispatched_ago=1)], capsys)
    assert out['active_tasks_on_node'] == []


def test_this_node_unreachable_still_refused(monkeypatch, tmp_path):
    refused(monkeypatch, tmp_path, 'nec1', [], 'NODE_UNREACHABLE_IN_LIST', unreachable=['nec1'])
