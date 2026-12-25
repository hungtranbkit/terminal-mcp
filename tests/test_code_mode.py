"""Code Mode (terminal_mcp/code_mode.py): typed read batches through `turn`,
delta digests, bounded filtering, lazy discovery and durable workflows."""
from __future__ import annotations

import json

import pytest

from terminal_mcp import code_mode as cm
from tests.test_compact_tools import service


@pytest.fixture
def svc(tmp_path):
    compact, terminal, controller = service(tmp_path / "journal.db")
    compact.workflows = cm.WorkflowStore(tmp_path / "wf.db")
    for name, state, tail in (("zgh-a", "RUNNING", "✻ Working… (12s · esc to interrupt)\nbuild ok\nERROR timeout 3"),
                              ("zgh-b", "IDLE", "› ready")):
        controller.statuses[name] = {"session": name, "state": state, "reason": "", "exists": True,
                                     "last_activity_s": 4}
        controller.tails[name] = tail
    return compact, terminal, controller


def batch(compact, ops, since=None):
    return compact.turn(action="batch", args={"ops": ops, **({"since": since} if since is not None else {})})


# --- batch: typed, allowlisted, through turn -----------------------------------

def test_batch_runs_several_reads_in_one_call(svc):
    compact, _, _ = svc
    out = batch(compact, [{"action": "inspect", "target": "zgh-a"}, {"action": "inspect", "target": "zgh-b"},
                          {"id": "missing", "action": "inspect", "target": "gone"}])
    assert out["status"] == "OK" and out["counts"] == {"ok": 3, "failed": 0, "unchanged": 0, "skipped": 0}
    rows = {op["id"]: op for op in out["ops"]}
    assert rows["0:inspect:zgh-a"]["result"]["result"]["targets"][0]["state"] == "RUNNING"
    assert rows["missing"]["result"]["result"]["targets"][0]["error"] == "SESSION_NOT_FOUND"
    assert out["untrusted_output"] is True and set(out["digests"]) == set(rows)


@pytest.mark.parametrize("action", ["send", "send_wait", "start", "supervise", "create_session", "delete_session",
                                    "wait", "node_ssh", "enqueue_task", "batch", "workflow_run", "browser_verify"])
def test_batch_refuses_anything_but_typed_reads_before_running_any_op(svc, action):
    compact, terminal, controller = svc
    out = batch(compact, [{"action": "inspect", "target": "zgh-a"}, {"action": action, "target": "zgh-a",
                                                                       }])
    assert out["status"] == "FAILED" and out["error"] == "OP_NOT_ALLOWED" and out["index"] == 1
    assert controller.status_calls == 0 and controller.send_calls == [] and terminal.send_calls == []


def test_each_op_goes_through_turn_itself(svc, monkeypatch):
    compact, _, _ = svc
    seen = []
    real = compact.turn

    def spy(**kw):
        seen.append(kw["action"])
        return real(**kw)
    monkeypatch.setattr(compact, "turn", spy)
    compact._code_mode_turn("batch", {"ops": [{"action": "inspect", "target": "zgh-a"},
                                              {"action": "list_sessions"}]})
    assert seen == ["inspect", "list_sessions"]


def test_unknown_op_keys_and_code_strings_are_refused(svc):
    compact, _, controller = svc
    for op in ({"action": "inspect", "target": "zgh-a", "code": "import os"},
               {"action": "inspect", "target": "zgh-a", "text": "rm -rf /"}):
        out = batch(compact, [op])
        assert out["error"] == "INVALID_OP" and controller.status_calls == 0
    assert batch(compact, [])["error"] == "INVALID_OPS"
    assert batch(compact, [{"action": "inspect", "target": "x"}] * (cm.MAX_OPS + 1))["error"] == "INVALID_OPS"
    assert batch(compact, [{"id": "a", "action": "inspect", "target": "x"},
                           {"id": "a", "action": "inspect", "target": "y"}])["error"] == "INVALID_OP"


def test_a_batch_op_returns_exactly_what_the_single_call_returns(svc):
    """Redaction happens node- and controller-side under inspect; a batch op
    goes through the very same call, so its result is byte-identical."""
    compact, _, controller = svc
    controller.tails["zgh-a"] = "Authorization: Bearer [REDACTED]"
    single = compact.turn(action="inspect", target="zgh-a")
    out = batch(compact, [{"action": "inspect", "target": "zgh-a"}])
    assert out["ops"][0]["result"] == single


# --- delta -------------------------------------------------------------------------

def test_since_turns_an_unchanged_result_into_unchanged_and_ignores_clocks(svc):
    compact, _, controller = svc
    ops = [{"id": "a", "action": "inspect", "target": "zgh-a"}, {"id": "b", "action": "inspect", "target": "zgh-b"}]
    first = batch(compact, ops)
    controller.statuses["zgh-a"]["last_activity_s"] = 99                  # a clock, not a change
    controller.tails["zgh-a"] = controller.tails["zgh-a"].replace("(12s", "(47s")   # spinner timer
    controller.tails["zgh-b"] = "› ready\nnew line"                         # a real change
    second = batch(compact, ops, since=first["digests"])
    rows = {op["id"]: op for op in second["ops"]}
    assert rows["a"].get("unchanged") is True and "result" not in rows["a"]
    assert "unchanged" not in rows["b"] and "new line" in json.dumps(rows["b"]["result"])
    assert second["counts"]["unchanged"] == 1
    assert len(json.dumps(second)) < len(json.dumps(first))


def test_a_state_change_is_never_hidden_by_delta(svc):
    compact, _, controller = svc
    ops = [{"id": "a", "action": "inspect", "target": "zgh-a"}]
    first = batch(compact, ops)
    controller.statuses["zgh-a"]["state"] = "WAITING_INPUT"
    second = batch(compact, ops, since=first["digests"])
    assert "unchanged" not in second["ops"][0]
    assert batch(compact, ops, since="nope")["error"] == "INVALID_SINCE"


# --- bounded filtering ------------------------------------------------------------

def test_include_exclude_are_plain_substrings_and_report_what_was_dropped(svc):
    compact, _, _ = svc
    out = batch(compact, [{"id": "a", "action": "inspect", "target": "zgh-a", "include": ["error", "OK"],
                           "exclude": ["timeout"]}])
    tail = out["ops"][0]["result"]["result"]["targets"][0]["tail"]
    assert tail.startswith("build ok") and "ERROR" not in tail and "[filtered: kept 1 of 3 lines]" in tail
    regexy = batch(compact, [{"action": "inspect", "target": "zgh-a", "include": ["(a+)+$"]}])
    assert regexy["status"] == "OK"                                       # matched literally, never compiled


def test_filter_and_cap_bounds(svc):
    compact, _, _ = svc
    out = batch(compact, [{"action": "inspect", "target": "zgh-a", "max_chars": 5}])
    assert "[truncated to 5 chars]" in out["ops"][0]["result"]["result"]["targets"][0]["tail"]
    for bad in ({"include": ["x"] * (cm.MAX_FILTER_TERMS + 1)}, {"exclude": ["x" * 101]}, {"include": [""]},
                {"max_chars": 0}, {"max_chars": cm.MAX_OP_CHARS + 1}, {"max_chars": True}):
        assert batch(compact, [{"action": "inspect", "target": "zgh-a", **bad}])["error"] == "INVALID_FILTER"


def test_response_cap_omits_whole_results_and_never_records_them_as_seen(svc, monkeypatch):
    compact, _, _ = svc
    monkeypatch.setattr(cm, "MAX_BATCH_RESPONSE_CHARS", 600)
    out = batch(compact, [{"id": f"o{i}", "action": "inspect", "target": "zgh-a"} for i in range(4)])
    omitted = [op for op in out["ops"] if op.get("result_omitted")]
    assert omitted and all("digest" not in op and op["id"] not in out["digests"] for op in omitted)


def test_time_budget_skips_remaining_ops(svc):
    compact, _, _ = svc
    ticks = iter([0.0, 0.0, 999.0, 999.0, 999.0])
    out = cm.run_batch(compact.turn, cm.validate_ops([{"action": "inspect", "target": "zgh-a"},
                                                      {"action": "inspect", "target": "zgh-b"}])[0],
                       monotonic=lambda: next(ticks))
    assert [op["status"] for op in out["ops"]] == ["OK", "SKIPPED"] and out["counts"]["skipped"] == 1


# --- lazy discovery ------------------------------------------------------------

def test_describe_lists_actions_and_explains_one_on_demand(svc):
    compact, _, _ = svc
    listing = compact.turn(action="describe")
    assert "batch" in listing["actions"] and "inspect" in listing["batch_read_actions"]
    one = compact.turn(action="describe", args={"name": "batch"})
    assert one["batchable"] is False and "args.ops" in one["args"]
    assert compact.turn(action="describe", args={"name": "list"})["name"] == "list_sessions"   # alias
    assert compact.turn(action="describe", args={"name": "nope"})["error"] == "INVALID_ACTION"
    assert len(json.dumps(one)) < 600


# --- durable workflows ------------------------------------------------------------

def test_workflow_is_durable_and_returns_only_changes_since_its_last_run(svc, tmp_path):
    compact, _, controller = svc
    ops = [{"id": "a", "action": "inspect", "target": "zgh-a", "exclude": ["esc to interrupt"]},
           {"id": "b", "action": "inspect", "target": "zgh-b"}]
    assert compact.turn(action="workflow_save", args={"name": "zgh-check", "ops": ops})["status"] == "OK"
    first = compact.turn(action="workflow_run", args={"name": "zgh-check"})
    assert first["counts"]["ok"] == 2 and first["delta_from_last_run"] is False
    compact.workflows = cm.WorkflowStore(tmp_path / "wf.db")                 # restart: reopen the store
    controller.tails["zgh-b"] = "› ready\nmore"
    second = compact.turn(action="workflow_run", args={"name": "zgh-check"})
    assert second["delta_from_last_run"] is True
    assert {op["id"]: op.get("unchanged", False) for op in second["ops"]} == {"a": True, "b": False}
    other = compact.turn(action="workflow_run", args={"name": "zgh-check", "cursor": "muse"})
    assert other["counts"]["unchanged"] == 0                                # each cursor is independent
    full = compact.turn(action="workflow_run", args={"name": "zgh-check", "full": True})
    assert full["counts"]["unchanged"] == 0
    assert [w["name"] for w in compact.turn(action="workflow_list")["workflows"]] == ["zgh-check"]


def test_changing_a_workflow_resets_its_cursors_and_delete_removes_it(svc):
    compact, _, _ = svc
    compact.turn(action="workflow_save", args={"name": "w", "ops": [{"id": "a", "action": "list_sessions"}]})
    compact.turn(action="workflow_run", args={"name": "w"})
    again = compact.turn(action="workflow_save", args={"name": "w", "ops": [{"id": "a", "action": "list_nodes"}]})
    assert again["replaced"] is True
    assert compact.turn(action="workflow_run", args={"name": "w"})["delta_from_last_run"] is False
    assert compact.turn(action="workflow_delete", args={"name": "w"})["deleted"] is True
    assert compact.turn(action="workflow_run", args={"name": "w"})["error"] == "WORKFLOW_NOT_FOUND"
    assert compact.turn(action="workflow_delete", args={"name": "w"})["error"] == "WORKFLOW_NOT_FOUND"


def test_workflows_validate_names_ops_and_refuse_mutations(svc):
    compact, _, _ = svc
    assert compact.turn(action="workflow_save", args={"name": "Bad Name", "ops": []})["error"] == "INVALID_NAME"
    assert compact.turn(action="workflow_save", args={"name": "w", "ops": [{"action": "send", "target": "x"}]}
                        )["error"] == "OP_NOT_ALLOWED"
    assert compact.turn(action="workflow_run", args={"name": "w", "cursor": "../x"})["error"] in (
        "INVALID_NAME", "WORKFLOW_NOT_FOUND")


def test_workflows_fail_soft_without_a_store(svc):
    compact, _, _ = svc
    compact.workflows = None
    compact.workflow_factory = lambda: (_ for _ in ()).throw(OSError("read-only fs"))
    assert compact.turn(action="workflow_list")["error"] == "WORKFLOWS_UNAVAILABLE"
    assert batch(compact, [{"action": "list_sessions"}])["status"] == "OK"     # batch needs no store


def test_workflow_store_file_is_private(tmp_path):
    store = cm.WorkflowStore(tmp_path / "p.db")
    assert (store.path.stat().st_mode & 0o777) == 0o600


def test_benchmark_replays_the_same_check_both_ways_on_synthetic_panes():
    from scripts.benchmark.code_mode_bench import run
    fixture = {"sessions": {f"s{i}": "\n".join(f"line {j}" for j in range(30)) for i in range(4)},
               "tasks": {"dt_x": {"status": "RUNNING", "title": "t"}}, "active": ["s0"]}
    out = run(fixture, rounds=4)
    assert out["classic"]["calls"] == 4 * (1 + 4 + 1) and out["code_mode"]["calls"] == 4
    assert out["code_mode"]["later_round_chars_median"] < out["classic"]["later_round_chars_median"]
    assert 0 < out["token_saving_pct"] < 100
