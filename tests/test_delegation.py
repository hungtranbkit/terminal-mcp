"""Owner delegation: verified issuance, exact scope, idempotent use, fail closed."""

import json
import os
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from terminal_mcp import delegation as D

MUSE = "muse:muse_7cd2a0ad6e9541ac92481eeb"


@pytest.fixture
def clock():
    return [1_800_000_000.0]


@pytest.fixture
def store(tmp_path, clock):
    return D.DelegationStore(tmp_path / "d.db", clock=lambda: clock[0])


def owner():
    return D.VerifiedIssuer.from_access(SimpleNamespace(email="Owner@Example.com"))


def issue(store, **kw):
    args = dict(audiences=["muse"], actions=["dismiss_obsolete_prompt", "approve_read_only_audit"],
                resources=[MUSE], ttl_seconds=3600, max_uses=2, note="ZGH menu recovery")
    args.update(kw)
    return store.issue(owner(), **args)


def use(store, token, key="k1", **kw):
    args = dict(audience="muse", action="dismiss_obsolete_prompt", resource=MUSE,
                use_key=key, used_by="muse")
    args.update(kw)
    return store.use(token, **args)


# -- issuance is owner-only and bounded ---------------------------------------

@pytest.mark.parametrize("identity", [None, SimpleNamespace(email=None), SimpleNamespace(email="nope")])
def test_unverified_identities_cannot_issue(identity):
    with pytest.raises(D.DelegationError) as e:
        D.VerifiedIssuer.from_access(identity)
    assert e.value.code == "ISSUER_NOT_VERIFIED"


def test_issuer_allowlist_when_configured():
    with pytest.raises(D.DelegationError) as e:
        D.VerifiedIssuer.from_access(SimpleNamespace(email="x@y.z"), allowed=["owner@example.com"])
    assert e.value.code == "ISSUER_NOT_ALLOWED"
    assert D.VerifiedIssuer.from_access(SimpleNamespace(email="Owner@example.com"),
                                        allowed=["owner@example.com"]).email == "owner@example.com"


def test_a_self_made_issuer_object_is_refused(store):
    with pytest.raises(D.DelegationError) as e:
        store.issue(D.VerifiedIssuer(email="agent@x.y", source="agent"), audiences=["muse"],
                    actions=["rerun_tests"], resources=[MUSE], ttl_seconds=600, max_uses=1)
    assert e.value.code == "ISSUER_NOT_VERIFIED"


@pytest.mark.parametrize("kw, code", [
    (dict(actions=["merge"]), "FORBIDDEN_ACTION"),
    (dict(actions=["dismiss_obsolete_prompt", "enter_pin"]), "FORBIDDEN_ACTION"),
    (dict(actions=["trust_folder"]), "FORBIDDEN_ACTION"),
    (dict(actions=["anything_else"]), "INVALID_ACTION"),
    (dict(actions=[]), "INVALID_ACTION"),
    (dict(audiences=["root"]), "INVALID_AUDIENCE"),
    (dict(resources=["*"]), "INVALID_RESOURCE"),
    (dict(resources=["muse:muse_7cd2a0ad6e9541ac92481eeb; rm"]), "INVALID_RESOURCE"),
    (dict(resources=["repo:a/b/../c"]), "INVALID_RESOURCE"),
    (dict(ttl_seconds=8 * 86400), "INVALID_TTL"),
    (dict(ttl_seconds=10), "INVALID_TTL"),
    (dict(max_uses=0), "INVALID_MAX_USES"),
    (dict(max_uses=51), "INVALID_MAX_USES"),
])
def test_scope_is_bounded_at_issue(store, kw, code):
    with pytest.raises(D.DelegationError) as e:
        issue(store, **kw)
    assert e.value.code == code


# -- verify / use: exact scope -------------------------------------------------

def test_verify_is_read_only_and_exact(store):
    token = issue(store)["token"]
    ok = store.verify(token, audience="muse", action="dismiss_obsolete_prompt", resource=MUSE)
    assert ok["valid"] and ok["delegation"]["issuer"] == "owner@example.com"
    assert store.verify(token, audience="muse", action="dismiss_obsolete_prompt", resource=MUSE)["uses"] == 0
    for kw, why in [(dict(audience="claude"), "AUDIENCE_NOT_IN_SCOPE"),
                    (dict(action="implement_on_branch"), "ACTION_NOT_IN_SCOPE"),
                    (dict(action="merge"), "FORBIDDEN_ACTION"),
                    (dict(resource="muse:muse_000000000000000000000000"), "RESOURCE_NOT_IN_SCOPE")]:
        args = {**dict(audience="muse", action="dismiss_obsolete_prompt", resource=MUSE), **kw}
        assert store.verify(token, **args)["reason"] == why


def test_use_is_idempotent_by_key_and_bounded(store):
    token = issue(store)["token"]
    first = use(store, token, "muse_7cd2:dismiss")
    again = use(store, token, "muse_7cd2:dismiss")
    assert first["valid"] and not first["replayed"] and first["uses"] == 1
    assert again["valid"] and again["replayed"] and again["uses"] == 1      # never re-asked, never re-spent
    assert use(store, token, "k2", action="approve_read_only_audit")["uses"] == 2
    assert use(store, token, "k3")["reason"] == "USES_EXHAUSTED"
    assert use(store, token, "muse_7cd2:dismiss")["replayed"] is True        # still answerable


def test_use_key_cannot_be_reused_for_a_different_step(store):
    token = issue(store)["token"]
    use(store, token, "same")
    out = use(store, token, "same", action="approve_read_only_audit")
    assert out["reason"] == "USE_KEY_REUSED_FOR_ANOTHER_STEP"


def test_concurrent_uses_never_exceed_max(store):
    token = issue(store, max_uses=3)["token"]
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(use(store, token, f"k{i}")))
               for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(r["valid"] for r in results) == 3
    assert store.verify(token, audience="muse", action="dismiss_obsolete_prompt", resource=MUSE)["uses"] == 3


def test_expiry_and_revocation(store, clock):
    token = issue(store)["token"]
    did = token.split(".")[1]
    clock[0] += 3601
    assert use(store, token)["reason"] == "EXPIRED"
    token2 = issue(store)["token"]
    assert store.revoke(owner(), token2.split(".")[1], "changed my mind")
    assert use(store, token2)["reason"] == "REVOKED"
    with pytest.raises(D.DelegationError):
        store.revoke(D.VerifiedIssuer(email="a@b.c", source="agent"), did)


# -- forgery and tampering -----------------------------------------------------

def test_forged_or_malformed_tokens(store):
    token = issue(store)["token"]
    prefix, did, mac = token.split(".")
    for bad in ["", "x", f"{prefix}.{did}.{'0' * 64}", f"{prefix}.dlg_{'0' * 20}.{mac}",
                f"tmcpd2.{did}.{mac}", token + " ; rm -rf /"]:
        out = use(store, bad)
        assert not out["valid"] and out["reason"] in {"MALFORMED_TOKEN", "BAD_SIGNATURE", "UNKNOWN_DELEGATION"}


@pytest.mark.parametrize("sql", [
    "UPDATE delegations SET scope_json = replace(scope_json, '\"max_uses\":2', '\"max_uses\":50')",
    "UPDATE delegations SET max_uses = 50",
    "UPDATE delegations SET expires_at = expires_at + 999999",
    "UPDATE delegations SET scope_json = replace(scope_json, 'dismiss_obsolete_prompt', 'implement_on_branch')",
])
def test_direct_database_widening_is_detected(store, sql):
    token = issue(store)["token"]
    with sqlite3.connect(store.path) as c:
        c.execute(sql)
    assert use(store, token)["reason"] == "TAMPERED"


def test_widened_row_with_recomputed_digest_still_fails_without_the_key(store):
    token = issue(store)["token"]
    with sqlite3.connect(store.path) as c:
        row = c.execute("SELECT scope_json FROM delegations").fetchone()
        scope = json.loads(row[0])
        scope["actions"] = sorted(scope["actions"] + ["implement_on_branch"])
        c.execute("UPDATE delegations SET scope_json=?, digest=?", (D._canonical(scope), D._digest(scope)))
    assert use(store, token, action="implement_on_branch")["reason"] == "TAMPERED"


def test_key_is_created_0600_and_loose_permissions_fail_closed(tmp_path):
    s = D.DelegationStore(tmp_path / "a.db")
    assert oct(os.stat(s.key_path).st_mode & 0o777) == "0o600"
    os.chmod(s.key_path, 0o644)
    with pytest.raises(D.DelegationError) as e:
        D.DelegationStore(tmp_path / "a.db")
    assert e.value.code == "KEY_PERMISSIONS"


def test_receipts_are_chained_and_cover_refusals(store):
    token = issue(store)["token"]
    use(store, token)
    use(store, token, action="implement_on_branch", key="k9")
    events = [r["event"] for r in store.receipts()]
    assert events == ["ISSUED", "USED", "REFUSED"]
    assert store.verify_chain() == (True, None)
    with sqlite3.connect(store.path) as c:
        c.execute("UPDATE delegation_receipts SET detail='{}' WHERE event='REFUSED'")
    assert store.verify_chain()[0] is False


def test_token_never_appears_in_receipts_or_listing(store):
    token = issue(store)["token"]
    use(store, token)
    mac = token.split(".")[2]
    blob = json.dumps(store.receipts()) + json.dumps(store.list())
    assert mac not in blob


# -- dashboard routes: issuance needs a VERIFIED Access identity ---------------

def _dashboard(monkeypatch, tmp_path, identity, cf=True):
    from starlette.testclient import TestClient
    import terminal_mcp.dashboard as dashboard_module
    from terminal_mcp.core import TerminalService
    from terminal_mcp.dashboard import register_dashboard
    from terminal_mcp.mcp_app import build_mcp
    from tests.test_dashboard import _cf_access_config, input_config  # noqa: F401
    monkeypatch.setattr(D, "default_delegation_path", lambda: tmp_path / "state" / "delegations.db")
    monkeypatch.setattr(dashboard_module, "verify_access_assertion", lambda token, **kw: identity)
    config = _cf_access_config()
    if not cf:
        from dataclasses import replace
        config = replace(config, dashboard=replace(config.dashboard, cloudflare_access_team_domain=None,
                                                   cloudflare_access_audience=None))
    service = TerminalService(config)
    server = build_mcp(service)
    register_dashboard(server, service)
    return TestClient(server.streamable_http_app(), headers={"Origin": "http://testserver"})


BODY = {"audiences": ["muse"], "actions": ["dismiss_obsolete_prompt"], "resources": [MUSE],
        "ttl_seconds": 3600, "max_uses": 1, "note": "pilot"}
JWT = {"Cf-Access-Jwt-Assertion": "a-token-that-would-verify"}


def test_dashboard_issue_with_verified_identity(monkeypatch, tmp_path):
    from terminal_mcp.cf_access import AccessIdentity
    client = _dashboard(monkeypatch, tmp_path, AccessIdentity(email="owner@example.com", subject="u", raw_claims={}))
    r = client.post("/dashboard/api/delegations", json=BODY, headers=JWT)
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    store = D.DelegationStore()
    assert store.verify(token, audience="muse", action="dismiss_obsolete_prompt", resource=MUSE)["valid"]
    listed = client.get("/dashboard/api/delegations", headers=JWT).json()["delegations"]
    assert listed[0]["issuer"] == "owner@example.com" and token.split(".")[2] not in json.dumps(listed)
    r = client.post("/dashboard/api/delegations/revoke", json={"id": token.split(".")[1]}, headers=JWT)
    assert r.json() == {"revoked": True}


def test_dashboard_issue_without_assertion_is_refused(monkeypatch, tmp_path):
    client = _dashboard(monkeypatch, tmp_path, None)
    r = client.post("/dashboard/api/delegations", json=BODY)
    assert r.status_code == 403
    assert not (tmp_path / "state" / "delegations.db").exists()  # nothing created


def test_dashboard_issue_refused_when_access_is_not_configured(monkeypatch, tmp_path):
    # No Cloudflare Access -> the guard yields no identity -> nothing is issued,
    # even though other dashboard mutations would be allowed in that mode.
    client = _dashboard(monkeypatch, tmp_path, None, cf=False)
    r = client.post("/dashboard/api/delegations", json=BODY)
    assert r.status_code == 403 and r.json()["error"] == "ISSUER_NOT_VERIFIED"


def test_dashboard_issue_respects_the_issuer_allowlist_and_forbidden_actions(monkeypatch, tmp_path):
    from terminal_mcp.cf_access import AccessIdentity
    client = _dashboard(monkeypatch, tmp_path, AccessIdentity(email="someone@example.com", subject="u", raw_claims={}))
    monkeypatch.setenv("TERMINAL_MCP_DELEGATION_ISSUERS", "owner@example.com")
    assert client.post("/dashboard/api/delegations", json=BODY, headers=JWT).json()["error"] == "ISSUER_NOT_ALLOWED"
    monkeypatch.delenv("TERMINAL_MCP_DELEGATION_ISSUERS")
    bad = {**BODY, "actions": ["deploy"]}
    r = client.post("/dashboard/api/delegations", json=bad, headers=JWT)
    assert r.status_code == 400 and r.json()["error"] == "FORBIDDEN_ACTION"


def test_no_agent_reachable_surface_can_issue_a_delegation():
    """Issue/revoke exist only in the dashboard routes behind the verified
    identity; the MCP surfaces and CLIs never import the issuing API."""
    import inspect
    import terminal_mcp.compact_tools as compact
    import terminal_mcp.core as core
    import terminal_mcp.delegation_cli as cli
    import terminal_mcp.mcp_app as mcp_app
    import terminal_mcp.muse_queue_cli as muse_cli
    for module in (mcp_app, compact, core):
        source = inspect.getsource(module)
        assert "DelegationStore" not in source and "VerifiedIssuer" not in source
        assert "terminal_mcp.delegation" not in source and "from .delegation" not in source
    for module in (cli, muse_cli):
        source = inspect.getsource(module)
        assert ".issue(" not in source and ".revoke(" not in source and "VerifiedIssuer" not in source


# -- receiving agents: CLI and Muse ---------------------------------------------

def test_cli_reads_token_from_stdin_and_fails_closed(store, monkeypatch, capsys):
    import io
    from terminal_mcp import delegation_cli
    monkeypatch.setattr(D, "default_delegation_path", lambda: store.path)
    token = issue(store)["token"]
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    rc = delegation_cli.main(["verify", "--audience", "muse",
                              "--action", "dismiss_obsolete_prompt", "--resource", MUSE])
    assert rc == 0 and json.loads(capsys.readouterr().out)["valid"] is True
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    rc = delegation_cli.main(["verify", "--audience", "muse",
                              "--action", "implement_on_branch", "--resource", MUSE])
    assert rc == 3


def test_muse_delegation_use_records_owner_approval_once(store, tmp_path, monkeypatch, capsys):
    import io
    from terminal_mcp import muse_queue_cli
    from terminal_mcp.muse_queue import MuseTaskStore
    muse = MuseTaskStore(tmp_path / "muse.db")
    job = muse.submit("recover the menu", source="chatgpt", idempotency_key="z1")
    muse.claim_next()
    resource = f"muse:{job['id']}"
    monkeypatch.setattr(D, "default_delegation_path", lambda: store.path)
    token = issue(store, resources=[resource], max_uses=1)["token"]
    argv = ["--db", str(tmp_path / "muse.db"), "delegation-use", job["id"], "--action",
            "dismiss_obsolete_prompt"]
    for _ in range(2):                                     # asked twice: one use, one milestone
        monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
        assert muse_queue_cli.main(argv) == 0
    notes = [p for p in muse.get(job["id"])["progress"] if "owner delegation" in str(p)]
    assert len(notes) == 1 and "cloudflare_access" in str(notes[0])
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    bad = argv[:-2] + ["--action", "implement_on_branch"]
    assert muse_queue_cli.main(bad) == 1
    assert "DELEGATION_ACTION_NOT_IN_SCOPE" in capsys.readouterr().out
    other = muse.submit("other", source="chatgpt", idempotency_key="z2")
    monkeypatch.setattr("sys.stdin", io.StringIO(token + "\n"))
    assert muse_queue_cli.main(["--db", str(tmp_path / "muse.db"), "delegation-use", other["id"],
                                "--action", "dismiss_obsolete_prompt"]) == 1



# -- independent review 11 regressions ----------------------------------------------

def test_r11_receivers_ignore_agent_controlled_locations(tmp_path, monkeypatch):
    """A receiving agent cannot point verification at a database + key it
    fabricated: no path argument, and HOME/XDG/env overrides are ignored."""
    import pwd
    from terminal_mcp import delegation_cli, muse_queue_cli
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "x"))
    monkeypatch.setenv("TERMINAL_MCP_DELEGATION_DB", str(tmp_path / "fake.db"))
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    assert str(D.default_delegation_path()).startswith(real_home)
    assert "tmp" not in str(D.default_delegation_path().relative_to(real_home))
    with pytest.raises(SystemExit):
        delegation_cli.main(["--db", str(tmp_path / "fake.db"), "verify", "--audience", "muse",
                             "--action", "rerun_tests", "--resource", MUSE])
    with pytest.raises(SystemExit):
        muse_queue_cli.main(["delegation-use", "muse_x", "--action", "rerun_tests",
                             "--delegation-db", str(tmp_path / "fake.db")])
