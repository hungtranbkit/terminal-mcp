"""TokenGuard V1 adaptive routing in Code Mode batches: row-level delta,
blockers never hidden, safe fallback, no extra calls."""
from __future__ import annotations

import json

import pytest

from terminal_mcp import code_mode as cm
from tests.test_code_mode import batch, svc  # noqa: F401 -- fixture reuse

PANES = ["zgh-a", "zgh-b"]


def _rows(out, op_index=0):
    return out["ops"][op_index]["result"]["result"]["targets"]


def test_multi_target_inspect_returns_only_the_rows_that_changed(svc):
    compact, _, controller = svc
    ops = [{"id": "p", "action": "inspect", "targets": PANES}]
    first = batch(compact, ops)
    assert first["routes"]["full"] == 1 and {"p#0", "p#1"} <= set(first["digests"])
    controller.tails["zgh-b"] = "› ready\nnew work"
    second = batch(compact, ops, since=first["digests"])
    rows = _rows(second)
    assert second["ops"][0]["route"] == "rows" and second["routes"]["rows"] == 1
    assert rows[0] == {"target": "zgh-a", "unchanged": True}
    assert "new work" in rows[1]["tail"]
    assert len(json.dumps(second)) < len(json.dumps(first))


def test_when_every_row_changed_the_op_is_sent_whole_without_markers(svc):
    compact, _, controller = svc
    ops = [{"id": "p", "action": "inspect", "targets": PANES}]
    first = batch(compact, ops)
    for name in PANES:
        controller.tails[name] += "\nmore"
    second = batch(compact, ops, since=first["digests"])
    assert second["routes"]["full"] == 1 and "route" not in second["ops"][0]
    assert not any(r.get("unchanged") for r in _rows(second))


def test_a_blocker_is_never_reported_unchanged_at_op_or_row_level(svc):
    compact, _, controller = svc
    controller.statuses["zgh-b"].update(state="WAITING_INPUT", input_required=True)
    single = [{"id": "s", "action": "inspect", "target": "zgh-b"}]
    first = batch(compact, single)
    again = batch(compact, single, since=first["digests"])
    assert "unchanged" not in again["ops"][0] and again["ops"][0]["result"]["result"]["targets"][0][
        "state"] == "WAITING_INPUT"
    multi = [{"id": "p", "action": "inspect", "targets": PANES}]
    first = batch(compact, multi)
    again = batch(compact, multi, since=first["digests"])
    rows = _rows(again)
    assert rows[0] == {"target": "zgh-a", "unchanged": True} and rows[1]["state"] == "WAITING_INPUT"


@pytest.mark.parametrize("value", [
    {"state": "BLOCKED"}, {"status": "FAILED"}, {"input_required": True}, {"error": "SESSION_NOT_FOUND"},
    {"status": "OK", "result": {"targets": [{"state": "IDLE"}, {"state": "STUCK_COMPOSER"}]}},
    {"status": "OK", "result": {"tasks": [{"state": "NEEDS_HUMAN"}]}},
])
def test_blocker_detection(value):
    assert cm.is_blocker(value)


def test_idle_and_running_are_not_blockers():
    assert not cm.is_blocker({"status": "OK", "result": {"targets": [{"state": "IDLE"}, {"state": "RUNNING"}]}})


def test_router_failure_falls_back_to_the_full_answer(svc, monkeypatch):
    compact, _, _ = svc
    ops = [{"id": "p", "action": "inspect", "targets": PANES}]
    first = batch(compact, ops)

    def broken(*a, **k):
        raise RuntimeError("router bug")
    monkeypatch.setattr(cm, "_route", broken)
    again = batch(compact, ops, since=first["digests"])
    assert again["routes"]["fallback"] == 1 and len(_rows(again)) == 2
    assert not any(r.get("unchanged") for r in _rows(again))


def test_routing_never_makes_extra_calls(svc, monkeypatch):
    compact, _, _ = svc
    calls = []
    real = compact.turn

    def spy(**kw):
        calls.append(kw["action"])
        return real(**kw)
    monkeypatch.setattr(compact, "turn", spy)
    ops = [{"id": "p", "action": "inspect", "targets": PANES}, {"id": "l", "action": "list_sessions"}]
    first = compact._code_mode_turn("batch", {"ops": ops})
    compact._code_mode_turn("batch", {"ops": ops, "since": first["digests"]})
    assert calls == ["inspect", "list_sessions"] * 2


def test_response_cap_drops_row_digests_of_an_undelivered_op(svc, monkeypatch):
    compact, _, _ = svc
    monkeypatch.setattr(cm, "MAX_BATCH_RESPONSE_CHARS", 300)
    out = batch(compact, [{"id": "p", "action": "inspect", "targets": PANES}])
    assert out["ops"][0].get("result_omitted") and not any(k.startswith("p") for k in out["digests"])


# --- compact delta: etag ----------------------------------------------------------

def test_etag_form_replaces_the_digest_map_and_still_reports_changes(svc):
    compact, _, controller = svc
    ops = [{"id": "p", "action": "inspect", "targets": PANES}]
    first = compact.turn(action="batch", args={"ops": ops, "since_etag": None})
    assert "digests" not in first and first["etag"] and first["delta_base"] == "none"
    same = compact.turn(action="batch", args={"ops": ops, "since_etag": first["etag"]})
    assert same["ops"][0].get("unchanged") is True and same["delta_base"] == "known"
    controller.tails["zgh-a"] = "changed"
    changed = compact.turn(action="batch", args={"ops": ops, "since_etag": same["etag"]})
    assert changed["ops"][0]["route"] == "rows" and _rows(changed)[1] == {"target": "zgh-b", "unchanged": True}


def test_a_lost_etag_answer_never_hides_a_change(svc):
    """The client re-sends the etag it actually received; entries are immutable."""
    compact, _, controller = svc
    ops = [{"id": "s", "action": "inspect", "target": "zgh-b"}]
    seen = compact.turn(action="batch", args={"ops": ops, "since_etag": None})["etag"]
    controller.statuses["zgh-b"]["state"] = "RUNNING"
    compact.turn(action="batch", args={"ops": ops, "since_etag": seen})          # this answer is lost
    again = compact.turn(action="batch", args={"ops": ops, "since_etag": seen})
    assert "unchanged" not in again["ops"][0] and "RUNNING" in json.dumps(again["ops"][0])


def test_unknown_or_expired_etag_means_full_answers(svc):
    compact, _, _ = svc
    ops = [{"id": "s", "action": "inspect", "target": "zgh-b"}]
    out = compact.turn(action="batch", args={"ops": ops, "since_etag": "no-such-etag"})
    assert out["delta_base"] == "none" and "result" in out["ops"][0]
    clock = {"t": 0.0}
    cache = cm.DeltaCache(max_entries=2, ttl_seconds=10, clock=lambda: clock["t"])
    a, b, c = cache.put({"x": "1"}), cache.put({"x": "2"}), cache.put({"x": "3"})
    assert cache.get(a) == {} and cache.get(c) == {"x": "3"}                  # LRU bound
    clock["t"] = 11
    assert cache.get(b) == {}                                                  # TTL


def test_etag_and_since_together_are_refused(svc):
    compact, _, _ = svc
    out = compact.turn(action="batch", args={"ops": [{"action": "list_nodes"}], "since": {}, "since_etag": None})
    assert out["error"] == "INVALID_SINCE"


def test_workflow_run_supports_the_etag_form(svc):
    compact, _, _ = svc
    compact.turn(action="workflow_save", args={"name": "w", "ops": [{"id": "l", "action": "inspect",
                                                                     "target": "zgh-b"}]})
    first = compact.turn(action="workflow_run", args={"name": "w", "since_etag": None})
    again = compact.turn(action="workflow_run", args={"name": "w", "since_etag": first["etag"]})
    assert "digests" not in again and again["ops"][0].get("unchanged") is True
