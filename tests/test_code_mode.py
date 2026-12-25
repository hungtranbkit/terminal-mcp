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
    assert rows["0:inspect"]["result"]["result"]["targets"][0]["state"] == "RUNNING"
    assert rows["missing"]["result"]["result"]["targets"][0]["error"] == "SESSION_NOT_FOUND"
    assert out["untrusted_output"] is True and set(out["digests"]) == set(rows)


@pytest.mark.parametrize("action", ["send", "send_wait", "start", "supervise", "supervise_status",
                                    "create_session", "delete_session",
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
    tail = out["ops"][0]["result"]["result"]["targets"][0]["tail"]
    assert tail == "[kept the last 5 chars]\nout 3"                       # newest text is kept
    for bad in ({"include": ["x"] * (cm.MAX_FILTER_TERMS + 1)}, {"exclude": ["x" * 101]}, {"include": [""]},
                {"max_chars": 0}, {"max_chars": cm.MAX_OP_CHARS + 1}, {"max_chars": True}):
        assert batch(compact, [{"action": "inspect", "target": "zgh-a", **bad}])["error"] == "INVALID_FILTER"


def test_response_cap_omits_whole_results_and_never_records_them_as_seen(svc, monkeypatch):
    compact, _, _ = svc
    monkeypatch.setattr(cm, "MAX_BATCH_RESPONSE_CHARS", 600)
    out = batch(compact, [{"id": f"o{i}", "action": "inspect", "target": "zgh-a"} for i in range(4)])
    omitted = [op for op in out["ops"] if op.get("result_omitted")]
    assert omitted and all("digest" not in op and op["id"] not in out["digests"] for op in omitted)


def test_time_budget_skips_an_op_that_would_not_fit(svc):
    """Review round 3: 4 ops of 3s fit 12s exactly; a 5th would end past it."""
    compact, _, _ = svc
    clock = {"t": 0.0}

    def slow_turn(**kw):
        clock["t"] += 3.0
        return {"status": "OK"}
    ops = cm.validate_ops([{"id": f"o{i}", "action": "list_nodes"} for i in range(6)])[0]
    out = cm.run_batch(slow_turn, ops, monotonic=lambda: clock["t"], budget_seconds=12.0)
    assert [op["status"] for op in out["ops"]] == ["OK"] * 4 + ["SKIPPED"] * 2
    assert clock["t"] <= 12.0


def test_time_budget_skips_remaining_ops(svc):
    compact, _, _ = svc
    ticks = iter([0.0, 0.0, 0.0, 0.0, 999.0, 999.0, 999.0, 999.0])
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

def test_workflow_is_durable_and_runs_like_a_batch_with_client_held_digests(svc, tmp_path):
    compact, _, controller = svc
    ops = [{"id": "a", "action": "inspect", "target": "zgh-a", "exclude": ["esc to interrupt"]},
           {"id": "b", "action": "inspect", "target": "zgh-b"}]
    assert compact.turn(action="workflow_save", args={"name": "zgh-check", "ops": ops})["status"] == "OK"
    first = compact.turn(action="workflow_run", args={"name": "zgh-check"})
    assert first["counts"]["ok"] == 2
    compact.workflows = cm.WorkflowStore(tmp_path / "wf.db")                 # restart: reopen the store
    controller.tails["zgh-b"] = "› ready\nmore"
    second = compact.turn(action="workflow_run", args={"name": "zgh-check", "since": first["digests"]})
    assert {op["id"]: op.get("unchanged", False) for op in second["ops"]} == {"a": True, "b": False}
    assert [w["name"] for w in compact.turn(action="workflow_list")["workflows"]] == ["zgh-check"]


def test_a_lost_workflow_answer_never_hides_a_change(svc):
    """Review F1: the server keeps no 'seen' state; only the client's since counts."""
    compact, _, controller = svc
    compact.turn(action="workflow_save", args={"name": "w", "ops": [{"id": "s", "action": "inspect",
                                                                     "target": "zgh-b"}]})
    seen = compact.turn(action="workflow_run", args={"name": "w"})["digests"]
    controller.statuses["zgh-b"]["state"] = "WAITING_INPUT"
    compact.turn(action="workflow_run", args={"name": "w", "since": seen})   # this answer is lost
    third = compact.turn(action="workflow_run", args={"name": "w", "since": seen})
    assert "unchanged" not in third["ops"][0] and "WAITING_INPUT" in json.dumps(third["ops"][0]["result"])


def test_replacing_and_deleting_a_workflow(svc):
    compact, _, _ = svc
    compact.turn(action="workflow_save", args={"name": "w", "ops": [{"id": "a", "action": "list_sessions"}]})
    again = compact.turn(action="workflow_save", args={"name": "w", "ops": [{"id": "a", "action": "list_nodes"}]})
    assert again["replaced"] is True
    assert compact.turn(action="workflow_delete", args={"name": "w"})["deleted"] is True
    assert compact.turn(action="workflow_run", args={"name": "w"})["error"] == "WORKFLOW_NOT_FOUND"
    assert compact.turn(action="workflow_delete", args={"name": "w"})["error"] == "WORKFLOW_NOT_FOUND"


def test_workflows_validate_names_ops_and_refuse_mutations(svc):
    compact, _, _ = svc
    assert compact.turn(action="workflow_save", args={"name": "Bad Name", "ops": []})["error"] == "INVALID_NAME"
    assert compact.turn(action="workflow_save", args={"name": "w", "ops": [{"action": "send", "target": "x"}]}
                        )["error"] == "OP_NOT_ALLOWED"
    assert compact.turn(action="workflow_run", args={"name": "../x"})["error"] == "INVALID_NAME"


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
    assert out["classic"]["calls"] == 4 * (1 + 4 + 1) and out["batched"]["calls"] == 4 * 3
    assert out["code_mode"]["calls"] == 4 + 1          # plus the one-time workflow_save
    assert out["code_mode"]["later_round_chars_median"] < out["batched"]["later_round_chars_median"]
    assert out["token_saving_vs_batched_pct"] < out["token_saving_vs_classic_pct"] < 100


def test_remote_node_targets_get_a_valid_automatic_id():
    """Review F2: node/session targets and long names must not break the auto id."""
    ops, err = cm.validate_ops([{"action": "inspect", "target": "hp/zgh-a"},
                                {"action": "inspect", "target": "x" * 70 + "1"},
                                {"action": "inspect", "target": "x" * 70 + "2"}])
    assert err is None and [op["id"] for op in ops] == ["0:inspect", "1:inspect", "2:inspect"]
    assert cm.validate_ops([{"id": "a/b", "action": "list_nodes"}])[1]["error"] == "INVALID_OP"


@pytest.mark.parametrize("before,after", [
    ({"status": "RUNNING", "at_risk": False}, {"status": "RUNNING", "at_risk": True}),
    ({"tail": "Avail 900M"}, {"tail": "Avail 5M"}),
    ({"tail": "used 512 MB"}, {"tail": "used 900 MB"}),
    ({"tail": "Tests 3\nhours"}, {"tail": "Tests 4\nhours"}),
    ({"state": "IDLE"}, {"state": "WAITING_INPUT"}),
    ({"tail": "cpu 250m retries: 2h"}, {"tail": "cpu 900m retries: 9h"}),
])
def test_digest_never_masks_a_real_change(before, after):
    """Review F3."""
    assert cm.digest(before) != cm.digest(after)


@pytest.mark.parametrize("before,after", [
    ({"last_activity_s": 1, "checked_at": "x", "ts": 1}, {"last_activity_s": 9, "checked_at": "y", "ts": 2}),
    ({"tail": "✻ Working… (12s · esc to interrupt)"}, {"tail": "✻ Working… (1m 47s · esc to interrupt)"}),
    ({"tail": "• Working (2h 5m • esc)"}, {"tail": "• Working (450ms • esc)"}),
])
def test_digest_ignores_clocks(before, after):
    assert cm.digest(before) == cm.digest(after)


def test_ops_and_stored_workflows_are_bounded(svc):
    compact, _, _ = svc
    for bad in ({"targets": ["s"] * (cm.MAX_OP_TARGETS + 1)}, {"target": "x" * (cm.MAX_OP_STRING_CHARS + 1)},
                {"task_ids": ["t"] * (cm.MAX_OP_TASK_IDS + 1)}, {"args": {"k": "v" * cm.MAX_OP_ARGS_CHARS}},
                {"task_id": 5}):
        assert batch(compact, [{"action": "inspect", **bad}])["error"] == "INVALID_OP", bad
    big = [{"id": f"o{i}", "action": "inspect", "targets": ["t" * 190] * 25} for i in range(cm.MAX_OPS)]
    assert compact.turn(action="workflow_save", args={"name": "big", "ops": big})["error"] == "WORKFLOW_TOO_LARGE"


def test_describe_never_offers_retired_queue_actions(svc):
    """Review round 2: same public vocabulary as INVALID_ACTION."""
    compact, _, _ = svc
    listing = compact.turn(action="describe")["actions"]
    assert "enqueue_task" not in listing and "start" not in listing and "batch" in listing
    assert compact.turn(action="describe", args={"name": "enqueue"})["error"] == "INVALID_ACTION"


def test_list_sessions_activity_time_is_not_a_change():
    a = {"sessions": [{"name": "s", "activity": "2026-12-25T10:00:00+00:00", "attached": False}]}
    b = {"sessions": [{"name": "s", "activity": "2026-12-25T10:07:00+00:00", "attached": False}]}
    c = {"sessions": [{"name": "s", "activity": "2026-12-25T10:07:00+00:00", "attached": True}]}
    assert cm.digest(a) == cm.digest(b) != cm.digest(c)


def test_supervised_tasks_are_read_in_a_batch_without_a_refresh(svc):
    """Review round 4 F1: supervise_status refreshes (may dispatch); a batch
    reads dt_ tasks through task_status, which never refreshes."""
    compact, _, _ = svc
    calls = []

    class Tasks:
        def get(self, task_id, refresh=True):
            calls.append(refresh)
            return {"status": "RUNNING", "task_id": task_id}
    compact.direct_tasks = Tasks()
    out = batch(compact, [{"action": "task_status", "task_id": "dt_abc"}])
    assert out["ops"][0]["status"] == "OK" and calls == [False]


@pytest.mark.parametrize("before,after", [
    ({"sessions": [{"name": "job-1s"}]}, {"sessions": [{"name": "job-2s"}]}),
    ({"branch": "fix-10s"}, {"branch": "fix-20s"}),
    ({"tasks": {"build_s": {"state": "RUNNING"}}}, {"tasks": {"build_s": {"state": "DONE"}}}),
])
def test_digest_compares_names_and_nested_records_in_full(before, after):
    """Review round 4 F3."""
    assert cm.digest(before) != cm.digest(after)


def test_names_and_ids_reject_a_trailing_newline(svc):
    """Review round 4 F4."""
    compact, _, _ = svc
    assert compact.turn(action="workflow_save", args={"name": "check\n", "ops": [{"action": "list_nodes"}]}
                        )["error"] == "INVALID_NAME"
    assert cm.validate_ops([{"id": "a\n", "action": "list_nodes"}])[1]["error"] == "INVALID_OP"


def test_workflow_store_closes_its_connections(tmp_path):
    """Review round 4 F5."""
    import gc
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        store = cm.WorkflowStore(tmp_path / "c.db")
        store.save("w", cm.validate_ops([{"action": "list_nodes"}])[0])
        store.get("w"), store.list(), store.delete("w")
        gc.collect()
