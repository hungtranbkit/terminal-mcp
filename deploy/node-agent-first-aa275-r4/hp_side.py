"""Controller-host checks for the node-agent-first rollout. Streamed over ssh stdin
to the HP controller host (writes no file there); uses the LIVE controller code
(591b411) and the controller's own node tokens in memory (never printed).

  gate   <node_id>                     read-only: leases, in-flight dispatch, heartbeat, sessions;
                                        r4: active tasks matched by bare OR qualified node/session target,
                                        malformed/unresolved/ambiguous active targets refuse
  verify <node_id> <since_epoch> <sessions_json>
                                        read-only: heartbeat after restart, /v1/health,
                                        /v1/resolve-cwd, repo-evidence statvfs evaluated with the
                                        aa275 controller predicate, old-controller session list
  verify-attested <node_id> <since_epoch> <sessions_json> <attestation_json>
                                        r3, for runtime-connected nodes (e.g. nec1) whose token is
                                        not in config: heartbeat after restart, PUBLIC unauthenticated
                                        /v1/health (no throttle failure, no token read) whose
                                        agent_generation must equal the node's --attest output, which
                                        must show the clean aa275 tree running; old-controller sessions
  canary <node_id> <name>              create -> kill -> reopen -> delete through the live
                                        controller tools; verifies absence afterwards
"""
import asyncio, json, os, shlex, sqlite3, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
LIVE = '/home/kimex/.cache/terminal-mcp/release-591b411fd7be-git-20261128'
sys.path.insert(0, LIVE)
STATE = Path.home() / '.local/state/terminal-mcp'


def require(c, code):
    if not c:
        raise SystemExit(json.dumps({'verdict': 'REFUSE', 'reason': code}))


def ro(db):
    return sqlite3.connect('file:' + str(STATE / db) + '?mode=ro', uri=True)


def node_row(node_id):
    with ro('nodes.db') as db:
        db.row_factory = sqlite3.Row
        r = db.execute('SELECT * FROM nodes WHERE id=?', (node_id,)).fetchone()
    require(r is not None, 'NODE_NOT_REGISTERED')
    return dict(r)


def hb_age(row):
    t = datetime.fromisoformat(row['last_heartbeat_at'])
    return (datetime.now(timezone.utc) - t).total_seconds(), t.timestamp()


def res(r):
    v = json.loads(r.content[0].text)
    return v.get('result', v)


async def tool(name, args, timeout=40):
    from terminal_mcp.chatgpt_sidecar import Backend
    return res(await Backend(timeout_seconds=timeout).call_tool(name, args))


def node_client_raw(node_id):
    from terminal_mcp.config import load_config
    cfg = load_config(os.environ['TERMINAL_MCP_CONFIG'])
    env = {}
    for line in (Path.home() / '.config/terminal-mcp/node-agent-tokens.env').read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#') and '=' in line:
            k, v = line.split('=', 1); vs = shlex.split(v); env[k.strip()] = vs[0] if vs else ''
    n = [x for x in cfg.nodes.remote_nodes if x.node_id == node_id]
    require(len(n) == 1 and env.get(n[0].token_env), 'NODE_CONFIG_OR_TOKEN_MISSING')
    ep, tok = n[0].endpoint.rstrip('/'), env[n[0].token_env]

    def get(path):
        req = urllib.request.Request(ep + path, headers={'Authorization': 'Bearer ' + tok})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            return e.code, {}
    return get


def valid_probe(effective_cwd, tv):
    """Verbatim predicate from aa275 terminal_mcp/controller.py (target-volume admission)."""
    return (
        effective_cwd is not None
        and isinstance(tv, dict)
        and tv.get('exists') is True
        and tv.get('readable') is True
        and tv.get('cwd') == effective_cwd
        and isinstance(tv.get('device'), int)
        and not isinstance(tv.get('device'), bool)
        and isinstance(tv.get('statvfs_free_bytes'), int)
        and not isinstance(tv.get('statvfs_free_bytes'), bool)
        and tv.get('statvfs_free_bytes') >= 1024 * 1024 * 1024
        and isinstance(tv.get('statvfs_free_inodes'), int)
        and not isinstance(tv.get('statvfs_free_inodes'), bool)
        and tv.get('statvfs_free_inodes') > 0
    )


async def session_map():
    """{node_id: set(names)} from the live controller, plus the set of unreachable node ids."""
    s = await tool('terminal_list_sessions', {})
    unreachable = {(u.get('node_id') if isinstance(u, dict) else u) for u in s.get('unreachable_nodes', [])}
    by_node = {}
    for r in s.get('sessions', []):
        by_node.setdefault(r.get('node_id'), set()).add(r.get('name'))
    return by_node, unreachable


async def sessions_on(node_id):
    by_node, unreachable = await session_map()
    require(node_id not in unreachable, 'NODE_UNREACHABLE_IN_LIST')
    return sorted(by_node.get(node_id, ()))


def task_node(row, node_id, by_node):
    """r4: decide whether an ACTIVE direct task targets node_id. Fail closed.
    Qualified 'node/session' -> exact node match (the session need not still be listed).
    Bare 'session' -> must resolve: listed only on other nodes -> not ours; listed on ours
    and elsewhere -> AMBIGUOUS; listed nowhere -> UNRESOLVED (it may live on an unlisted or
    unreachable node, or the listing raced). Malformed targets refuse."""
    t, tid = row['target'], row['task_id']
    require(isinstance(t, str) and t and t == t.strip(), 'TASK_TARGET_MALFORMED:' + str(tid))
    if '/' in t:
        node, _, sess = t.partition('/')
        require(node and sess and '/' not in sess, 'TASK_TARGET_MALFORMED:' + str(tid))
        return node == node_id
    holders = {n for n, names in by_node.items() if t in names}
    require(holders, 'TASK_TARGET_UNRESOLVED:' + str(tid))
    if node_id not in holders:
        return False
    require(holders == {node_id}, 'TASK_TARGET_AMBIGUOUS:' + str(tid))
    return True


async def gate(node_id):
    row = node_row(node_id)
    age, _ = hb_age(row)
    require(0 <= age <= 60, 'HEARTBEAT_NOT_FRESH')
    locks = await tool('terminal_resource_locks', {})
    live = [l for l in locks.get('locks', []) if not l.get('expired') and not str(l.get('resource_key', '')).startswith('node-health:')]
    require(not live, 'ACTIVE_WORK_LEASES')
    by_node, unreachable = await session_map()
    require(node_id not in unreachable, 'NODE_UNREACHABLE_IN_LIST')
    names = sorted(by_node.get(node_id, ()))
    with ro('direct_tasks.db') as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT task_id,target,state,pending_advance,input_sent_at,submit_confirmed_at,last_dispatch_at,observe_failures FROM direct_tasks WHERE state NOT IN ('DONE','FAILED','CANCELLED','BLOCKED')")]
    mine = [r for r in rows if task_node(r, node_id, by_node)]
    t = time.time()
    for r in mine:
        require(not r['pending_advance'], 'TASK_PENDING_ADVANCE:' + r['task_id'])
        require(r['input_sent_at'] is None or (r['submit_confirmed_at'] or 0) >= r['input_sent_at'], 'TASK_SUBMIT_IN_FLIGHT:' + r['task_id'])
        require(r['last_dispatch_at'] is None or t - r['last_dispatch_at'] >= 60, 'TASK_DISPATCHED_UNDER_60S:' + r['task_id'])
    print(json.dumps({'verdict': 'PASS', 'node_id': node_id, 'agent_version': row.get('agent_version'),
                      'heartbeat_age_s': round(age, 1), 'leases': 0, 'sessions': names,
                      'active_tasks_on_node': [{k: r[k] for k in ('task_id', 'target', 'state', 'observe_failures')} for r in mine],
                      'at': datetime.now(timezone.utc).isoformat()}))


async def verify(node_id, since, before_sessions):
    out = {'node_id': node_id}
    deadline = time.time() + 75
    while True:
        row = node_row(node_id); age, ts = hb_age(row)
        if ts > since:
            break
        require(time.time() < deadline, 'NO_HEARTBEAT_AFTER_RESTART')
        time.sleep(3)
    out['heartbeat_after_restart'] = True; out['agent_version'] = row.get('agent_version')
    out['registry_status_capacity'] = [row.get('status'), row.get('capacity_status')]
    get = node_client_raw(node_id)
    code, h = get('/v1/health'); require(code == 200 and h.get('status') == 'ok', 'HEALTH_FAILED')
    out['health'] = {'status': h.get('status'), 'version': h.get('version')}
    code, rc = get('/v1/resolve-cwd')
    require(code == 200 and rc.get('resolved') is True and isinstance(rc.get('cwd'), str), 'RESOLVE_CWD_FAILED:' + str(code))
    out['resolve_cwd'] = {'http': code, 'resolved': True}
    code, ev = get('/v1/repo-evidence?cwd=' + urllib.parse.quote(rc['cwd'], safe=''))
    require(code == 200, 'REPO_EVIDENCE_HTTP:' + str(code))
    out['repo_evidence_fields'] = {k: (k in ev) for k in ('device', 'statvfs_free_bytes', 'statvfs_free_inodes')}
    out['aa275_valid_probe'] = valid_probe(rc['cwd'], ev)
    require(out['aa275_valid_probe'], 'TARGET_VOLUME_PREDICATE_FALSE')
    after = await sessions_on(node_id)
    require(set(before_sessions) <= set(after), 'SESSIONS_MISSING_AFTER_UPGRADE')
    out['old_controller_sessions_preserved'] = len(before_sessions)
    print(json.dumps({'verdict': 'PASS', **out}))


AA275_SHA = 'aa275b95c34452633987392a27a071c36c1c30ee'
AA275_TREE = '26c7484c5d3b8d7f079408a929185e54c74a05db'


def public_health(endpoint):
    """GET /v1/health WITHOUT any Authorization header (route is unauthenticated)."""
    with urllib.request.urlopen(endpoint.rstrip('/') + '/v1/health', timeout=8) as r:
        require(r.status == 200, 'HEALTH_HTTP_NOT_200')
        return json.loads(r.read() or b'{}')


def attested_ok(node_id, row, att, health):
    require(isinstance(att, dict) and att.get('schema') == 'agent-attest-1', 'ATTEST_SCHEMA')
    require(att.get('node_id') == node_id == health.get('node_id') == att.get('health_node_id'), 'ATTEST_NODE_MISMATCH')
    import ipaddress
    try:
        ipaddress.ip_address(row.get('hostname') or '')
        registry_name = None          # registry stores an IP for this node; generation match binds identity
    except ValueError:
        registry_name = row.get('hostname')
    require(registry_name is None or att.get('hostname') == registry_name, 'ATTEST_HOST_MISMATCH')
    require(att.get('state') == 'NEW' and att.get('running_head') == AA275_SHA and att.get('running_tree') == AA275_TREE
            and att.get('running_dirty') is False, 'ATTEST_NOT_CLEAN_AA275')
    g = att.get('agent_generation')
    require(isinstance(g, str) and len(g) >= 16 and health.get('agent_generation') == g, 'ATTEST_GENERATION_MISMATCH')
    return True


async def verify_attested(node_id, since, before_sessions, att):
    row = node_row(node_id)
    require(row.get('endpoint', '').startswith('http'), 'NODE_ENDPOINT_NOT_REMOTE')
    deadline = time.time() + 75
    while True:
        row = node_row(node_id); age, ts = hb_age(row)
        if ts > since:
            break
        require(time.time() < deadline, 'NO_HEARTBEAT_AFTER_RESTART')
        time.sleep(3)
    h = public_health(row['endpoint'])
    require(h.get('status') == 'ok', 'HEALTH_FAILED')
    attested_ok(node_id, row, att, h)
    after = await sessions_on(node_id)
    require(set(before_sessions) <= set(after), 'SESSIONS_MISSING_AFTER_UPGRADE')
    print(json.dumps({'verdict': 'PASS', 'node_id': node_id, 'evidence': 'CODE_IDENTITY_ATTESTED',
                      'heartbeat_after_restart': True, 'agent_generation_match': True,
                      'running_tree': AA275_TREE, 'old_controller_sessions_preserved': len(before_sessions)}))


async def canary(node_id, name):
    require(name.startswith('tmcp-agentcanary-'), 'CANARY_NAME')
    require(name not in await sessions_on(node_id), 'CANARY_NAME_ALREADY_EXISTS')
    steps = {}
    try:
        c = await tool('terminal_create_session', {'name': name, 'agent_type': 'shell', 'node': node_id})
        steps['create'] = {k: c.get(k) for k in ('error', 'node_id', 'node', 'created') if k in c}
        require('error' not in c, 'CREATE_FAILED:' + str(c.get('error')))
        require(name in await sessions_on(node_id), 'CREATE_NOT_LISTED')
        k = await tool('terminal_kill_session', {'name': name, 'confirm_name': name})
        steps['kill'] = {x: k.get(x) for x in ('error', 'killed', 'reopen_available') if x in k}
        require('error' not in k, 'KILL_FAILED:' + str(k.get('error')))
        r = await tool('terminal_reopen_session', {'name': name, 'node': node_id})
        steps['reopen'] = {x: r.get(x) for x in ('error', 'node_id', 'reopened') if x in r}
        require('error' not in r, 'REOPEN_FAILED:' + str(r.get('error')))
        require(name in await sessions_on(node_id), 'REOPEN_NOT_LISTED')
    finally:
        d = await tool('terminal_delete_session', {'name': name, 'confirm': True})
        steps['delete'] = {x: d.get(x) for x in ('error', 'deleted') if x in d}
        steps['absent_after_delete'] = name not in await sessions_on(node_id)
    require('error' not in steps['delete'] and steps['absent_after_delete'], 'CANARY_CLEANUP_FAILED')
    print(json.dumps({'verdict': 'PASS', 'node_id': node_id, 'name': name, 'steps': steps}))


if __name__ == '__main__':
    mode, node = sys.argv[1], sys.argv[2]
    if mode == 'gate':
        asyncio.run(gate(node))
    elif mode == 'verify':
        asyncio.run(verify(node, float(sys.argv[3]), json.loads(sys.argv[4])))
    elif mode == 'verify-attested':
        asyncio.run(verify_attested(node, float(sys.argv[3]), json.loads(sys.argv[4]), json.loads(sys.argv[5])))
    elif mode == 'canary':
        asyncio.run(canary(node, sys.argv[3]))
    else:
        raise SystemExit(__doc__)
