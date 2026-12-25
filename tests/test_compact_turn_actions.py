"""terminal_turn as THE single surface: every retired tool as an action.

The compact ChatGPT catalog advertises one tool (chatgpt_sidecar.CATALOG), so
anything a normal orchestration step needs has to be reachable here. These
tests assert two things that together are the whole point:

  1. each action routes to the SAME implementation the standalone tool used --
     asserted by injecting a recording handler and checking the exact call, so
     a future refactor cannot quietly grow a second, weaker path;
  2. a missing/invalid argument is an honest refusal, never a silent no-op.
"""
from __future__ import annotations

import inspect
import tempfile
from pathlib import Path

import pytest

@pytest.fixture(autouse=True)
def _enable_legacy_queue_for_existing_engine_tests(monkeypatch):
    """Legacy engine tests opt in explicitly; runtime default stays disabled."""
    monkeypatch.setenv("TERMINAL_MCP_ENABLE_QUEUE", "1")


from terminal_mcp.compact_tools import (TURN_ACTION_ALIASES, TURN_ACTIONS,
                                        HEADLESS_ACTIONS, TURN_HANDLER_ACTIONS, TURN_PANE_ACTIONS,
                                        CompactTerminalTools)
from terminal_mcp.config import load_config
from terminal_mcp.run_journal import RunJournalStore


class Recorder:
    """One stand-in for every injected handler; records how it was called."""

    def __init__(self, result=None):
        self.calls: list[tuple[tuple, dict]] = []
        self.result = {"ok": True} if result is None else result

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


class FakeController:
    def terminal_status(self, session):
        return {"session": session, "state": "IDLE", "input_required": False,
                "reason": "idle", "exists": True}

    def terminal_tail(self, session, lines):
        return {"session": session, "output": "READY", "truncated": False}

    def terminal_send_text(self, session, text, press_enter, dry_run, **kwargs):
        return {"session": session, "delivery_state": "SUBMIT_CONFIRMED",
                "enter_sent": True, "correlation_id": "corr-1"}


class FakeTerminal:
    def __init__(self, controller):
        self.controller = controller

    def terminal_get_binding(self, binding):
        return {"error": "BINDING_NOT_FOUND", "binding": binding}


def _tools(handlers=None):
    controller = FakeController()
    journal = RunJournalStore(Path(tempfile.mkdtemp()) / "run-journal.db")
    return CompactTerminalTools(FakeTerminal(controller), controller,
                                run_journal=journal, handlers=handlers or {})


# ---------------------------------------------------------------------------
# The vocabulary itself
# ---------------------------------------------------------------------------

def test_the_action_vocabulary_covers_every_retired_tool():
    for action in ("inspect", "send", "send_wait", "wait", "resume",
                   "list_sessions", "list_nodes", "create_session",
                   "delete_session", "enqueue_task", "task_status",
                   "task_batch_status"):
        assert action in TURN_ACTIONS, action
    from terminal_mcp.code_mode import CODE_MODE_ACTIONS
    assert set(TURN_ACTIONS) == (set(TURN_PANE_ACTIONS) | set(TURN_HANDLER_ACTIONS)
                                 | set(HEADLESS_ACTIONS) | set(CODE_MODE_ACTIONS))


def test_an_unknown_action_is_refused_and_names_what_is_allowed():
    result = _tools().turn(action="frobnicate")
    assert result["status"] == "FAILED"
    assert result["error"] == "INVALID_ACTION"
    # A model that guessed wrong must be able to recover from the error alone.
    for action in ("inspect", "send", "send_wait", "wait", "resume",
                   "list_sessions", "list_nodes", "create_session",
                   "delete_session", "browser_verify", "browser_screenshot",
                   "browser_status", "browser_stop"):
        assert action in result["allowed"]
    for retired in ("start", "enqueue_task", "route_start", "agent_start",
                    "project_start", "queue_resume", "queue_run_once"):
        assert retired not in result["allowed"], retired
    for retired_alias in ("enqueue", "start_auto", "run_agent", "auto",
                          "route", "start_task", "dispatch", "run"):
        assert retired_alias not in result["aliases"], retired_alias
    assert result["aliases"]["list"] == "list_sessions"


def test_every_alias_points_at_a_real_action():
    """An alias whose canonical name is not an action would be a silent
    INVALID_ACTION for anyone who used the short spelling. `start` is a PANE
    action, so its aliases have no handler key -- which is why the routed-alias
    test below is scoped to TURN_HANDLER_ACTIONS."""
    for alias, canonical in TURN_ACTION_ALIASES.items():
        assert canonical in TURN_ACTIONS, f"{alias} -> {canonical} is not an action"


_ROUTED_ALIASES = sorted((alias, canonical) for alias, canonical
                         in TURN_ACTION_ALIASES.items()
                         if canonical in TURN_HANDLER_ACTIONS)


@pytest.mark.parametrize("alias,canonical", _ROUTED_ALIASES)
def test_every_routed_alias_resolves_to_its_canonical_action(alias, canonical):
    handler = Recorder()
    tools = _tools({TURN_HANDLER_ACTIONS[canonical]: handler})
    # The union of what the various verbs require -- browser_verify/
    # browser_screenshot need a url the same way task_status needs a task_id.
    result = tools.turn(action=alias, target="s1", text="do it", task_id="t1",
                        task_ids=["t1"], url="https://example.com")
    assert result["action"] == canonical, f"{alias} must resolve to {canonical}"
    assert len(handler.calls) == 1


def test_action_matching_is_forgiving_about_case_and_dashes():
    handler = Recorder()
    tools = _tools({"list_sessions": handler})
    for spelling in ("list_sessions", "LIST_SESSIONS", "list-sessions", "  list  "):
        assert tools.turn(action=spelling)["action"] == "list_sessions"
    assert len(handler.calls) == 4


# ---------------------------------------------------------------------------
# Routing: the same implementation, with the right arguments
# ---------------------------------------------------------------------------

def test_list_sessions_and_list_nodes_take_no_arguments():
    sessions, nodes = Recorder({"sessions": []}), Recorder([{"node_id": "hp"}])
    tools = _tools({"list_sessions": sessions, "list_nodes": nodes})
    assert tools.turn(action="list")["status"] == "OK"
    assert sessions.calls == [((), {})]
    result = tools.turn(action="nodes")
    assert result["status"] == "OK"
    assert result["result"] == [{"node_id": "hp"}]


def test_create_session_passes_every_lifecycle_argument_through():
    create = Recorder({"session": "agent-new", "state": "READY"})
    tools = _tools({"create_session": create})
    result = tools.turn(action="create", target="agent-new", agent_type="claude",
                        working_directory="/home/kimex/work", initial_prompt="hi",
                        grant_mode="read", binding="primary", node="hp-linux")
    assert result["status"] == "OK"
    args, kwargs = create.calls[0]
    assert args == ("agent-new",)
    assert kwargs == {"agent_type": "claude", "working_directory": "/home/kimex/work",
                      "initial_prompt": "hi", "grant_mode": "read",
                      "binding": "primary", "node": "hp-linux"}


def test_delete_session_uses_target_as_the_name():
    delete = Recorder({"deleted": True})
    assert _tools({"delete_session": delete}).turn(
        action="delete", target=" agent-old ")["status"] == "OK"
    assert delete.calls == [(("agent-old",), {})]


def test_enqueue_task_uses_target_as_session_and_text_as_prompt():
    enqueue = Recorder({"status": "TASK_ACCEPTED", "task_id": "task-1"})
    tools = _tools({"enqueue_task": enqueue})
    result = tools.turn(action="enqueue", target="claude-1", text="run the suite",
                        title="suite", priority=3, metadata={"lane": "ci"},
                        request_key="req-1")
    assert result["status"] == "OK"
    assert result["result"]["task_id"] == "task-1"
    args, kwargs = enqueue.calls[0]
    assert args == ("claude-1", "run the suite")
    assert kwargs == {"title": "suite", "priority": 3,
                      "metadata": {"lane": "ci"}, "request_key": "req-1"}


def test_task_status_and_batch_status_route_their_ids():
    one, many = Recorder({"task": {"id": "t1"}}), Recorder({"tasks": []})
    tools = _tools({"task_status": one, "task_batch_status": many})
    assert tools.turn(action="task", task_id=" t1 ")["status"] == "OK"
    assert one.calls == [(("t1",), {})]
    assert tools.turn(action="tasks", task_ids=["t1", "t2"])["status"] == "OK"
    assert many.calls == [((["t1", "t2"],), {})]


def test_a_handler_error_is_reported_as_failed_not_ok():
    tools = _tools({"create_session": Recorder({"error": "SESSION_ALREADY_EXISTS"})})
    result = tools.turn(action="create", target="taken")
    assert result["status"] == "FAILED"
    assert result["result"]["error"] == "SESSION_ALREADY_EXISTS"


# ---------------------------------------------------------------------------
# Refusals: never a silent no-op
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("action,kwargs,error", [
    ("create", {}, "TARGET_REQUIRED"),
    ("delete", {"target": "  "}, "TARGET_REQUIRED"),
    ("enqueue", {"text": "x"}, "TARGET_REQUIRED"),
    ("enqueue", {"target": "s1"}, "TEXT_REQUIRED"),
    ("task", {}, "TASK_ID_REQUIRED"),
    ("tasks", {}, "TASK_IDS_REQUIRED"),
])
def test_a_missing_argument_is_refused_before_any_handler_runs(action, kwargs, error):
    handlers = {key: Recorder() for key in TURN_HANDLER_ACTIONS.values()}
    result = _tools(handlers).turn(action=action, **kwargs)
    assert result["status"] == "FAILED"
    assert result["error"] == error
    assert all(not handler.calls for handler in handlers.values()), \
        "a refused call must never reach the implementation"


def test_an_unwired_action_says_so_instead_of_pretending_to_work():
    result = _tools().turn(action="enqueue", target="s1", text="go")
    assert result["status"] == "FAILED"
    assert result["error"] == "ACTION_UNAVAILABLE"
    assert result["action"] == "enqueue_task"


# ---------------------------------------------------------------------------
# The pane actions still behave exactly as before
# ---------------------------------------------------------------------------

def test_inspect_is_batch_inspect_for_one_call():
    result = _tools().turn(action="inspect", targets=["s1", "s2"], tail_lines=5)
    assert result["status"] == "OK"
    assert result["result"]["count"] == 2
    assert [row["target"] for row in result["result"]["targets"]] == ["s1", "s2"]


def test_send_still_goes_through_the_guarded_path():
    result = _tools().turn(action="send", target="s1", text="go")
    assert result["status"] == "SUBMIT_CONFIRMED"
    assert result["result"]["correlation_id"] == "corr-1"


def test_pane_actions_do_not_need_any_handler_wired():
    """They are implemented in this module; only the routed verbs are injected."""
    tools = _tools()
    assert tools.turn(action="inspect", target="s1")["status"] == "OK"
    assert tools.turn(action="wait", target="s1", desired_states=["IDLE"],
                      timeout=1)["status"] in {"MATCHED", "PENDING", "FAILED"}


# ---------------------------------------------------------------------------
# The wiring itself. Without this, a rename upstream leaves terminal_turn's
# routed actions silently ACTION_UNAVAILABLE on the real server -- which on a
# one-tool surface means the whole capability is gone.
# ---------------------------------------------------------------------------

def test_turn_handler_map_covers_every_routed_action():
    """The map build_mcp wires from. Keyword-only and exhaustive, so adding an
    action to TURN_HANDLER_ACTIONS without wiring it fails here rather than
    silently returning ACTION_UNAVAILABLE on the live server.

    The arguments are DERIVED from the source of truth, never spelled out. A
    hardcoded keyword list made this test fail for a rename it was never meant
    to police: the browser gateway renamed its routed action (`browser_stop` ->
    `browser_run_task`), runtime and map stayed perfectly consistent with each
    other, and only this test's literal `browser_stop=` kwarg was left behind --
    a TypeError that says nothing about the coverage being asserted. Deriving
    the call means a renamed or added action is covered automatically, while a
    routed action MISSING from the map -- the thing this test exists to catch --
    still fails, loudly and for the right reason.
    """
    from terminal_mcp.compact_tools import START_HANDLER_KEYS
    from terminal_mcp.mcp_app import turn_handler_map

    def stub():
        return None

    required = sorted(set(TURN_HANDLER_ACTIONS.values()) | set(START_HANDLER_KEYS))
    accepted = set(inspect.signature(turn_handler_map).parameters)
    missing = [key for key in required if key not in accepted]
    assert missing == [], (
        f"turn_handler_map does not accept handler(s) {missing}; a routed action "
        f"with no parameter here is ACTION_UNAVAILABLE on the live server")

    mapping = turn_handler_map(**{key: stub for key in required})
    # Every routed action, plus the keys `start` composes -- those are handlers
    # but not actions of their own, so this is a subset check, not equality.
    assert set(TURN_HANDLER_ACTIONS.values()) <= set(mapping)
    assert set(START_HANDLER_KEYS) <= set(mapping)
    assert all(callable(mapping[key]) for key in required)


def test_the_real_server_routes_a_turn_action_to_a_real_handler():
    """End-to-end through the actual registered tool: the answer must come
    from the real implementation (INVALID_TASK_IDS), never the router's
    ACTION_UNAVAILABLE. An empty id list is chosen because it is refused by
    the handler itself and therefore touches no state."""
    import asyncio

    from terminal_mcp import mcp_app
    server = mcp_app.build_mcp()
    result = asyncio.run(server.call_tool(
        "terminal_turn", {"action": "task_batch_status", "task_ids": []}))
    payload = result[1] if isinstance(result, tuple) else result
    text = str(payload)
    assert "ACTION_UNAVAILABLE" not in text, "the action reached no implementation"
    assert "INVALID_TASK_IDS" in text


def test_the_advertised_turn_schema_exposes_every_routed_argument():
    """A one-tool surface is only usable if the arguments the retired tools
    took are declared on terminal_turn itself."""
    import asyncio

    from terminal_mcp import mcp_app
    tools = {tool.name: tool for tool in asyncio.run(mcp_app.build_mcp().list_tools())}
    schema = tools["terminal_turn"].input_schema["properties"]
    for argument in ("action", "target", "targets", "text", "desired_states",
                     "node_id", "args",
                     "resume_token", "agent_type", "working_directory",
                     "initial_prompt", "grant_mode", "binding", "node",
                     "title", "priority", "metadata", "request_key",
                     "task_id", "task_ids"):
        assert argument in schema, f"terminal_turn must declare {argument}"


# ---------------------------------------------------------------------------
# TMCP-HARNESS-001: the harness is reachable HERE, and only here.
#
# The feature's whole claim is that "what is this task doing" has one answer.
# A standalone harness_* tool beside these actions would be a second place to
# decide whether a run may write a task status, which is the defect pointed
# the other way -- so "there is no standalone tool" is itself a test.
# ---------------------------------------------------------------------------

HARNESS_ACTIONS = ("harness_start", "harness_status", "harness_resume",
                   "harness_cancel", "harness_review")


def test_every_harness_action_is_routable():
    for action in HARNESS_ACTIONS:
        assert action in TURN_ACTIONS
        assert action in TURN_HANDLER_ACTIONS


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_the_harness_lives_on_the_one_tool_surface_and_nowhere_else():
    """No standalone harness tool. If one is ever added, this fails loudly.

    Asserted against the server's REAL advertised tool list, not against the
    module's attributes: a tool that exists only as a registered closure
    would be invisible to the second check and is exactly what this forbids.
    """
    from terminal_mcp.core import TerminalService
    from terminal_mcp.mcp_app import build_mcp

    server = build_mcp(TerminalService(load_config()), default_optional_services=False)
    names = {tool.name for tool in await server.list_tools()}

    assert names, "the tool list must actually be populated for this to mean anything"
    assert "terminal_turn" in names, "the one-tool surface itself must be there"
    assert [name for name in names if "harness" in name.lower()] == [], \
        "the harness is a terminal_turn action, never a tool of its own"


@pytest.mark.parametrize("action", HARNESS_ACTIONS)
def test_a_harness_action_routes_to_its_injected_service_method(action):
    recorder = Recorder({"status": "OK"})
    tools = CompactTerminalTools(terminal=None, controller=FakeController())
    tools.handlers[action] = recorder

    tools.turn(action=action, task_id="T-1", args={})

    assert len(recorder.calls) == 1, f"{action} did not reach its handler"
    _args, kwargs = recorder.calls[0]
    assert kwargs.get("task_id") == "T-1", \
        "the turn-level task_id is forwarded, not silently dropped"


def test_an_unwired_harness_action_refuses_honestly():
    tools = CompactTerminalTools(terminal=None, controller=FakeController())
    result = tools.turn(action="harness_status", args={})
    assert result["status"] == "FAILED"
    assert result["error"] == "ACTION_UNAVAILABLE"


def test_harness_start_names_the_argument_it_is_missing():
    recorder = Recorder()
    tools = CompactTerminalTools(terminal=None, controller=FakeController())
    tools.handlers["harness_start"] = recorder

    result = tools.turn(action="harness_start", args={})

    assert result["status"] == "FAILED"
    assert result["error"] == "MISSING_ARGS" and result["missing"] == ["task_id"]
    assert recorder.calls == [], "a refusal never reaches the service"


def test_a_typo_in_harness_args_is_refused_by_name():
    """A typo that appears to succeed is how a caller comes to believe it set
    something it did not -- write_authority above all."""
    recorder = Recorder()
    tools = CompactTerminalTools(terminal=None, controller=FakeController())
    tools.handlers["harness_start"] = recorder

    result = tools.turn(action="harness_start", task_id="T-1",
                        args={"write_authorty": "autonomous"})

    assert result["status"] == "FAILED"
    assert result["error"] == "UNKNOWN_ARGS"
    assert result["unknown"] == ["write_authorty"]
    assert recorder.calls == []


def test_the_bare_noun_reads_rather_than_starts():
    """`harness` must never be the spelling that STARTS work."""
    assert TURN_ACTION_ALIASES["harness"] == "harness_status"


# ---------------------------------------------------------------------------
# terminal_turn's `compact` flag reaching the list actions. Before 2026-09-21
# it was dispatched as `lambda: handler()` and silently dropped, so a caller
# asking for a compact view still got 6 nodes x 57 fields (13,655 chars) and
# 54 sessions x 21 fields (34,104 chars) measured live on hp.
# ---------------------------------------------------------------------------

from terminal_mcp.compact_tools import _slim, _project_nodes, _project_sessions
from terminal_mcp.compact_tools import _NODE_COMPACT_FIELDS, _SESSION_COMPACT_FIELDS


def test_compact_projection_keeps_only_orchestration_fields_and_rounds_floats():
    node = {"id": "hp-linux", "status": "online", "cpu_percent": 19.801976426529997,
            "disk_total_bytes": 249792131072, "contract_capabilities": ["a", "b"],
            "last_probe_at": "2026-09-21T04:16:46"}
    out = _project_nodes([node], compact=True)[0]
    assert out["id"] == "hp-linux" and out["status"] == "online"
    assert out["cpu_percent"] == 19.8               # not 19.801976426529997
    assert "disk_total_bytes" not in out
    assert "contract_capabilities" not in out
    assert "last_probe_at" not in out


def test_compact_false_returns_the_payload_untouched():
    node = {"id": "hp-linux", "disk_total_bytes": 1}
    assert _project_nodes([node], compact=False) == [node]


def test_projection_never_empties_a_row_it_does_not_recognise():
    # A whitelist that matches nothing must hand the row back, not return {} --
    # destroying the caller's data to save bytes is worse than not projecting.
    foreign = {"node_id": "hp", "something_else": 1}
    assert _slim(foreign, _NODE_COMPACT_FIELDS) == foreign
    assert _project_nodes([foreign], compact=True) == [foreign]


def test_session_projection_keeps_a_refusal_reason_when_there_is_one():
    # Dropping it would force the caller to make ANOTHER call to learn why.
    denied = {"name": "s1", "node_id": "hp", "attached": False,
              "input_denied_reason": "GRANT_REQUIRED", "pid": 99}
    out = _project_sessions({"sessions": [denied]}, compact=True)["sessions"][0]
    assert out["input_denied_reason"] == "GRANT_REQUIRED"
    assert "pid" not in out
    assert set(out) <= set(_SESSION_COMPACT_FIELDS) | {"input_denied_reason"}


def test_start_stops_driving_the_lane_once_the_callers_budget_is_spent(monkeypatch):
    """MAX_START_TICKS bounds transitions, not time, and the two came apart.

    Measured on hp-linux 2026-09-21 over 12 real calls: `turn action=start`
    ran p50 92s and max 244s while every other turn action stayed under 10s.
    A call that blocks for minutes cannot share a client turn with anything
    else, which is what stopped a conversation collapsing its tool calls.
    """
    from terminal_mcp import compact_tools as ct

    clock = {"now": 0.0}
    monkeypatch.setattr(ct.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(ct, "START_WAIT_BUDGET_SECONDS", 5.0)

    ticked = []

    def slow_tick(target):
        ticked.append(target)
        clock["now"] += 4.0          # each transition is slow, as observed

    tools = ct.CompactTerminalTools.__new__(ct.CompactTerminalTools)
    tools.handlers = {"dispatch_tick": slow_tick}
    tools._task_snapshot = lambda task_id: ("QUEUED", None)

    ticks, state, _reason = tools._drive_start("lane-1", "task-1")

    # Two ticks fit in the budget (0s -> 4s -> 8s); the third is refused.
    assert ticks == 2, f"drove {ticks} ticks, spending {clock['now']}s of a 5s budget"
    assert len(ticked) == 2
    assert state == "QUEUED"


def test_start_still_drives_the_full_tick_budget_when_the_lane_is_quick(monkeypatch):
    """The budget must not punish the fast path: when ticks are cheap the
    caller should still get a dispatched receipt in one call, which is the
    whole reason `start` drives the lane at all."""
    from terminal_mcp import compact_tools as ct

    clock = {"now": 0.0}
    monkeypatch.setattr(ct.time, "monotonic", lambda: clock["now"])
    # The shipped default is 0 (return the task_id, never drive on the
    # caller's thread). This test covers the mechanism an operator re-enables
    # by raising it, so it sets a budget explicitly rather than relying on it.
    monkeypatch.setattr(ct, "START_WAIT_BUDGET_SECONDS", 5.0)
    states = iter(["QUEUED"] * 10)

    def quick_tick(target):
        clock["now"] += 0.01

    tools = ct.CompactTerminalTools.__new__(ct.CompactTerminalTools)
    tools.handlers = {"dispatch_tick": quick_tick}
    tools._task_snapshot = lambda task_id: (next(states), None)

    ticks, _state, _reason = tools._drive_start("lane-1", "task-1")
    assert ticks == ct.MAX_START_TICKS


def test_start_returns_the_task_id_without_driving_the_lane_by_default(monkeypatch):
    """The shipped default must not spend the caller's thread at all.

    Driving ticks here only ever bought an earlier `dispatched: True`, and on
    2026-09-21 that convenience measured p50 92s / max 244s while the durable
    queue path answered in 2ms. The task is durable from step 1 either way.
    """
    from terminal_mcp import compact_tools as ct

    assert ct.START_WAIT_BUDGET_SECONDS == 0.0, "the shipped default changed"

    ticked = []
    tools = ct.CompactTerminalTools.__new__(ct.CompactTerminalTools)
    tools.handlers = {"dispatch_tick": lambda target: ticked.append(target)}
    tools._task_snapshot = lambda task_id: ("QUEUED", None)

    ticks, state, _reason = tools._drive_start("lane-1", "task-1")
    assert ticks == 0 and ticked == [], "start drove the lane on the caller's thread"
    assert state == "QUEUED"


# ---------------------------------------------------------------------------
# Queue retirement: public compact submissions fail closed by default.
# ---------------------------------------------------------------------------

def test_queue_submission_actions_are_disabled_by_default(monkeypatch):
    monkeypatch.delenv("TERMINAL_MCP_ENABLE_QUEUE", raising=False)
    recorder = Recorder({"status": "TASK_ACCEPTED", "task_id": "should-not-exist"})
    tools = _tools({
        "enqueue_task": recorder,
        "route_start": recorder,
        "agent_start": recorder,
        "project_start": recorder,
        "task_status": Recorder({"task": {"status": "QUEUED"}}),
        "dispatch_tick": Recorder({"status": "OK"}),
        "follow_task": Recorder({"status": "OK"}),
    })

    attempts = [
        tools.turn(action="enqueue_task", target="worker", text="queued work"),
        tools.turn(action="route_start", text="queued work"),
        tools.turn(action="agent_start", target="agent-1", text="queued work"),
        tools.turn(action="project_start", target="project-1", text="queued work"),
        tools.turn(action="enqueue", target="worker", text="queued work"),
        tools.turn(action="queue_resume", target="worker"),
        tools.turn(action="queue_run_once", target="worker"),
    ]

    for result in attempts:
        assert result["status"] == "FAILED"
        assert result["error"] == "QUEUE_DISABLED_USE_DIRECT_SESSION"
        assert result["next_action"] == "create_session_then_supervise"
    assert recorder.calls == []


def test_queue_submission_can_only_be_enabled_by_server_environment(monkeypatch):
    monkeypatch.setenv("TERMINAL_MCP_ENABLE_QUEUE", "1")
    recorder = Recorder({"status": "TASK_ACCEPTED", "task_id": "T-1"})
    tools = _tools({"enqueue_task": recorder})
    result = tools.turn(action="enqueue_task", target="worker", text="queued work")
    assert result["status"] == "OK"
    assert result["result"]["status"] == "TASK_ACCEPTED"
    assert len(recorder.calls) == 1


def test_direct_create_and_send_remain_available_when_queue_disabled(monkeypatch):
    monkeypatch.delenv("TERMINAL_MCP_ENABLE_QUEUE", raising=False)
    created = Recorder({"session": "direct-worker", "state": "READY"})
    tools = _tools({"create_session": created})
    create_result = tools.turn(
        action="create_session", target="direct-worker", agent_type="shell",
        working_directory="/tmp",
    )
    assert create_result["action"] == "create_session"
    assert created.calls

    send_result = tools.turn(action="send", target="direct-worker", text="echo ok")
    assert send_result["action"] == "send"
    assert send_result["status"] in {"SUBMIT_CONFIRMED", "FAILED", "BLOCKED"}
    # Whatever the fake terminal reports, this must be the direct-send path,
    # never the queue-retirement error.
    assert send_result.get("error") != "QUEUE_DISABLED_USE_DIRECT_SESSION"


def test_queue_resume_routes_to_registered_native_handler():
    recorder = Recorder({"session": "lane-a", "paused": False})
    result = _tools({"queue_resume": recorder}).turn(action="queue_resume", target=" lane-a ")
    assert recorder.calls == [(("lane-a",), {})]
    assert result["status"] == "OK"
    assert result["result"]["paused"] is False


@pytest.mark.parametrize("target", [None, "", "   "])
def test_queue_resume_requires_explicit_target(target):
    recorder = Recorder()
    result = _tools({"queue_resume": recorder}).turn(action="queue_resume", target=target)
    assert result["error"] == "TARGET_REQUIRED"
    assert recorder.calls == []


def test_queue_resume_keeps_native_authorization_denial():
    result = _tools({"queue_resume": Recorder({"error": "INPUT_RESTRICTED"})}).turn(action="queue_resume", target="lane-a")
    assert result["status"] == "FAILED"
    assert result["result"]["error"] == "INPUT_RESTRICTED"


@pytest.mark.parametrize("allowed,reason", [(False, "INPUT_RESTRICTED"), (False, "PROTECTED_SESSION"), (True, None)])
def test_queue_resume_native_handler_checks_session_input_rights(monkeypatch, allowed, reason):
    import asyncio
    from terminal_mcp import core, mcp_app
    from terminal_mcp.queue_service import QueueService
    terminal_cls = next(cls for cls in vars(core).values() if isinstance(cls, type) and "_input_authorized" in cls.__dict__)
    monkeypatch.setattr(terminal_cls, "_input_authorized", lambda self, session: (allowed, reason))
    calls = []
    def resume(self, session):
        calls.append(session)
        return {"session": session, "paused": False}
    monkeypatch.setattr(QueueService, "resume", resume)
    server = mcp_app.build_mcp()
    result = asyncio.run(server.call_tool("terminal_turn", {"action": "queue_resume", "target": "lane-a"}))
    assert calls == (["lane-a"] if allowed else [])
    if not allowed:
        assert reason in str(result)


def test_queue_run_once_routes_to_registered_native_handler():
    recorder = Recorder({"session": "lane-a", "paused": False})
    result = _tools({"queue_run_once": recorder}).turn(action="queue_run_once", target=" lane-a ")
    assert recorder.calls == [(("lane-a",), {})]
    assert result["status"] == "OK"
    assert result["result"]["paused"] is False


@pytest.mark.parametrize("target", [None, "", "   "])
def test_queue_run_once_requires_explicit_target(target):
    recorder = Recorder()
    result = _tools({"queue_run_once": recorder}).turn(action="queue_run_once", target=target)
    assert result["error"] == "TARGET_REQUIRED"
    assert recorder.calls == []


def test_queue_run_once_keeps_native_authorization_denial():
    result = _tools({"queue_run_once": Recorder({"error": "INPUT_RESTRICTED"})}).turn(action="queue_run_once", target="lane-a")
    assert result["status"] == "FAILED"
    assert result["result"]["error"] == "INPUT_RESTRICTED"


@pytest.mark.parametrize("allowed,reason", [(False, "INPUT_RESTRICTED"), (False, "PROTECTED_SESSION"), (True, None)])
def test_queue_run_once_native_handler_checks_session_input_rights(monkeypatch, tmp_path, allowed, reason):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    import asyncio
    from terminal_mcp import core, mcp_app
    from terminal_mcp.queue_engine import QueueEngine, TickResult
    terminal_cls = next(cls for cls in vars(core).values() if isinstance(cls, type) and "_input_authorized" in cls.__dict__)
    monkeypatch.setattr(terminal_cls, "_input_authorized", lambda self, session: (allowed, reason))
    calls = []
    def step(self, session):
        calls.append(session)
        return TickResult(session, "IDLE")
    monkeypatch.setattr(QueueEngine, "tick", step)
    server = mcp_app.build_mcp()
    result = asyncio.run(server.call_tool("terminal_turn", {"action": "queue_run_once", "target": "lane-a"}))
    assert calls == (["lane-a"] if allowed else [])
    if not allowed:
        assert reason in str(result)


def test_node_ssh_turn_requires_node_id_and_fixed_operation_arguments():
    tools = _tools()
    assert tools.turn(action="node_ssh", args={"operation": "status"})["error"] == "NODE_ID_REQUIRED"
    assert tools.turn(action="node_ssh", node_id="hp-linux",
                      args={"operation": "setup", "host": "10.0.0.1"})["error"] == "INVALID_ARGS"
    assert tools.turn(action="node_ssh", node_id="hp-linux",
                      args={"operation": "exec"})["error"] == "ACTION_UNAVAILABLE"
    assert tools.turn(action="node_ssh", node_id="hp-linux",
                      args={"operation": "verify", "command": "id"})["error"] == "INVALID_ARGS"


def test_node_ssh_exec_routes_only_structured_argv_to_verified_profile():
    class SSH:
        def exec(self, node_id, argv, *, timeout):
            return {"node_id": node_id, "status": "completed", "exit_code": 0, "stdout": "ok"}
    tools = _tools()
    tools.node_ssh = SSH()
    result = tools.turn(action="node_ssh", node_id="hp-linux",
                        args={"operation": "exec", "argv": ["id", "-un"], "timeout": 5})
    assert result["status"] == "OK"
    assert result["result"]["exit_code"] == 0


@pytest.mark.parametrize("route_status", [
    "route_collision", "route_banner_mismatch", "route_unreachable",
])
def test_node_ssh_route_failures_are_never_reported_as_top_level_ok(route_status):
    class SSH:
        def status(self, node_id):
            return {"node_id": node_id, "status": route_status, "error": route_status}

    tools = _tools()
    tools.node_ssh = SSH()

    result = tools.turn(action="node_ssh", node_id="macbook",
                        args={"operation": "status"})

    assert result["status"] == "FAILED"
    assert result["result"]["status"] == route_status
