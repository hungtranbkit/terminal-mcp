"""PR #177 review closure (Codex review of aef630e5): P1-01..P1-04, P2-01.

P1-01  A verified Cloudflare Access identity is not the same as the owner.
       A scoped decision or revocation needs the verified identity AND a
       configured owner set (dashboard.approval_owner_emails). Unconfigured
       fails closed; an authenticated non-owner is denied.
P1-02  The database keeps approval INTEGRITY: rows are born PENDING, the only
       transitions are PENDING->APPROVED/REJECTED (named, non-self decider)
       and APPROVED->revoked (scoped, named revoker); scope, final and revoke
       metadata are immutable; rows are never deleted. A SQLite trigger cannot
       AUTHENTICATE a raw writer, so a shape-valid forged UPDATE is caught one
       layer up instead: authorize() only honours a decision that carries its
       atomic approval_decided audit event (DECISION_UNAUDITED otherwise).
P1-03  work_task_id must belong to work_id on request and on authorize.
P1-04  Legacy unscoped approvals stay readable and keep their workflow effect,
       but never grant authority: authorize() ignores them and their
       unverified decider is labelled as such.
P2-01  Approval state and its audit event commit in one transaction.
"""
from __future__ import annotations

import json
import sqlite3
import threading

import pytest
from starlette.testclient import TestClient

from terminal_mcp import dashboard as dashboard_module
from terminal_mcp import work_store as ws
from terminal_mcp.cf_access import AccessIdentity
from terminal_mcp.config import (AppConfig, DashboardConfig, InputPolicyConfig,
                                 PermissionsConfig, _load_dashboard_config)
from terminal_mcp.core import TerminalService
from terminal_mcp.dashboard import register_dashboard
from terminal_mcp.mcp_app import build_mcp
from terminal_mcp.queue_service import QueueService
from terminal_mcp.queue_store import QueueStore
from terminal_mcp.work_service import WorkService
from terminal_mcp.work_store import WorkStore

OWNER = "owner@example.test"
OWNERS = (OWNER,)
SCOPE = {"action": "dev_implement", "target": "repo:terminal-mcp@branch:feat-x",
         "constraints": {"deploy": False}}


def _store(tmp_path, name="work.db"):
    return WorkStore(tmp_path / name)


def _run(store):
    return store.create_run(title="T", goal="G", created_by="agent:worker").work_id


def _gate(store, work_id, **kw):
    return store.request_approval(work_id, kind="owner_scope", summary="s",
                                  requested_by="agent:worker", scope=SCOPE, **kw)


def _approve(store, work_id, **kw):
    gate = _gate(store, work_id, **kw)
    return store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                                 verified_identity=OWNER, owner_identities=OWNERS)


def _raw(tmp_path, name="work.db"):
    return sqlite3.connect(str(tmp_path / name))


def _refuses(raw, sql, args=()):
    with pytest.raises(sqlite3.IntegrityError):
        with raw:
            raw.execute(sql, args)


# -- P1-01: owner policy, not just authentication -------------------------------------

def test_p101_store_scoped_decision_needs_a_configured_owner_policy(tmp_path):
    store = _store(tmp_path)
    gate = _gate(store, _run(store))
    with pytest.raises(ws.ApprovalRefused) as unconfigured:
        store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                              verified_identity=OWNER)
    assert unconfigured.value.code == "OWNER_POLICY_UNCONFIGURED"
    with pytest.raises(ws.ApprovalRefused) as stranger:
        store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                              verified_identity="member@example.test",
                              owner_identities=OWNERS)
    assert stranger.value.code == "OWNER_NOT_AUTHORIZED"
    assert store.approvals_for(gate["work_id"])[0]["decision"] == ws.APPROVAL_PENDING
    # Owner match is case-insensitive on the email, the recorded decider is
    # the verified identity.
    decided = store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                                    verified_identity="Owner@Example.Test",
                                    owner_identities=OWNERS)
    assert decided["decided_by"] == "Owner@Example.Test"


def test_p101_store_revoke_needs_the_owner_policy_too(tmp_path):
    store = _store(tmp_path)
    approval = _approve(store, _run(store))
    with pytest.raises(ws.ApprovalRefused) as unconfigured:
        store.revoke_approval(approval["approval_id"], verified_identity=OWNER)
    assert unconfigured.value.code == "OWNER_POLICY_UNCONFIGURED"
    with pytest.raises(ws.ApprovalRefused) as stranger:
        store.revoke_approval(approval["approval_id"], verified_identity="member@example.test",
                              owner_identities=OWNERS)
    assert stranger.value.code == "OWNER_NOT_AUTHORIZED"
    assert store.revoke_approval(approval["approval_id"], verified_identity=OWNER,
                                 owner_identities=OWNERS)["revoked_by"] == OWNER


def test_p101_config_owner_emails_parse_and_reject_bad_values():
    assert DashboardConfig().approval_owner_emails == ()
    cfg = _load_dashboard_config({"approval_owner_emails": [" Owner@Example.Test "]})
    assert cfg.approval_owner_emails == ("owner@example.test",)
    for bad in ("owner@example.test", [""], [1], [None]):
        with pytest.raises(ValueError):
            _load_dashboard_config({"approval_owner_emails": bad})


def _config(**dashboard):
    return AppConfig(PermissionsConfig(True, True), ("test-*",), 50, 20,
                     InputPolicyConfig(allowed_session_patterns=("test-*",)),
                     dashboard=DashboardConfig(**dashboard))


def _wired(tmp_path, monkeypatch, *, email, owners=OWNERS):
    monkeypatch.setenv("TERMINAL_MCP_WORK_DB", str(tmp_path / "work.db"))
    queue = QueueService(QueueStore(tmp_path / "queue.db"))
    service = TerminalService(_config(cloudflare_access_team_domain="team.example",
                                      cloudflare_access_audience="aud",
                                      approval_owner_emails=owners))
    server = build_mcp(service, queue=queue)
    register_dashboard(server, service, queue=queue)
    monkeypatch.setattr(dashboard_module, "verify_access_assertion",
                        lambda token, **_: AccessIdentity(email=email, subject="sub",
                                                          raw_claims={})
                        if token == "good" else None)
    client = TestClient(server.streamable_http_app(),
                        headers={"Origin": "http://testserver",
                                 "Cf-Access-Jwt-Assertion": "good"})
    return client, server


def _tool(server, name):
    return server._tool_manager._tools[name].fn


def _mcp_gate(server):
    work_id = _tool(server, "work_create")(
        title="T", goal="G", lane="test-lane-work",
        tasks_json=json.dumps([{"title": "a", "prompt": "do a"}]))["work"]["work_id"]
    gate = _tool(server, "work_request_approval")(
        work_id, "owner_scope", "DEV only", "chatgpt:mcp", scope_json=json.dumps(SCOPE))
    return work_id, gate["approval"]["approval_id"]


def test_p101_web_authenticated_non_owner_is_denied_approve_and_revoke(tmp_path, monkeypatch):
    client, server = _wired(tmp_path, monkeypatch, email="member@example.test")
    work_id, approval_id = _mcp_gate(server)
    response = client.post("/dashboard/api/work/approve",
                           json={"approval_id": approval_id, "decision": "APPROVED"})
    assert response.status_code == 400
    assert response.json()["code"] == "OWNER_NOT_AUTHORIZED"
    # The owner approves out of band (store, owner policy) -- the member still
    # cannot revoke it.
    WorkStore(tmp_path / "work.db").decide_approval(
        approval_id, decision="APPROVED", decided_by="x", verified_identity=OWNER,
        owner_identities=OWNERS)
    revoke = client.post("/dashboard/api/work/revoke", json={"approval_id": approval_id})
    assert revoke.status_code == 400
    assert revoke.json()["code"] == "OWNER_NOT_AUTHORIZED"
    assert _tool(server, "work_authorize")(
        work_id, "owner_scope", json.dumps(SCOPE))["verdict"] == "PASS"


def test_p101_web_without_owner_policy_fails_closed(tmp_path, monkeypatch):
    client, server = _wired(tmp_path, monkeypatch, email=OWNER, owners=())
    _work_id, approval_id = _mcp_gate(server)
    response = client.post("/dashboard/api/work/approve",
                           json={"approval_id": approval_id, "decision": "APPROVED"})
    assert response.status_code == 400
    assert response.json()["code"] == "OWNER_POLICY_UNCONFIGURED"


def test_p101_web_configured_owner_approves_and_revokes(tmp_path, monkeypatch):
    client, server = _wired(tmp_path, monkeypatch, email=OWNER)
    work_id, approval_id = _mcp_gate(server)
    ok = client.post("/dashboard/api/work/approve",
                     json={"approval_id": approval_id, "decision": "APPROVED"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["approval"]["decided_by"] == OWNER
    assert _tool(server, "work_authorize")(
        work_id, "owner_scope", json.dumps(SCOPE))["verdict"] == "PASS"
    revoked = client.post("/dashboard/api/work/revoke", json={"approval_id": approval_id})
    assert revoked.status_code == 200, revoked.text
    assert _tool(server, "work_authorize")(
        work_id, "owner_scope", json.dumps(SCOPE))["code"] == "APPROVAL_REVOKED"


# -- P1-02: database integrity of the approval record --------------------------------

def test_p102_rows_are_born_pending(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    raw = _raw(tmp_path)
    for decision, decided_by in (("APPROVED", "forged"), ("REJECTED", "forged"),
                                 ("BOGUS", None)):
        _refuses(raw, "INSERT INTO work_approvals (approval_id, work_id, kind, summary, "
                      "requested_by, requested_at, decision, decided_by, decided_at, "
                      "scope_digest) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (f"appr_{decision}", work_id, "owner_scope", "s", "a", "t", decision,
                  decided_by, "t", "sha256:x"))
    _refuses(raw, "INSERT INTO work_approvals (approval_id, work_id, kind, summary, "
                  "requested_by, requested_at, revoked_at, revoked_by) "
                  "VALUES ('appr_r', ?, 'k', 's', 'a', 't', 't', 'x')", (work_id,))


def test_p102_pending_metadata_is_immutable(tmp_path):
    store = _store(tmp_path)
    _gate(store, _run(store))
    raw = _raw(tmp_path)
    for sql in ("UPDATE work_approvals SET summary = 'changed'",
                "UPDATE work_approvals SET detail = 'changed'",
                "UPDATE work_approvals SET decided_by = 'pre-filled'",
                "UPDATE work_approvals SET decision_note = 'pre-filled'",
                "UPDATE work_approvals SET expires_at = '9999-01-01T00:00:00+00:00'",
                "UPDATE work_approvals SET revoked_at = 't', revoked_by = 'x'"):
        _refuses(raw, sql)


def test_p102_malformed_or_forged_transitions_are_refused(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    scoped = _gate(store, work_id)
    legacy = store.request_approval(work_id, kind="legacy", summary="s", requested_by="a")
    raw = _raw(tmp_path)
    sid, lid = scoped["approval_id"], legacy["approval_id"]
    _refuses(raw, "UPDATE work_approvals SET decision='BOGUS', decided_by='x', "
                  "decided_at='t' WHERE approval_id=?", (sid,))
    _refuses(raw, "UPDATE work_approvals SET decision='APPROVED' WHERE approval_id=?", (sid,))
    _refuses(raw, "UPDATE work_approvals SET decision='APPROVED', decided_by='  ', "
                  "decided_at='t' WHERE approval_id=?", (sid,))
    _refuses(raw, "UPDATE work_approvals SET decision='APPROVED', decided_by='agent:worker', "
                  "decided_at='t' WHERE approval_id=?", (sid,))
    _refuses(raw, "UPDATE work_approvals SET decision='APPROVED', decided_by='x', "
                  "decided_at='t', expires_at='9999' WHERE approval_id=?", (lid,))
    _refuses(raw, "UPDATE work_approvals SET decision='REJECTED', decided_by='x', "
                  "decided_at='t', expires_at='9999' WHERE approval_id=?", (sid,))
    # Revocation only of an APPROVED scoped row, by a named revoker.
    store.decide_approval(sid, decision="REJECTED", decided_by="x", verified_identity=OWNER,
                          owner_identities=OWNERS)
    _refuses(raw, "UPDATE work_approvals SET revoked_at='t', revoked_by='x' "
                  "WHERE approval_id=?", (sid,))
    approved = _approve(store, work_id)
    _refuses(raw, "UPDATE work_approvals SET revoked_at='t' WHERE approval_id=?",
             (approved["approval_id"],))
    _refuses(raw, "UPDATE work_approvals SET revoked_at='t', revoked_by='' "
                  "WHERE approval_id=?", (approved["approval_id"],))


def test_p102_approvals_are_never_deleted(tmp_path):
    store = _store(tmp_path)
    work_id = _run(store)
    _approve(store, work_id)
    store.request_approval(work_id, kind="legacy", summary="s", requested_by="a")
    raw = _raw(tmp_path)
    raw.execute("PRAGMA foreign_keys=ON")
    _refuses(raw, "DELETE FROM work_approvals")
    _refuses(raw, "DELETE FROM work_runs WHERE work_id = ?", (work_id,))  # via cascade
    assert len(store.approvals_for(work_id)) == 2


def test_p102_shape_valid_forged_update_grants_no_authority(tmp_path):
    """The reviewer's exact forgery. The trigger cannot know who ran it; the
    decision has no atomic audit event, so authorize() refuses it."""
    store = _store(tmp_path)
    work_id = _run(store)
    _gate(store, work_id)
    raw = _raw(tmp_path)
    with raw:
        raw.execute("UPDATE work_approvals SET decision='APPROVED', decided_by='forged', "
                    "decided_at='2026-12-09T00:00:00+00:00' WHERE decision='PENDING'")
    verdict = store.authorize(work_id, kind="owner_scope", scope=SCOPE)
    assert (verdict["verdict"], verdict["code"]) == ("FAIL", "DECISION_UNAUDITED")
    again = store.request_approval(work_id, kind="owner_scope", summary="retry",
                                   requested_by="agent:worker", scope=SCOPE)
    assert not again.get("reused")


def test_p102_v3_database_migrates_with_rows_and_history_intact(tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "WORK_MIGRATIONS", ws.WORK_MIGRATIONS[:3])
    old = WorkStore(tmp_path / "work.db")
    work_id = _run(old)
    legacy = old.request_approval(work_id, kind="legacy", summary="s", requested_by="a")
    old.decide_approval(legacy["approval_id"], decision="APPROVED", decided_by="human:hung")
    pending = old.request_approval(work_id, kind="owner_scope", summary="s",
                                   requested_by="agent:worker", scope=SCOPE)
    events_before = len(old.events_for(work_id))
    old.close()
    monkeypatch.undo()

    store = WorkStore(tmp_path / "work.db")
    raw = _raw(tmp_path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == len(ws.WORK_MIGRATIONS)
    rows = {r["approval_id"]: r for r in store.approvals_for(work_id)}
    assert rows[legacy["approval_id"]]["decided_by"] == "human:hung"  # no backfill
    assert rows[legacy["approval_id"]]["scope_digest"] is None
    assert len(store.events_for(work_id)) == events_before
    _refuses(raw, "DELETE FROM work_approvals")
    store.decide_approval(pending["approval_id"], decision="APPROVED", decided_by="x",
                          verified_identity=OWNER, owner_identities=OWNERS)
    assert store.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "PASS"


# -- P1-03: a task belongs to exactly one run ----------------------------------------

def test_p103_request_with_a_task_of_another_run_is_refused(tmp_path):
    store = _store(tmp_path)
    w1, w2 = _run(store), _run(store)
    foreign = store.add_task(w2, title="t")["work_task_id"]
    with pytest.raises(ws.ApprovalRefused) as cross:
        _gate(store, w1, work_task_id=foreign)
    assert cross.value.code == "TASK_NOT_IN_RUN"
    with pytest.raises(ws.ApprovalRefused) as cross_legacy:
        store.request_approval(w1, kind="legacy", summary="s", requested_by="a",
                               work_task_id=foreign)
    assert cross_legacy.value.code == "TASK_NOT_IN_RUN"
    with pytest.raises(ws.ApprovalRefused) as missing:
        _gate(store, w1, work_task_id="wtask_missing")
    assert missing.value.code == "UNKNOWN_TASK"
    assert store.approvals_for(w1) == []
    own = store.add_task(w1, title="t")["work_task_id"]
    assert _gate(store, w1, work_task_id=own)["work_task_id"] == own


def test_p103_authorize_with_a_foreign_or_missing_task_fails_closed(tmp_path):
    store = _store(tmp_path)
    w1, w2 = _run(store), _run(store)
    own = store.add_task(w1, title="t")["work_task_id"]
    foreign = store.add_task(w2, title="t")["work_task_id"]
    _approve(store, w1, work_task_id=own)
    assert store.authorize(w1, kind="owner_scope", scope=SCOPE,
                           work_task_id=own)["verdict"] == "PASS"
    cross = store.authorize(w1, kind="owner_scope", scope=SCOPE, work_task_id=foreign)
    assert (cross["verdict"], cross["code"]) == ("FAIL", "TASK_NOT_IN_RUN")
    missing = store.authorize(w1, kind="owner_scope", scope=SCOPE, work_task_id="nope")
    assert (missing["verdict"], missing["code"]) == ("FAIL", "UNKNOWN_TASK")


def test_p103_storage_refuses_a_cross_run_task_binding(tmp_path):
    store = _store(tmp_path)
    w1, w2 = _run(store), _run(store)
    foreign = store.add_task(w2, title="t")["work_task_id"]
    _refuses(_raw(tmp_path),
             "INSERT INTO work_approvals (approval_id, work_id, work_task_id, kind, summary, "
             "requested_by, requested_at) VALUES ('appr_x', ?, ?, 'k', 's', 'a', 't')",
             (w1, foreign))


def test_p103_service_and_mcp_report_the_cross_run_error(tmp_path):
    service = WorkService(_store(tmp_path))
    w1, w2 = _run(service.store), _run(service.store)
    foreign = service.store.add_task(w2, title="t")["work_task_id"]
    result = service.request_approval(w1, kind="k", summary="s", requested_by="a",
                                      work_task_id=foreign, scope=SCOPE)
    assert result["error"] == "TASK_NOT_IN_RUN"


# -- P1-04: legacy unscoped approvals never grant authority --------------------------

def test_p104_mcp_legacy_approval_is_workflow_only(tmp_path, monkeypatch):
    _client, server = _wired(tmp_path, monkeypatch, email=OWNER)
    work_id = _tool(server, "work_create")(
        title="T", goal="G", lane="test-lane-work",
        tasks_json=json.dumps([{"title": "a", "prompt": "do a"}]))["work"]["work_id"]
    gate = _tool(server, "work_request_approval")(
        work_id, "owner_scope", "legacy", "chatgpt:mcp")
    # Owner Decision A (G3): a pending gate holds the lane, so an unverified
    # MCP APPROVED of it is refused (audited) instead of unblocking the run...
    refused = _tool(server, "work_approve")(gate["approval"]["approval_id"], "anyone:claims")
    assert refused["code"] == "OWNER_AUTHORITY_REQUIRED"
    store = WorkStore(tmp_path / "work.db")
    assert any(e["kind"] == "approval_release_refused" for e in store.events_for(work_id))
    # ...and even the verified owner's legacy APPROVED moves only the workflow...
    decided = WorkService(store).decide_approval(
        gate["approval"]["approval_id"], decision="APPROVED", decided_by="x",
        verified_identity=OWNER, owner_identities=OWNERS)
    assert decided["approval"]["decision"] == "APPROVED"
    assert decided["authority"] == "LEGACY_WORKFLOW"
    # ...but grants no authority for any scope of the same kind.
    verdict = _tool(server, "work_authorize")(work_id, "owner_scope", json.dumps(SCOPE))
    assert (verdict["verdict"], verdict["code"]) == ("FAIL", "APPROVAL_REQUIRED")
    scoped = _tool(server, "work_request_approval")(
        work_id, "owner_scope", "now scoped", "chatgpt:mcp", scope_json=json.dumps(SCOPE))
    assert scoped["approval"]["decision"] == "PENDING" and scoped["reused"] is False
    decided_event = next(e for e in store.events_for(work_id)
                         if e["kind"] == "approval_decided")
    assert (decided_event["detail"] or "").split(" ")[1] == ws.LEGACY_OWNER_TOKEN


def test_p104_verified_owner_on_a_legacy_gate_is_not_labelled_unverified(tmp_path):
    service = WorkService(_store(tmp_path))
    work_id = _run(service.store)
    gate = service.request_approval(work_id, kind="k", summary="s", requested_by="a")
    decided = service.decide_approval(gate["approval"]["approval_id"], decision="APPROVED",
                                      decided_by="x", verified_identity=OWNER,
                                      owner_identities=OWNERS)
    assert decided["authority"] == "LEGACY_WORKFLOW"
    assert decided["approval"]["decided_by"] == OWNER


# -- P2-01: state and audit event commit together ------------------------------------

class _Boom(RuntimeError):
    pass


def _fail_event(monkeypatch, kind):
    original_insert = getattr(WorkStore, "_insert_event", None)
    original_record = WorkStore.record_event

    def failing_insert(self, *args, **kwargs):
        if kwargs.get("kind") == kind:
            raise _Boom(kind)
        return original_insert(self, *args, **kwargs)

    def failing_record(self, *args, **kwargs):
        if kwargs.get("kind") == kind:
            raise _Boom(kind)
        return original_record(self, *args, **kwargs)

    if original_insert is not None:
        monkeypatch.setattr(WorkStore, "_insert_event", failing_insert)
    monkeypatch.setattr(WorkStore, "record_event", failing_record)


def _events(store, work_id, kind):
    return [e for e in store.events_for(work_id) if e["kind"] == kind]


def test_p201_create_rolls_back_when_its_event_fails(tmp_path, monkeypatch):
    store = _store(tmp_path)
    work_id = _run(store)
    _fail_event(monkeypatch, "approval_requested")
    with pytest.raises(_Boom):
        _gate(store, work_id)
    with pytest.raises(_Boom):
        store.request_approval(work_id, kind="legacy", summary="s", requested_by="a")
    assert store.approvals_for(work_id) == []
    monkeypatch.undo()
    gate = _gate(store, work_id)
    assert _gate(store, work_id)["approval_id"] == gate["approval_id"]  # dedup intact
    assert len(_events(store, work_id, "approval_requested")) == 1


def test_p201_decide_rolls_back_when_its_event_fails(tmp_path, monkeypatch):
    store = _store(tmp_path)
    work_id = _run(store)
    gate = _gate(store, work_id)
    _fail_event(monkeypatch, "approval_decided")
    with pytest.raises(_Boom):
        store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                              verified_identity=OWNER, owner_identities=OWNERS)
    assert store.approvals_for(work_id)[0]["decision"] == ws.APPROVAL_PENDING
    assert _events(store, work_id, "approval_decided") == []
    monkeypatch.undo()
    store.decide_approval(gate["approval_id"], decision="APPROVED", decided_by="x",
                          verified_identity=OWNER, owner_identities=OWNERS)
    assert store.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "PASS"


def test_p201_revoke_rolls_back_when_its_event_fails(tmp_path, monkeypatch):
    store = _store(tmp_path)
    work_id = _run(store)
    approval = _approve(store, work_id)
    _fail_event(monkeypatch, "approval_revoked")
    with pytest.raises(_Boom):
        store.revoke_approval(approval["approval_id"], verified_identity=OWNER,
                              owner_identities=OWNERS)
    assert store.approvals_for(work_id)[0]["revoked_at"] is None
    assert _events(store, work_id, "approval_revoked") == []
    assert store.authorize(work_id, kind="owner_scope", scope=SCOPE)["verdict"] == "PASS"


def test_p201_refused_state_change_writes_no_event(tmp_path):
    """The other direction: a state change that loses (dedup, CAS, revoke race)
    leaves no orphan audit event."""
    store = _store(tmp_path)
    work_id = _run(store)
    stores = [_store(tmp_path) for _ in range(8)]
    barrier = threading.Barrier(len(stores))
    results: list = []

    def ask(s):
        barrier.wait()
        results.append(_gate(s, work_id)["approval_id"])

    threads = [threading.Thread(target=ask, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(results)) == 1
    assert len(_events(store, work_id, "approval_requested")) == 1
    approval_id = results[0]
    store.decide_approval(approval_id, decision="APPROVED", decided_by="x",
                          verified_identity=OWNER, owner_identities=OWNERS)
    with pytest.raises(ws.ApprovalRefused):
        stores[0].decide_approval(approval_id, decision="REJECTED", decided_by="x",
                                  verified_identity=OWNER, owner_identities=OWNERS)
    assert len(_events(store, work_id, "approval_decided")) == 1
    store.revoke_approval(approval_id, verified_identity=OWNER, owner_identities=OWNERS)
    with pytest.raises(ws.ApprovalRefused):
        stores[1].revoke_approval(approval_id, verified_identity=OWNER,
                                  owner_identities=OWNERS)
    assert len(_events(store, work_id, "approval_revoked")) == 1
