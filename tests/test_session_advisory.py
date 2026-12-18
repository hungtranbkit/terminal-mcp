"""Duplicate-create advisories are advice only: creation always proceeds.

Rescoped from PR #111, whose original design blocked creation until the
caller confirmed the advisories. These tests pin the advisory-only
contract: no SESSION_CREATE_ADVISORY error, no confirmation retry, and
an unavailable/partial inventory never becomes a create failure.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from terminal_mcp.session_advisory import create_session_with_advisories
from terminal_mcp.task_labels import summarize_prompt


def test_concurrent_creates_serialize_task_check_and_label_commit(tmp_path):
    class Controller:
        def __init__(self):
            self.rows = []
            self.lock = threading.Lock()

        def terminal_list_sessions(self, *, budget_seconds=None):
            time.sleep(0.05)  # let a competing create reach the same check window
            with self.lock:
                return {"sessions": [dict(row) for row in self.rows]}

        def terminal_create_session(self, name, agent_type, cwd, *, initial_prompt=None, **kwargs):
            with self.lock:
                self.rows.append({"name": name, "cwd": cwd, "node_id": "local"})
            return {"session": name, "node_id": "local", "state": "READY"}

    controller = Controller()
    labels = {}

    def create(name):
        def commit_label(result):
            labels[("local", name)] = {"summary": summarize_prompt("implement shared task")}

        return create_session_with_advisories(
            controller, name=name, agent_type="shell", cwd=str(tmp_path),
            initial_prompt="implement shared task", label_index=lambda: dict(labels),
            on_created=commit_label)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, ("session-a", "session-b")))

    # Both sessions were created; exactly the second one was advised.
    assert {result["session"] for result in results} == {"session-a", "session-b"}
    assert all("error" not in result for result in results)
    warnings = [item for result in results for item in result.get("advisories", [])
                if item["code"] == "SAME_TASK_SESSION_EXISTS"]
    assert len(warnings) == 1
    assert warnings[0]["sessions"] in (["session-a"], ["session-b"])


def test_partial_inventory_advises_but_still_creates(tmp_path):
    class Controller:
        def __init__(self):
            self.created = []

        def terminal_list_sessions(self, *, budget_seconds=None):
            return {"sessions": [], "unreachable_nodes": [{"node_id": "offline"}]}

        def terminal_create_session(self, name, agent_type, cwd, **kwargs):
            self.created.append(name)
            return {"session": name}

    controller = Controller()
    created = create_session_with_advisories(controller, name="new", agent_type="shell",
                                             cwd=str(tmp_path))
    assert created["session"] == "new"
    assert "error" not in created
    assert controller.created == ["new"]
    assert created["advisories"][0]["code"] == "SESSION_AUDIT_PARTIAL"


def test_unavailable_inventory_advises_but_still_creates(tmp_path):
    class Controller:
        def terminal_list_sessions(self, *, budget_seconds=None):
            raise RuntimeError("fleet down")

        def terminal_create_session(self, name, agent_type, cwd, **kwargs):
            return {"session": name}

    created = create_session_with_advisories(Controller(), name="new", agent_type="shell",
                                             cwd=str(tmp_path))
    assert created["session"] == "new"
    assert "error" not in created
    assert created["advisories"][0]["code"] == "SESSION_AUDIT_UNAVAILABLE"
    assert created["advisories"][0]["reason"] == "RuntimeError"


def test_same_task_and_sprawl_advisories_attach_to_successful_create(tmp_path):
    rows = [{"name": f"s{i}", "cwd": str(tmp_path), "node_id": "local"} for i in range(3)]

    class Controller:
        def terminal_list_sessions(self, *, budget_seconds=None):
            return {"sessions": [dict(row) for row in rows]}

        def terminal_create_session(self, name, agent_type, cwd, **kwargs):
            return {"session": name, "node_id": "local"}

    labels = {("local", "s0"): {"summary": summarize_prompt("echo duplicate task")}}
    created = create_session_with_advisories(
        Controller(), name="s3", agent_type="shell", cwd=str(tmp_path),
        initial_prompt="echo duplicate task", label_index=lambda: dict(labels))
    assert created["session"] == "s3"
    codes = {advice["code"] for advice in created["advisories"]}
    assert codes == {"SAME_TASK_SESSION_EXISTS", "PROJECT_SESSION_SPRAWL"}
    reuse = next(advice for advice in created["advisories"]
                 if advice["code"] == "SAME_TASK_SESSION_EXISTS")
    assert reuse["sessions"] == ["s0"]


def test_same_name_on_another_node_is_not_a_same_task_match(tmp_path):
    rows = [{"name": "s0", "cwd": str(tmp_path), "node_id": "other-node"}]

    class Controller:
        def terminal_list_sessions(self, *, budget_seconds=None):
            return {"sessions": [dict(row) for row in rows]}

        def terminal_create_session(self, name, agent_type, cwd, **kwargs):
            return {"session": name}

    labels = {("local", "s0"): {"summary": summarize_prompt("echo duplicate task")}}
    created = create_session_with_advisories(
        Controller(), name="s1", agent_type="shell", cwd=str(tmp_path),
        initial_prompt="echo duplicate task", label_index=lambda: dict(labels))
    assert "advisories" not in created


def test_no_cwd_skips_the_fleet_listing_entirely():
    class Controller:
        def terminal_list_sessions(self, *, budget_seconds=None):
            raise AssertionError("no cwd means no project to compare; do not list")

        def terminal_create_session(self, name, agent_type, cwd, **kwargs):
            return {"session": name}

    created = create_session_with_advisories(Controller(), name="new", agent_type="shell",
                                             cwd=None, initial_prompt="anything")
    assert created == {"session": "new"}


def test_create_error_is_returned_unchanged_without_advisories(tmp_path):
    rows = [{"name": f"s{i}", "cwd": str(tmp_path), "node_id": "local"} for i in range(3)]

    class Controller:
        def terminal_list_sessions(self, *, budget_seconds=None):
            return {"sessions": [dict(row) for row in rows]}

        def terminal_create_session(self, name, agent_type, cwd, **kwargs):
            return {"error": "SESSION_ALREADY_EXISTS", "session": name}

    result = create_session_with_advisories(Controller(), name="s0", agent_type="shell",
                                            cwd=str(tmp_path))
    assert result == {"error": "SESSION_ALREADY_EXISTS", "session": "s0"}
