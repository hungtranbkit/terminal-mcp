"""Owner-Driven Orchestration V1: one scope-bound, owner-decided approval.

The approval record that already exists (`work_approvals`) gains a scope:
action + target + constraints, bound by a digest. The rules tested here:

* Only a server-verified identity decides a scoped approval. The dashboard has
  one (Cloudflare Access); MCP does not, so MCP fails closed. Both surfaces
  call the same server function, so neither can be used to bypass the other.
* Same scope = same approval: retry and recovery reuse it, no second ask.
* Changed scope, expiry, revocation or rejection fail closed.
* Duplicate concurrent requests for one scope open one gate.
* The scope fields and a final decision are immutable in the database.
* Every gate check is an append-only work event, with secrets redacted.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from terminal_mcp import dashboard as dashboard_module
from terminal_mcp import work_store as ws
from terminal_mcp.cf_access import AccessIdentity
from terminal_mcp.config import (AppConfig, DashboardConfig, InputPolicyConfig,
                                 PermissionsConfig)
from terminal_mcp.core import TerminalService
from terminal_mcp.dashboard import register_dashboard
from terminal_mcp.mcp_app import build_mcp
from terminal_mcp.queue_service import QueueService
from terminal_mcp.queue_store import QueueStore
from terminal_mcp.work_service import WorkService
from terminal_mcp.work_store import WorkStore

OWNER = "owner@example.test"
SCOPE = {"action": "dev_implement", "target": "repo:terminal-mcp@branch:feat-x",
         "constraints": {"deploy": False, "merge": False, "root": False}}
WIDER = {"action": "dev_implement", "target": "repo:terminal-mcp@branch:feat-x",
         "constraints": {"deploy": True, "merge": False, "root": False}}


def _store(tmp_path, name="work.db"):
    return WorkStore(tmp_path / name)


def _run(store):
    run = store.create_run(title="T", goal="G", created_by="agent:worker")
    return run.work_id


def _approve(store, work_id, scope=SCOPE, **kw):
    gate = store.request_approval(work_id, kind="owner_scope", summary="DEV only",
                                  requested_by="agent:worker", scope=scope)
    return store.decide_approval(gate["approval_id"], decision="APPROVED",
                                 decided_by="ignored-client-value",
                                 verified_identity=OWNER, owner_identities=(OWNER,), **kw)


# -- store: authority -----------------------------------------------------------------

def test_scoped_decision_requires_a_server_verified_identity(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by="agent:worker", scope=SCOPE)
    with pytest.raises(ws.ApprovalRefused) as refused:
        store.decide_approval(gate["approval_id"], decision="APPROVED",
                              decided_by="human:self-declared")
    assert refused.value.code == "OWNER_IDENTITY_UNVERIFIED"
    assert store.approvals_for(work_id)[0]["decision"] == ws.APPROVAL_PENDING


def test_decider_is_the_verified_identity_never_the_client_value(tmp_path):
    store = _store(tmp_path)
    approval = _approve(store, _run(store))
    assert approval["decided_by"] == OWNER
    assert approval["scope_digest"].startswith("sha256:")


def test_requester_still_cannot_decide_its_own_scoped_gate(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by=OWNER, scope=SCOPE)
    with pytest.raises(ws.ApprovalRefused):
        store.decide_approval(gate["approval_id"], decision="APPROVED",
                              decided_by=OWNER, verified_identity=OWNER, owner_identities=(OWNER,))


def test_legacy_unscoped_approvals_behave_exactly_as_before(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = store.request_approval(work_id, kind="production_deploy", summary="s",
                                  requested_by="agent:worker")
    decided = store.decide_approval(gate["approval_id"], decision="APPROVED",
                                    decided_by="human:hung")
    assert decided["decided_by"] == "human:hung"
    assert decided["scope_digest"] is None


# -- store: single approval, reuse, scope binding --------------------------------------

def test_same_scope_is_reused_for_retry_and_recovery_without_a_new_gate(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    approval = _approve(store, work_id)
    again = store.request_approval(work_id, kind="owner_scope", summary="retry",
                                   requested_by="agent:worker", scope=dict(SCOPE))
    assert again["approval_id"] == approval["approval_id"]
    assert again["reused"] is True
    assert store.approvals_for(work_id, pending_only=True) == []
    # A restarted process (new connection on the same file) sees the same PASS.
    reopened = _store(tmp_path)
    verdict = reopened.authorize(work_id, kind="owner_scope", scope=SCOPE)
    assert verdict["verdict"] == "PASS"
    assert verdict["approval_id"] == approval["approval_id"]


def test_constraint_key_order_does_not_change_the_scope(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    _approve(store, work_id)
    reordered = {"constraints": {"root": False, "merge": False, "deploy": False},
                 "target": SCOPE["target"], "action": SCOPE["action"]}
    assert store.authorize(work_id, kind="owner_scope", scope=reordered)["verdict"] == "PASS"


def test_changed_or_escalated_scope_fails_closed(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    _approve(store, work_id)
    verdict = store.authorize(work_id, kind="owner_scope", scope=WIDER)
    assert verdict == {**verdict, "verdict": "FAIL", "code": "SCOPE_NOT_APPROVED"}
    other_target = dict(SCOPE, target="repo:projectflow@main")
    assert store.authorize(work_id, kind="owner_scope",
                           scope=other_target)["code"] == "SCOPE_NOT_APPROVED"


def test_no_approval_and_pending_approval_are_distinct(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    assert store.authorize(work_id, kind="owner_scope",
                           scope=SCOPE)["code"] == "APPROVAL_REQUIRED"
    store.request_approval(work_id, kind="owner_scope", summary="s",
                           requested_by="agent:worker", scope=SCOPE)
    held = store.authorize(work_id, kind="owner_scope", scope=SCOPE)
    assert (held["verdict"], held["code"]) == ("HOLD", "APPROVAL_PENDING")


def test_expired_approval_fails_closed(tmp_path, monkeypatch):
    store = _store(tmp_path)
    work_id = _run(store)
    approval = _approve(store, work_id, expires_in_seconds=60)
    assert approval["expires_at"]
    later = datetime.now(timezone.utc) + timedelta(seconds=61)
    monkeypatch.setattr(ws, "_utcnow", lambda: later)
    assert store.authorize(work_id, kind="owner_scope",
                           scope=SCOPE)["code"] == "APPROVAL_EXPIRED"
    # Asking again after expiry opens a NEW gate; nothing is silently renewed.
    fresh = store.request_approval(work_id, kind="owner_scope", summary="s",
                                   requested_by="agent:worker", scope=SCOPE)
    assert fresh["approval_id"] != approval["approval_id"]
    assert fresh["decision"] == ws.APPROVAL_PENDING


def test_bad_expiry_is_refused(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by="agent:worker", scope=SCOPE)
    for bad in (0, -5, "soon"):
        with pytest.raises(ws.ApprovalRefused):
            store.decide_approval(gate["approval_id"], decision="APPROVED",
                                  decided_by="x", verified_identity=OWNER, owner_identities=(OWNER,),
                                  expires_in_seconds=bad)


def test_revocation_is_owner_only_and_final(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    approval = _approve(store, work_id)
    with pytest.raises(ws.ApprovalRefused) as refused:
        store.revoke_approval(approval["approval_id"], verified_identity=None)
    assert refused.value.code == "OWNER_IDENTITY_UNVERIFIED"
    revoked = store.revoke_approval(approval["approval_id"], verified_identity=OWNER, owner_identities=(OWNER,),
                                    note="stop")
    assert revoked["revoked_by"] == OWNER
    assert store.authorize(work_id, kind="owner_scope",
                           scope=SCOPE)["code"] == "APPROVAL_REVOKED"
    with pytest.raises(ws.ApprovalRefused):
        store.revoke_approval(approval["approval_id"], verified_identity=OWNER, owner_identities=(OWNER,))
    # A revoked approval is not reused by a retry: a new gate is opened.
    fresh = store.request_approval(work_id, kind="owner_scope", summary="s",
                                   requested_by="agent:worker", scope=SCOPE)
    assert fresh["approval_id"] != approval["approval_id"]


def test_rejected_scope_fails_closed(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by="agent:worker", scope=SCOPE)
    store.decide_approval(gate["approval_id"], decision="REJECTED", decided_by="x",
                          verified_identity=OWNER, owner_identities=(OWNER,))
    assert store.authorize(work_id, kind="owner_scope",
                           scope=SCOPE)["code"] == "APPROVAL_REJECTED"


def test_malformed_scope_is_refused(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    for bad in ({}, {"action": "x"}, {"action": "", "target": "t"},
                {"action": "a", "target": "t", "extra": 1},
                {"action": "a", "target": "t", "constraints": "not-a-dict"}):
        with pytest.raises(ws.ApprovalRefused) as refused:
            store.request_approval(work_id, kind="owner_scope", summary="s",
                                   requested_by="agent:worker", scope=bad)
        assert refused.value.code == "SCOPE_INVALID"


# -- store: concurrency, immutability, audit -----------------------------------------

def test_duplicate_concurrent_requests_open_exactly_one_gate(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    results, errors = [], []
    barrier = threading.Barrier(8)

    def ask():
        try:
            mine = _store(tmp_path)  # separate connection, like two server surfaces
            barrier.wait()
            results.append(mine.request_approval(
                work_id, kind="owner_scope", summary="s",
                requested_by="agent:worker", scope=SCOPE)["approval_id"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(set(results)) == 1
    assert len(store.approvals_for(work_id)) == 1


def test_concurrent_decisions_have_one_winner(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by="agent:worker", scope=SCOPE)
    other = _store(tmp_path)
    store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                          verified_identity=OWNER, owner_identities=(OWNER,))
    with pytest.raises(ws.ApprovalRefused):
        other.decide_approval(gate["approval_id"], decision="REJECTED", decided_by="x",
                              verified_identity=OWNER, owner_identities=(OWNER,))
    assert store.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "PASS"


def test_scope_and_final_decision_are_immutable_in_the_database(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    approval = _approve(store, work_id)
    raw = sqlite3.connect(str(tmp_path / "work.db"))
    for sql in ("UPDATE work_approvals SET scope_digest = 'sha256:forged'",
                "UPDATE work_approvals SET scope_json = '{}'",
                "UPDATE work_approvals SET decision = 'PENDING'",
                "UPDATE work_approvals SET decided_by = 'someone-else'",
                "UPDATE work_approvals SET expires_at = '9999-01-01T00:00:00+00:00'"):
        with pytest.raises(sqlite3.IntegrityError):
            with raw:
                raw.execute(sql)
    assert store.approvals_for(work_id)[0]["decided_by"] == approval["decided_by"]


def test_every_gate_check_is_audited_with_secrets_redacted(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    secret_scope = {"action": "dev_implement", "target": "repo:x",
                    "constraints": {"note": "api_key=sk-live-SUPERSECRET123456789"}}
    gate = store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by="agent:worker", scope=secret_scope)
    assert "SUPERSECRET" not in (gate["scope_json"] or "")
    store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                          verified_identity=OWNER, owner_identities=(OWNER,))
    store.authorize(work_id, kind="owner_scope", scope=secret_scope)
    store.authorize(work_id, kind="owner_scope", scope=SCOPE)
    events = [e for e in reversed(store.events_for(work_id)) if e["kind"] == "approval_checked"]
    assert [e["summary"].split(":")[0] for e in events] == ["PASS", "FAIL"]
    assert gate["approval_id"] in events[0]["detail"]
    assert all("SUPERSECRET" not in json.dumps(e) for e in store.events_for(work_id))


# -- service: run state ---------------------------------------------------------------

def test_reused_approval_does_not_park_the_run_waiting(tmp_path):
    service = WorkService(_store(tmp_path))
    run = service.store.create_run(title="T", goal="G", created_by="agent:worker")
    service.store.transition_run(run.work_id, ws.READY, actor="t")
    service.store.transition_run(run.work_id, ws.RUNNING, actor="t")
    first = service.request_approval(run.work_id, kind="owner_scope", summary="s",
                                     requested_by="agent:worker", scope=SCOPE)
    assert service.store.get_run(run.work_id).state == ws.WAITING_APPROVAL
    service.decide_approval(first["approval"]["approval_id"], decision="APPROVED",
                            decided_by="x", verified_identity=OWNER, owner_identities=(OWNER,))
    assert service.store.get_run(run.work_id).state == ws.RUNNING
    again = service.request_approval(run.work_id, kind="owner_scope", summary="retry",
                                     requested_by="agent:worker", scope=SCOPE)
    assert again["reused"] is True
    assert service.store.get_run(run.work_id).state == ws.RUNNING


# -- Owner Web and MCP: same server-side enforcement ----------------------------------

def _config(**dashboard):
    return AppConfig(PermissionsConfig(True, True), ("test-*",), 50, 20,
                     InputPolicyConfig(allowed_session_patterns=("test-*",)),
                     dashboard=DashboardConfig(**dashboard))


def _wired(tmp_path, monkeypatch, *, access=True):
    monkeypatch.setenv("TERMINAL_MCP_WORK_DB", str(tmp_path / "work.db"))
    queue = QueueService(QueueStore(tmp_path / "queue.db"))
    config = (_config(cloudflare_access_team_domain="team.example",
                      cloudflare_access_audience="aud",
                      approval_owner_emails=(OWNER,)) if access
              else _config(approval_owner_emails=(OWNER,)))
    service = TerminalService(config)
    server = build_mcp(service, queue=queue)
    register_dashboard(server, service, queue=queue)
    monkeypatch.setattr(dashboard_module, "verify_access_assertion",
                        lambda token, **_: AccessIdentity(email=OWNER, subject="sub-1", raw_claims={})
                        if token == "good" else None)
    client = TestClient(server.streamable_http_app(),
                        headers={"Origin": "http://testserver",
                                 "Cf-Access-Jwt-Assertion": "good"})
    return client, server


def _tool(server, name):
    return server._tool_manager._tools[name].fn


def _mcp_run(server):
    created = _tool(server, "work_create")(
        title="T", goal="G", lane="test-lane-work",
        tasks_json=json.dumps([{"title": "a", "prompt": "do a"}]))
    return created["work"]["work_id"]


def test_owner_web_approves_and_mcp_dispatch_reuses_it(tmp_path, monkeypatch):
    client, server = _wired(tmp_path, monkeypatch)
    work_id = _mcp_run(server)
    gate = _tool(server, "work_request_approval")(
        work_id, "owner_scope", "DEV only", "chatgpt:mcp", scope_json=json.dumps(SCOPE))
    approval_id = gate["approval"]["approval_id"]
    assert _tool(server, "work_authorize")(
        work_id, "owner_scope", json.dumps(SCOPE))["verdict"] == "HOLD"

    # MCP has no server-verified owner identity: it may not decide a scoped gate.
    mcp_try = _tool(server, "work_approve")(approval_id, OWNER)
    assert mcp_try["error"] == "APPROVAL_REFUSED"
    assert mcp_try["code"] == "OWNER_IDENTITY_UNVERIFIED"

    response = client.post("/dashboard/api/work/approve",
                           json={"approval_id": approval_id, "decision": "APPROVED",
                                 "expires_in_seconds": 3600})
    assert response.status_code == 200, response.text
    assert response.json()["approval"]["decided_by"] == OWNER

    for _attempt in range(3):  # retry/recovery: same scope, never a second ask
        again = _tool(server, "work_request_approval")(
            work_id, "owner_scope", "retry", "chatgpt:mcp", scope_json=json.dumps(SCOPE))
        assert again["approval"]["approval_id"] == approval_id
        assert again["reused"] is True
    passed = _tool(server, "work_authorize")(work_id, "owner_scope", json.dumps(SCOPE))
    assert (passed["verdict"], passed["approval_id"]) == ("PASS", approval_id)
    escalated = _tool(server, "work_authorize")(work_id, "owner_scope", json.dumps(WIDER))
    assert (escalated["verdict"], escalated["code"]) == ("FAIL", "SCOPE_NOT_APPROVED")

    revoked = client.post("/dashboard/api/work/revoke",
                          json={"approval_id": approval_id, "note": "stop"})
    assert revoked.status_code == 200, revoked.text
    assert _tool(server, "work_authorize")(
        work_id, "owner_scope", json.dumps(SCOPE))["code"] == "APPROVAL_REVOKED"


def test_owner_web_without_verified_identity_fails_closed(tmp_path, monkeypatch):
    client, server = _wired(tmp_path, monkeypatch, access=False)
    work_id = _mcp_run(server)
    gate = _tool(server, "work_request_approval")(
        work_id, "owner_scope", "DEV only", "chatgpt:mcp", scope_json=json.dumps(SCOPE))
    response = client.post("/dashboard/api/work/approve",
                           json={"approval_id": gate["approval"]["approval_id"],
                                 "decision": "APPROVED"})
    assert response.status_code == 400
    assert response.json()["code"] == "OWNER_IDENTITY_UNVERIFIED"
    revoke = client.post("/dashboard/api/work/revoke",
                         json={"approval_id": gate["approval"]["approval_id"]})
    assert revoke.status_code == 400


def test_revoke_route_sits_behind_the_mutation_guard(tmp_path, monkeypatch):
    _client, server = _wired(tmp_path, monkeypatch)
    no_origin = TestClient(server.streamable_http_app())
    assert no_origin.post("/dashboard/api/work/revoke", json={}).status_code == 403


def test_mcp_malformed_scope_json_is_an_error_not_a_crash(tmp_path, monkeypatch):
    _client, server = _wired(tmp_path, monkeypatch)
    work_id = _mcp_run(server)
    bad = _tool(server, "work_request_approval")(
        work_id, "owner_scope", "s", "chatgpt:mcp", scope_json="{nope")
    assert bad["error"] == "SCOPE_INVALID"
    assert _tool(server, "work_authorize")(work_id, "owner_scope", "{nope")["code"] == "SCOPE_INVALID"
