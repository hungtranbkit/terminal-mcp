"""Node-agent-first upgrade to merged main aa275b95 (PR142 + PR148). Fail-closed.

Why: since PR142 the controller's remote create/reopen requires the node agent's
GET /v1/resolve-cwd and statvfs fields in /v1/repo-evidence. Fleet agents (0.14.0)
lack both, so every node agent must run this artifact BEFORE any controller upgrade.
The agent API change from any pinned old SHA to aa275 is additive only (route set
is a superset; node_agent.py diff is insertions only), so the old controller keeps working.

Run ON the node, as the agent's user, from an independent shell:
  python3 -B node_upgrade.py <cmd> nodes/<node_id>.json
cmd: --verify-packet | --inventory | --preflight | --attest | --stage | --activate | --rollback
--inventory/--preflight/--attest are read-only. --stage writes only git objects (offline
bundle, no refs/FETCH_HEAD/network) plus one detached worktree. --activate installs
one own drop-in, restarts ONLY the agent unit, and auto-rolls back on any failed check.
"""
import hashlib, json, os, shlex, socket, subprocess, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from packet_runtime import require, ensure_unoptimized

NEW = 'aa275b95c34452633987392a27a071c36c1c30ee'
TREE = '26c7484c5d3b8d7f079408a929185e54c74a05db'
PYPROJECT_BLOB = 'f638c2ef9953eb95b6c8af23708f9605ba17add7'
BUNDLE = 'source-aa275-agent.bundle'
BUNDLE_PREREQS = ('5d4ee0a29f2b98d6d35230bbe8d4881b402d328c',)
DROP_NAME = 'z' * 16 + '-agent-aa275b95c344.conf'
STAGE_RESERVE = 96 * 1024 ** 2       # measured worktree ~20-28 MB + bundle 98 KB
DISK_FLOOR = 2 * 1024 ** 3           # never leave the agent volume below 2 GiB free
MEM_FLOOR_KIB = 512 * 1024


def run(*a, timeout=60, check=True):
    p = subprocess.run(a, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError('CMD_FAILED:' + a[0] + ':' + (p.stderr.strip().splitlines() or ['?'])[-1][:120])
    return p.stdout.strip()


def digest(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def now(): return datetime.now(timezone.utc).isoformat()
def prop(unit, name): return run('systemctl', '--user', 'show', unit, '-p', name, '--value')


def load_spec(path):
    s = json.loads(Path(path).read_text())
    for k in ('node_id', 'hostname', 'unit', 'repo', 'venv_python', 'exec_start', 'old_sha', 'old_tree',
              'old_dir', 'new_dir', 'health_url', 'config_env'):
        require(s.get(k), 'SPEC_MISSING:' + k)
    s['drop_dir'] = Path.home() / '.config/systemd/user' / (s['unit'] + '.d')
    s['drop'] = s['drop_dir'] / DROP_NAME
    s['state'] = Path.home() / '.cache/terminal-mcp/rollbacks' / ('agent-aa275b95c344-' + s['node_id'])
    return s


def packet_integrity():
    lines = (HERE / 'IMMUTABLE_SHA256SUMS').read_text().splitlines()
    require(lines, 'PACKET_MANIFEST_EMPTY')
    for line in lines:
        sha, name = line.split('  ', 1)
        require(digest(HERE / name) == sha, 'PACKET_CHANGED:' + name)
    return digest(HERE / 'IMMUTABLE_SHA256SUMS')


def env_of(unit):
    return dict(x.split('=', 1) for x in shlex.split(prop(unit, 'Environment')) if '=' in x)


def exec_argv_config(unit):
    """--config value from the unit's ExecStart argv, or None."""
    raw = prop(unit, 'ExecStart')
    if 'argv[]=' not in raw:
        return None
    argv = shlex.split(raw.split('argv[]=', 1)[1].split(' ;', 1)[0])
    for i, a in enumerate(argv):
        if a == '--config' and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith('--config='):
            return a.split('=', 1)[1]
    return None


def config_sources(unit, env):
    """Every config source the agent can see. The pin requires exactly one distinct
    path (env TERMINAL_MCP_CONFIG and/or ExecStart --config); none => refuse."""
    return {v for v in (env.get('TERMINAL_MCP_CONFIG'), exec_argv_config(unit)) if v}


def panes():
    out = run('tmux', 'list-panes', '-a', '-F', '#{session_name} #{pane_id} #{pane_pid}', check=False)
    return sorted(out.splitlines())


def tmux_server():
    try:
        return run('tmux', 'display-message', '-p', '#{pid}')
    except Exception:
        return None


def health(url, timeout=4):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        require(r.status == 200, 'HEALTH_HTTP_NOT_200')
        return json.loads(r.read() or b'{}')


def capacity(path, reserve):
    st = os.statvfs(str(path))
    free = st.f_bavail * st.f_frsize
    require(isinstance(free, int) and free > 0, 'CAPACITY_UNVERIFIABLE')
    require(free - reserve >= DISK_FLOOR, 'DISK_TOO_LOW')
    mem = {l.split(':')[0]: int(l.split()[1]) for l in open('/proc/meminfo')}
    require('MemAvailable' in mem, 'CAPACITY_UNVERIFIABLE')
    require(mem['MemAvailable'] >= MEM_FLOOR_KIB, 'MEMORY_TOO_LOW')
    return {'free_bytes': free, 'mem_available_kib': mem['MemAvailable']}


def inventory(s):
    """Read-only facts an owner can post to bind a spec (no secrets)."""
    unit = s['unit'] if isinstance(s, dict) else s
    env = env_of(unit)
    pp = env.get('PYTHONPATH', '')
    out = {'hostname': socket.gethostname(), 'unit': unit, 'active': prop(unit, 'ActiveState'),
           'kill_mode': prop(unit, 'KillMode'), 'working_directory': prop(unit, 'WorkingDirectory'),
           'pythonpath': pp, 'exec_start': prop(unit, 'ExecStart').split(' ; ')[0],
           'drop_ins': [Path(p).name for p in shlex.split(prop(unit, 'DropInPaths'))],
           'config_env': env.get('TERMINAL_MCP_CONFIG'), 'exec_argv_config': exec_argv_config(unit),
           'tmux_server_pid': tmux_server(),
           'pane_count': len(panes())}
    if pp and Path(pp, '.git').exists():
        out['source_head_tree'] = run('git', '-C', pp, 'rev-parse', 'HEAD', 'HEAD^{tree}').split()
        out['source_dirty'] = bool(run('git', '-C', pp, 'status', '--porcelain', '--untracked-files=no'))
        out['repo'] = str(Path(run('git', '-C', pp, 'rev-parse', '--path-format=absolute', '--git-common-dir')).parent)
    try:
        out['capacity'] = capacity(Path.home(), 0)
    except Exception as exc:
        out['capacity'] = 'REFUSED:' + str(exc)
    return out


def baseline_gate(s, expect_old=True):
    require(socket.gethostname() == s['hostname'], 'WRONG_HOST')
    unit = s['unit']
    require(prop(unit, 'ActiveState') == 'active', 'UNIT_NOT_ACTIVE')
    require(prop(unit, 'KillMode') == 'process', 'KILLMODE_NOT_PROCESS')  # tmux lives in this cgroup
    require(prop(unit, 'ExecStart').split(' ; ')[0] == '{ path=' + s['exec_start'], 'EXEC_START_CHANGED')
    env = env_of(unit)
    require(config_sources(unit, env) == {s['config_env']}, 'CONFIG_SOURCE_CHANGED')
    if expect_old:
        require(prop(unit, 'WorkingDirectory') == s['old_dir'], 'EFFECTIVE_OLD_CWD_WRONG')
        require(env.get('PYTHONPATH') == s['old_dir'], 'EFFECTIVE_OLD_PYTHONPATH_WRONG')
        require(not s['drop'].exists() and not s['drop'].is_symlink(), 'OWN_DROPIN_ALREADY_PRESENT')
    require(run('git', '-C', s['old_dir'], 'rev-parse', 'HEAD', 'HEAD^{tree}').split() == [s['old_sha'], s['old_tree']], 'OLD_SOURCE_SHA_MISMATCH')
    require(not run('git', '-C', s['old_dir'], 'status', '--porcelain', '--untracked-files=no'), 'OLD_SOURCE_DIRTY')
    require(run('git', '-C', s['old_dir'], 'rev-parse', 'HEAD:pyproject.toml') == PYPROJECT_BLOB, 'DEPENDENCY_CHANGE_REFUSED')
    names = [Path(p).name for p in shlex.split(prop(unit, 'DropInPaths'))]
    require(all(DROP_NAME > n for n in names if n != DROP_NAME), 'DROPIN_ORDER')
    require(Path(s['venv_python']).is_file(), 'VENV_PYTHON_MISSING')
    require(tmux_server() is not None, 'TMUX_SERVER_UNREADABLE')
    health(s['health_url'])


def source_gate(s):
    d = Path(s['new_dir'])
    require(d.is_dir() and not d.is_symlink(), 'SOURCE_NOT_STAGED')
    require(run('git', '-C', str(d), 'rev-parse', 'HEAD', 'HEAD^{tree}', 'HEAD:pyproject.toml').split() == [NEW, TREE, PYPROJECT_BLOB], 'SOURCE_SHA_MISMATCH')
    require(not run('git', '-C', str(d), 'status', '--porcelain'), 'SOURCE_DIRTY')
    code = ('import sys,terminal_mcp,terminal_mcp.node_agent as na,inspect\n'
            'from terminal_mcp.config import load_config\n'
            'load_config(sys.argv[1])\n'
            'src=inspect.getsource(na)\n'
            'assert \'Route("/v1/resolve-cwd"\' in src and "statvfs_free_bytes" in src\n'
            'print(terminal_mcp.__file__)')
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(Path.home()), 'PYTHONPATH': str(d),
           'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONOPTIMIZE': '0'}
    try:
        p = subprocess.run([s['venv_python'], '-B', '-c', code, s['config_env']], cwd='/', env=env,
                           capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise RuntimeError('CANDIDATE_IMPORT_TIMEOUT')
    # Only the exception class is surfaced; config values are never printed.
    require(p.returncode == 0, 'CANDIDATE_IMPORT_OR_CONFIG_FAILED:' + (p.stderr.strip().splitlines() or ['?'])[-1].split(':')[0][:60])
    require(p.stdout.strip() == str(d / 'terminal_mcp/__init__.py'), 'CANDIDATE_IMPORT_PATH_WRONG')


def preflight(s, staged):
    ensure_unoptimized()
    m = packet_integrity()
    baseline_gate(s)
    cap = capacity(Path(s['new_dir']).parent if Path(s['new_dir']).parent.exists() else Path.home(),
                   0 if staged else STAGE_RESERVE)
    if staged:
        source_gate(s)
    return {'manifest': m, 'capacity': cap, 'panes': panes(), 'tmux_server_pid': tmux_server(),
            'main_pid': prop(s['unit'], 'MainPID')}


def stage(s):
    pre = preflight(s, staged=False)
    d = Path(s['new_dir'])
    if d.exists():
        source_gate(s); print('STAGE_ALREADY_EXACT'); return
    repo = s['repo']
    for sha in BUNDLE_PREREQS:
        require(subprocess.run(['git', '-C', repo, 'cat-file', '-e', sha + '^{commit}']).returncode == 0, 'BUNDLE_PREREQ_MISSING:' + sha[:12])
    run('git', '-C', repo, 'bundle', 'verify', '-q', str(HERE / BUNDLE), timeout=120)
    heads = run('git', '-C', repo, 'bundle', 'unbundle', str(HERE / BUNDLE), timeout=180)
    require(heads.split()[0] == NEW, 'BUNDLE_HEAD_MISMATCH')
    run('git', '-C', repo, 'worktree', 'add', '--detach', str(d), NEW, timeout=180)
    source_gate(s)
    s['state'].mkdir(parents=True, exist_ok=True)
    (s['state'] / 'stage-receipt.json').write_text(json.dumps({
        'at': now(), 'node_id': s['node_id'], 'sha': NEW, 'tree': TREE, 'dir': str(d),
        'allocated_bytes': int(run('du', '-sB1', str(d)).split()[0]),
        'capacity_before': pre['capacity'], 'packet_manifest_sha256': pre['manifest']}, indent=2))
    print('STAGED_EXACT_NO_RESTART')


def wait_health(s, sha_dir, old_pid):
    for _ in range(40):
        try:
            pid = prop(s['unit'], 'MainPID')
            if prop(s['unit'], 'ActiveState') == 'active' and pid not in ('0', old_pid):
                health(s['health_url'], timeout=2)
                require(Path('/proc', pid, 'cwd').resolve() == Path(sha_dir).resolve(), 'RUNNING_CWD_WRONG')
                return pid
        except AssertionError:
            raise
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError('AGENT_HEALTH_TIMEOUT')


def preserved(before, after_panes, after_server):
    require(after_server == before['tmux_server_pid'], 'TMUX_SERVER_CHANGED')
    lost = sorted(set(before['panes']) - set(after_panes))
    require(not lost, 'PANES_LOST:' + str(len(lost)))


def rollback(s, reason='MANUAL'):
    ensure_unoptimized()
    require(s['drop'].is_file() and not s['drop'].is_symlink()
            and s['drop'].read_bytes() == candidate_conf(s).encode(), 'OWN_DROPIN_CHANGED_REFUSE_ROLLBACK')
    before = json.loads((s['state'] / 'activation-before.json').read_text())
    require(tmux_server() == before['tmux_server_pid'], 'TMUX_SERVER_CHANGED_REFUSE_RESTART')
    s['drop'].unlink(); run('systemctl', '--user', 'daemon-reload')
    require(prop(s['unit'], 'WorkingDirectory') == s['old_dir'] and env_of(s['unit']).get('PYTHONPATH') == s['old_dir'], 'ROLLBACK_EFFECTIVE_SOURCE_WRONG')
    old_pid = prop(s['unit'], 'MainPID')
    run('systemctl', '--user', 'restart', s['unit'])
    pid = wait_health(s, s['old_dir'], old_pid)
    preserved(before, panes(), tmux_server())
    (s['state'] / 'rollback-receipt.json').write_text(json.dumps({
        'at': now(), 'node_id': s['node_id'], 'reason': reason, 'restored_sha': s['old_sha'],
        'main_pid': pid, 'panes_preserved': True, 'tmux_server_preserved': True,
        'staged_source_retained': s['new_dir']}, indent=2))
    print('ROLLBACK_PASS_OLD_SOURCE_PANES_PRESERVED')


def attest(s):
    """Read-only code-identity attestation of the RUNNING agent (r3). Binds the process the
    node owner inspects to the one the controller host sees through the public, random,
    per-process /v1/health agent_generation. Reads no token and calls no authenticated route."""
    pid = prop(s['unit'], 'MainPID')
    require(prop(s['unit'], 'ActiveState') == 'active' and pid not in ('', '0'), 'AGENT_NOT_ACTIVE')
    cwd = str(Path('/proc', pid, 'cwd').resolve())
    head, tree = run('git', '-C', cwd, 'rev-parse', 'HEAD', 'HEAD^{tree}').split()
    dirty = bool(run('git', '-C', cwd, 'status', '--porcelain', '--untracked-files=no'))
    h1 = health(s['health_url'])
    require(prop(s['unit'], 'MainPID') == pid, 'AGENT_RESTARTED_DURING_ATTEST')
    out = {'schema': 'agent-attest-1', 'at': now(), 'node_id': s['node_id'], 'hostname': socket.gethostname(),
           'main_pid': pid, 'running_cwd': cwd, 'running_head': head, 'running_tree': tree, 'running_dirty': dirty,
           'health_node_id': h1.get('node_id'), 'agent_generation': h1.get('agent_generation'),
           'agent_version': h1.get('version'),
           'state': ('NEW' if (cwd == str(Path(s['new_dir']).resolve()) and head == NEW and tree == TREE and not dirty)
                     else 'OLD' if (cwd == str(Path(s['old_dir']).resolve()) and head == s['old_sha']) else 'UNEXPECTED'),
           'packet_manifest_sha256': packet_integrity()}
    require(out['hostname'] == s['hostname'], 'WRONG_HOST')
    require(isinstance(out['agent_generation'], str) and len(out['agent_generation']) >= 16, 'GENERATION_UNAVAILABLE')
    return out


def candidate_conf(s):
    return ('[Service]\nWorkingDirectory={d}\nEnvironment=PYTHONPATH={d}\nKillMode=process\n').format(d=s['new_dir'])


def activate(s):
    before = preflight(s, staged=True)
    s['state'].mkdir(parents=True, exist_ok=True)
    (s['state'] / 'activation-before.json').write_text(json.dumps(before, indent=2))
    installed = restarted = False
    try:
        s['drop_dir'].mkdir(mode=0o755, parents=True, exist_ok=True)
        require(s['drop_dir'].is_dir() and not s['drop_dir'].is_symlink(), 'DROPIN_DIR_UNSAFE')
        with s['drop'].open('x') as f:
            f.write(candidate_conf(s))
        installed = True
        run('systemctl', '--user', 'daemon-reload')
        require(prop(s['unit'], 'WorkingDirectory') == s['new_dir'], 'EFFECTIVE_CWD_WRONG')
        require(env_of(s['unit']).get('PYTHONPATH') == s['new_dir'], 'EFFECTIVE_PYTHONPATH_WRONG')
        require(prop(s['unit'], 'KillMode') == 'process', 'KILLMODE_NOT_PROCESS')
        require(tmux_server() == before['tmux_server_pid'], 'TMUX_SERVER_CHANGED')
        restarted = True
        run('systemctl', '--user', 'restart', s['unit'])
        pid = wait_health(s, s['new_dir'], before['main_pid'])
        time.sleep(3)
        preserved(before, panes(), tmux_server())
        require(prop(s['unit'], 'MainPID') == pid, 'AGENT_NOT_STABLE')
        receipt = {'at': now(), 'node_id': s['node_id'], 'sha': NEW, 'tree': TREE, 'old_sha': s['old_sha'],
                   'main_pid_before': before['main_pid'], 'main_pid_after': pid,
                   'tmux_server_pid': before['tmux_server_pid'], 'panes_before': len(before['panes']),
                   'panes_after': len(panes()), 'panes_preserved': True,
                   'drop_in': str(s['drop']), 'rollback': 'node_upgrade.py --rollback nodes/' + s['node_id'] + '.json',
                   'packet_manifest_sha256': before['manifest']}
        receipt['attestation'] = attest(s)
        require(receipt['attestation']['state'] == 'NEW', 'ATTEST_NOT_NEW')
        (s['state'] / 'activation-receipt.json').write_text(json.dumps(receipt, indent=2))
        print(json.dumps(receipt))
        print('ACTIVATED_AGENT_HEALTHY_PANES_PRESERVED')
    except BaseException:
        if installed:
            if restarted:
                rollback(s, 'AUTO_AFTER_FAILED_ACTIVATION')
            else:
                require(s['drop'].read_bytes() == candidate_conf(s).encode(), 'OWN_DROPIN_CHANGED_REFUSE_CLEANUP')
                s['drop'].unlink(); run('systemctl', '--user', 'daemon-reload')
        raise


if __name__ == '__main__':
    os.umask(0o077)
    ensure_unoptimized()
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    cmd, spec_path = sys.argv[1], sys.argv[2]
    if cmd == '--inventory':
        print(json.dumps(inventory(spec_path if not spec_path.endswith('.json') else load_spec(spec_path)), indent=1)); sys.exit(0)
    spec_rel = Path(spec_path)
    require(not spec_rel.is_absolute() and spec_rel.parts[0] == 'nodes', 'SPEC_MUST_BE_PACKET_FILE')
    pinned = [l.split('  ', 1)[1] for l in (HERE / 'IMMUTABLE_SHA256SUMS').read_text().splitlines()]
    require(spec_rel.as_posix() in pinned, 'SPEC_NOT_IN_MANIFEST')
    packet_integrity()
    s = load_spec(HERE / spec_rel)
    if cmd == '--verify-packet':
        print('PACKET_INTEGRITY_PASS', packet_integrity())
    elif cmd == '--preflight':
        r = preflight(s, staged=Path(s['new_dir']).exists()); print(json.dumps({k: (len(v) if k == 'panes' else v) for k, v in r.items()})); print('PREFLIGHT_PASS_NO_MUTATION')
    elif cmd == '--attest':
        print(json.dumps(attest(s)))
    elif cmd == '--stage':
        stage(s)
    elif cmd == '--activate':
        activate(s)
    elif cmd == '--rollback':
        rollback(s)
    else:
        raise SystemExit(__doc__)
