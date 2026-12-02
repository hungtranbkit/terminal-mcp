"""Unit tests for kit r3 additions (nec1 pin, --attest, hp_side verify-attested). Offline."""
import json, sys
from pathlib import Path
import pytest
KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
import node_upgrade as nu
import hp_side as hs

G = 'ab' * 8


def att(**o):
    a = {'schema': 'agent-attest-1', 'node_id': 'nec1', 'health_node_id': 'nec1', 'hostname': 'rag-PC-VKL24XZG3',
         'state': 'NEW', 'running_head': nu.NEW, 'running_tree': nu.TREE, 'running_dirty': False, 'agent_generation': G}
    a.update(o); return a


ROW = {'hostname': 'rag-PC-VKL24XZG3', 'endpoint': 'http://100.110.169.38:8790'}
H = {'status': 'ok', 'node_id': 'nec1', 'agent_generation': G}


def test_constants_agree():
    assert (hs.AA275_SHA, hs.AA275_TREE) == (nu.NEW, nu.TREE)


def test_attested_ok():
    assert hs.attested_ok('nec1', ROW, att(), H)


@pytest.mark.parametrize('bad,code', [
    ({'agent_generation': 'cd' * 8}, 'ATTEST_GENERATION_MISMATCH'),
    ({'agent_generation': 'short'}, 'ATTEST_GENERATION_MISMATCH'),
    ({'running_tree': 'x' * 40}, 'ATTEST_NOT_CLEAN_AA275'),
    ({'running_dirty': True}, 'ATTEST_NOT_CLEAN_AA275'),
    ({'state': 'OLD'}, 'ATTEST_NOT_CLEAN_AA275'),
    ({'hostname': 'other'}, 'ATTEST_HOST_MISMATCH'),
    ({'node_id': 'macbook'}, 'ATTEST_NODE_MISMATCH'),
    ({'schema': 'x'}, 'ATTEST_SCHEMA')])
def test_attested_refusals(bad, code):
    with pytest.raises(SystemExit, match=code):
        hs.attested_ok('nec1', ROW, att(**bad), H)


def test_health_node_mismatch_refused():
    with pytest.raises(SystemExit, match='ATTEST_NODE_MISMATCH'):
        hs.attested_ok('nec1', ROW, att(), {**H, 'node_id': 'win'})


def test_nec1_spec_pinned_exactly():
    s = nu.load_spec(KIT / 'nodes/nec1.json')
    assert (s['old_sha'], s['old_tree']) == ('d51493dbf1c13ab667f2ecf549d42e6e3ff78949', '2d7b9e0bf68cc9dbd8e0a8ebf8c994decca9175c')
    assert s['exec_start'] == '/home/rag/terminal-mcp/.venv/bin/terminal-node-agent'
    assert s['config_env'] == '/home/rag/terminal-mcp/config.yaml' and s['repo'] == '/home/rag/terminal-mcp'
    assert s['health_url'] == 'http://100.110.169.38:8790/v1/health'
    # own drop-in must sort after every observed drop-in
    assert all(nu.DROP_NAME > d for d in s['_observed_drop_ins'])


def test_nec1_bundle_prerequisite_is_ancestor():
    import subprocess
    repo = Path.home() / '.cache/tmcp-128-work/aa275-agent'
    if not repo.exists():
        pytest.skip('repo not present')
    for p in nu.BUNDLE_PREREQS:
        subprocess.check_call(['git', '-C', str(repo), 'merge-base', '--is-ancestor', p, 'd51493dbf1c13ab667f2ecf549d42e6e3ff78949'])
    assert subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'd51493dbf1c1:pyproject.toml'], text=True).strip() == nu.PYPROJECT_BLOB
    assert subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'd51493dbf1c1^{tree}'], text=True).strip() == '2d7b9e0bf68cc9dbd8e0a8ebf8c994decca9175c'


def test_attest_classifies(monkeypatch, tmp_path):
    s = nu.load_spec(KIT / 'nodes/nec1.json')
    monkeypatch.setattr(nu, 'prop', lambda u, n: {'MainPID': '42', 'ActiveState': 'active'}[n])
    monkeypatch.setattr(nu.Path, 'resolve', lambda self: Path(s['new_dir']) if 'proc' in str(self) or str(self) == s['new_dir'] else Path(str(self)))
    monkeypatch.setattr(nu, 'run', lambda *a, **k: (nu.NEW + ' ' + nu.TREE) if 'rev-parse' in a else '')
    monkeypatch.setattr(nu, 'health', lambda url, timeout=4: {'node_id': 'nec1', 'agent_generation': G, 'version': '0.14.0'})
    monkeypatch.setattr(nu.socket, 'gethostname', lambda: 'rag-PC-VKL24XZG3')
    monkeypatch.setattr(nu, 'packet_integrity', lambda: 'm' * 64)
    a = nu.attest(s)
    assert a['state'] == 'NEW' and a['agent_generation'] == G and hs.attested_ok('nec1', ROW, a, H)
    monkeypatch.setattr(nu.socket, 'gethostname', lambda: 'elsewhere')
    with pytest.raises(AssertionError, match='WRONG_HOST'):
        nu.attest(s)


def test_ip_registry_hostname_uses_generation_binding():
    row = {'hostname': '100.81.85.120', 'endpoint': 'http://100.81.85.120:8790'}
    assert hs.attested_ok('nec1', row, att(hostname='dell-Latitude-5511'), H)
