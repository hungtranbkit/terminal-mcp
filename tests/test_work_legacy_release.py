"""PR #177 re-review P1-04: a legacy (unscoped) approval must never by itself
release protected work into dispatch.

The trusted signal of "protected" is the run being PARKED in
WAITING_APPROVAL by a gate -- the coordinator never enables a parked run's
lane. The gate `kind` is a caller-chosen string, so it is NOT used to decide
anything is safe (a caller could name any kind). Releasing a parked run needs
owner authority: a scoped approval (owner-verified by the store) or a legacy
decision by a verified identity that the server's owner policy
(dashboard.approval_owner_emails) accepts. Anything else fails closed: the
gate stays PENDING for the owner, and the lane stays off.

Every test drives the real WorkCoordinatorLoop over a disposable queue; the
only "dispatch" is the queue's own auto-dispatch flag, spied, never a send.
"""
from __future__ import annotations

import json

import pytest

from terminal_mcp import work_store as ws
from terminal_mcp.config import (AppConfig, DashboardConfig, InputPolicyConfig,
                                 PermissionsConfig)
from terminal_mcp.core import TerminalService
from terminal_mcp.mcp_app import build_mcp
from terminal_mcp.queue_service import QueueService
from terminal_mcp.queue_store import QueueStore
from terminal_mcp.work_loop import WorkCoordinatorLoop, WorkLoopConfig
from terminal_mcp.work_service import WorkService
from terminal_mcp.work_store import WorkStore

LANE = "test-lane-work"
OWNER = "owner@example.test"
OWNERS = (OWNER,)
SCOPE = {"action": "dev_implement", "target": "repo:x", "constraints": {}}


class _Harness:
    """MCP surface + the real coordinator over one disposable work DB/queue."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TERMINAL_MCP_WORK_DB", str(tmp_path / "work.db"))
        self.queue = QueueService(QueueStore(tmp_path / "queue.db"))
        config = AppConfig(PermissionsConfig(True, True), ("test-*",), 50, 20,
                           InputPolicyConfig(allowed_session_patterns=("test-*",)),
                           dashboard=DashboardConfig(approval_owner_emails=OWNERS))
        self.server = build_mcp(TerminalService(config), queue=self.queue)
        self.service = WorkService(WorkStore(tmp_path / "work.db"), queue=self.queue)
        self.toggles: list[tuple[str, bool]] = []
        real_setter = self.queue.set_auto_dispatch

        def spy(session, enabled, *args, **kwargs):
            self.toggles.append((session, bool(enabled)))
            return real_setter(session, enabled, *args, **kwargs)

        monkeypatch.setattr(self.queue, "set_auto_dispatch", spy)
        evidence = {"sessions": [{"name": LANE, "node_id": "local", "input_allowed": True}],
                    "nodes": {"local": {"node_id": "local", "status": "online",
                                        "metadata_stale": False}},
                    "statuses": {LANE: {"exists": True}}}
        self.loop = WorkCoordinatorLoop(service=self.service,
                                        config=WorkLoopConfig(enabled=True,
                                                              interval_seconds=60),
                                        evidence=lambda: evidence)

    def tool(self, name):
        return self.server._tool_manager._tools[name].fn

    def running_run(self):
        """A run whose lane the coordinator has already enabled, then parked."""
        work_id = self.tool("work_create")(
            title="T", goal="G", lane=LANE,
            tasks_json=json.dumps([{"title": "a", "prompt": "do a"}]))["work"]["work_id"]
        self.loop.tick()
        assert self.state(work_id) == ws.RUNNING
        assert self.dispatch_on()
        return work_id

    def park(self, work_id, *, kind="production_deploy", scope=None):
        gate = self.tool("work_request_approval")(
            work_id, kind, "needs owner", "chatgpt:mcp",
            scope_json=json.dumps(scope) if scope else "")
        assert self.state(work_id) == ws.WAITING_APPROVAL
        self.loop.tick()
        assert not self.dispatch_on()
        self.toggles.clear()
        return gate["approval"]["approval_id"]

    def state(self, work_id):
        return self.service.store.get_run(work_id).state

    def dispatch_on(self):
        return bool(self.queue.status(LANE).get("auto_dispatch_enabled"))

    def enabled_after_tick(self):
        self.loop.tick()
        return (LANE, True) in self.toggles or self.dispatch_on()


@pytest.fixture
def h(tmp_path, monkeypatch):
    return _Harness(tmp_path, monkeypatch)


# -- RED -> GREEN: the reviewer's exact path ------------------------------------------

def test_mcp_self_named_legacy_approval_cannot_release_a_parked_run(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    result = h.tool("work_approve")(approval_id, "anyone:claims")
    # Dispatch first: the coordinator must not have re-enabled the lane.
    assert not h.enabled_after_tick(), h.toggles
    assert h.toggles == []  # the dispatch switch was never touched
    assert h.state(work_id) == ws.WAITING_APPROVAL
    assert result.get("error") == "APPROVAL_REFUSED"
    assert result.get("code") == "OWNER_AUTHORITY_REQUIRED"
    assert h.service.store.approvals_for(work_id)[0]["decision"] == ws.APPROVAL_PENDING
    assert any(e["kind"] == "approval_release_refused"
               for e in h.service.store.events_for(work_id))


@pytest.mark.parametrize("kind", ["custom", "a-kind-nobody-classified", "docs_only"])
def test_unknown_or_harmless_looking_kind_is_not_trusted_as_safe(h, kind):
    work_id = h.running_run()
    approval_id = h.park(work_id, kind=kind)
    result = h.tool("work_approve")(approval_id, "anyone:claims")
    assert not h.enabled_after_tick(), h.toggles
    assert result.get("code") == "OWNER_AUTHORITY_REQUIRED"


def test_authenticated_non_owner_cannot_release_a_parked_run(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    result = h.service.decide_approval(approval_id, decision="APPROVED", decided_by="x",
                                       verified_identity="member@example.test",
                                       owner_identities=OWNERS)
    assert result["code"] == "OWNER_AUTHORITY_REQUIRED"
    unconfigured = h.service.decide_approval(approval_id, decision="APPROVED",
                                             decided_by="x", verified_identity=OWNER)
    assert unconfigured["code"] == "OWNER_AUTHORITY_REQUIRED"
    assert not h.enabled_after_tick()


# -- positive: owner authority releases -----------------------------------------------

def test_scoped_owner_approval_releases_and_the_lane_is_enabled(h):
    work_id = h.running_run()
    approval_id = h.park(work_id, kind="owner_scope", scope=SCOPE)
    decided = h.service.decide_approval(approval_id, decision="APPROVED", decided_by="x",
                                        verified_identity=OWNER, owner_identities=OWNERS)
    assert decided["authority"] == "OWNER_SCOPED"
    assert h.state(work_id) == ws.RUNNING
    assert h.enabled_after_tick()
    assert h.tool("work_authorize")(work_id, "owner_scope",
                                    json.dumps(SCOPE))["verdict"] == "PASS"


def test_legacy_gate_decided_by_the_verified_owner_releases(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    decided = h.service.decide_approval(approval_id, decision="APPROVED", decided_by="x",
                                        verified_identity=OWNER, owner_identities=OWNERS)
    assert decided["approval"]["decided_by"] == OWNER
    assert h.state(work_id) == ws.RUNNING
    assert h.enabled_after_tick()


# -- compatibility kept only where nothing protected is released --------------------

def test_legacy_rejection_still_blocks_the_run(h):
    work_id = h.running_run()
    approval_id = h.park(work_id)
    rejected = h.tool("work_approve")(approval_id, "anyone:claims", "REJECTED")
    assert rejected["approval"]["decision"] == ws.APPROVAL_REJECTED
    assert h.state(work_id) == ws.BLOCKED
    assert not h.enabled_after_tick()


def test_legacy_approval_on_a_ready_run_is_refused_and_its_gate_holds_the_lane(h):
    """Owner Decision A (G3, Approval Gate Invariant V1.1) replaces
    `test_legacy_decision_on_a_run_it_does_not_hold_is_unchanged`: a PENDING
    gate vetoes its whole lane even when the run is READY (not parked), so an
    unverified MCP APPROVED would release dispatch and is refused. A legacy
    REJECTED still decides over MCP, unverified, without parking or blocking
    the READY run -- and its FAIL keeps the lane off."""
    work_id = h.tool("work_create")(
        title="T", goal="G", lane=LANE,
        tasks_json=json.dumps([{"title": "a", "prompt": "do a"}]))["work"]["work_id"]
    gate = h.tool("work_request_approval")(work_id, "production_deploy", "s", "chatgpt:mcp")
    assert h.state(work_id) == ws.READY
    refused = h.tool("work_approve")(gate["approval"]["approval_id"], "human:hung")
    assert refused["code"] == "OWNER_AUTHORITY_REQUIRED"
    assert h.service.store.get_approval(gate["approval"]["approval_id"])["decision"] == \
        ws.APPROVAL_PENDING
    assert not h.enabled_after_tick()
    assert h.state(work_id) == ws.READY
    decided = h.tool("work_approve")(gate["approval"]["approval_id"], "human:hung", "REJECTED")
    assert decided["approval"]["decision"] == ws.APPROVAL_REJECTED
    assert decided["authority"] == "LEGACY_UNVERIFIED"
    assert h.state(work_id) == ws.READY
    assert not h.enabled_after_tick()


def test_a_second_open_gate_still_holds_after_an_owner_release(h):
    work_id = h.running_run()
    first = h.park(work_id)
    second = h.tool("work_request_approval")(
        work_id, "credential_change", "also", "chatgpt:mcp")["approval"]["approval_id"]
    h.service.decide_approval(first, decision="APPROVED", decided_by="x",
                              verified_identity=OWNER, owner_identities=OWNERS)
    assert h.state(work_id) == ws.WAITING_APPROVAL
    assert h.tool("work_approve")(second, "anyone:claims")["code"] == \
        "OWNER_AUTHORITY_REQUIRED"
    assert not h.enabled_after_tick()
