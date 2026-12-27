"""Bare-name resolution latency: fleet listings populate the location cache,
and the unbounded resolve probe fans out instead of listing nodes serially.

Production HP (release-9c04498fae4b, 2026-12-27): terminal_list_sessions
~1s, then terminal_batch_inspect of 8 bare names cold = 14.2s vs 266ms warm.
Each distinct bare name re-listed every node one after another, and a fleet
listing never filled the cache. These tests pin the fix AND the semantics it
must not change (ambiguity, unprobed reporting, NOT_FOUND vs UNKNOWN).
"""
from __future__ import annotations

import time
from typing import Any

import pytest

import terminal_mcp.controller as controller_module
from terminal_mcp.controller import SessionLocation
from tests.test_controller import FakeNodeClient as _BaseFake
from tests.test_controller import _controller, _heartbeat_local, _register_fake_remote
from tests.test_controller import _ListingBrokenClient as _BaseBroken
from tests.test_controller import _SlowListNode as _BaseSlow


class _HealthyProbe:
    """Node health uses execution_probe when present and falls back to
    list_sessions otherwise; give every fake an execution probe so health
    stays ONLINE and list_sessions counts only real resolve/listing calls."""

    def execution_probe(self, timeout_seconds: float = 3.0) -> dict[str, Any]:
        return {"execution_ok": True}


class FakeNodeClient(_HealthyProbe, _BaseFake):
    pass


class _ListingBrokenClient(_HealthyProbe, _BaseBroken):
    pass


class _SlowListNode(_HealthyProbe, _BaseSlow):
    pass


def _list_calls(*clients: FakeNodeClient) -> int:
    return sum(len(client.list_timeouts) for client in clients)


def _reset(*clients: FakeNodeClient) -> None:
    for client in clients:
        client.list_timeouts.clear()


def _fresh(controller, name: str) -> SessionLocation | None:
    entry = controller._session_location_cache.get(name)
    if entry is None:
        return None
    if time.monotonic() - entry.cached_at >= controller.session_cache_ttl_seconds:
        return None
    return entry


# -- (a) resolve probe caches other unambiguous names -----------------------

def test_resolve_probe_caches_other_unambiguous_names(tmp_path):
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    a = FakeNodeClient({"lc-one": {}, "lc-two": {}})
    b = FakeNodeClient({"lc-three": {}})
    _register_fake_remote(controller, "a-node", a)
    _register_fake_remote(controller, "b-node", b)
    _warm(controller)
    _reset(a, b)

    assert controller.resolve_session("lc-one")["node_id"] == "a-node"
    assert _list_calls(a, b) == 2  # one fleet probe
    _reset(a, b)

    assert controller.resolve_session("lc-two") == {"node_id": "a-node", "session": "lc-two"}
    assert controller.resolve_session("lc-three") == {"node_id": "b-node", "session": "lc-three"}
    assert _list_calls(a, b) == 0, "second resolve on the same fleet must not re-list nodes"


# -- (b) duplicate name is never cached and stays AMBIGUOUS -----------------

def test_duplicate_name_is_not_cached_and_still_ambiguous(tmp_path):
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    a = FakeNodeClient({"lc-dup": {}, "lc-solo": {}})
    b = FakeNodeClient({"lc-dup": {}})
    _register_fake_remote(controller, "a-node", a)
    _register_fake_remote(controller, "b-node", b)

    assert controller.resolve_session("lc-solo")["node_id"] == "a-node"
    assert "lc-dup" not in controller._session_location_cache
    result = controller.resolve_session("lc-dup")
    assert result["error"] == "AMBIGUOUS_SESSION"
    assert result["nodes"] == ["a-node", "b-node"]
    assert "lc-dup" not in controller._session_location_cache


def test_resolve_probe_evicts_a_stale_entry_now_seen_on_two_nodes(tmp_path):
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    _register_fake_remote(controller, "a-node", FakeNodeClient({"lc-dup": {}, "lc-solo": {}}))
    _register_fake_remote(controller, "b-node", FakeNodeClient({"lc-dup": {}}))
    controller._session_location_cache["lc-dup"] = SessionLocation(node_id="a-node",
                                                                    cached_at=time.monotonic())

    controller.resolve_session("lc-solo")
    assert "lc-dup" not in controller._session_location_cache
    assert controller.resolve_session("lc-dup")["error"] == "AMBIGUOUS_SESSION"


# -- (c) terminal_list_sessions populates the cache --------------------------

def test_list_sessions_populates_cache_so_resolve_does_not_reprobe(tmp_path):
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    a = FakeNodeClient({"lc-a1": {}, "lc-a2": {}})
    b = FakeNodeClient({"lc-b1": {}, "lc-dup": {}})
    c = FakeNodeClient({"lc-dup": {}})
    broken = _ListingBrokenClient({"lc-hidden": {}})
    _register_fake_remote(controller, "a-node", a)
    _register_fake_remote(controller, "b-node", b)
    _register_fake_remote(controller, "c-node", c)
    _register_fake_remote(controller, "d-broken", broken)
    _warm(controller)
    controller._session_location_cache["lc-dup"] = SessionLocation(node_id="b-node",
                                                                    cached_at=time.monotonic())

    listing = controller.terminal_list_sessions()
    assert {row["name"] for row in listing["sessions"]} >= {"lc-a1", "lc-a2", "lc-b1", "lc-dup"}
    assert [row["node_id"] for row in listing["unreachable_nodes"]] == ["d-broken"]

    assert _fresh(controller, "lc-a1").node_id == "a-node"
    assert _fresh(controller, "lc-b1").node_id == "b-node"
    assert "lc-dup" not in controller._session_location_cache  # stale entry evicted
    assert "lc-hidden" not in controller._session_location_cache  # failed listing proves nothing

    _reset(a, b, c)
    assert controller.resolve_session("lc-a2") == {"node_id": "a-node", "session": "lc-a2"}
    routed = controller.terminal_status("lc-b1")
    assert routed["node_id"] == "b-node"
    assert ("status", "lc-b1") in b.calls
    assert _list_calls(a, b, c) == 0, "resolve after a fleet listing must not re-probe"

    assert controller.resolve_session("lc-dup")["error"] == "AMBIGUOUS_SESSION"


def test_list_sessions_never_caches_from_an_error_shaped_listing(tmp_path):
    class ErrorListing(FakeNodeClient):
        def list_sessions(self, *, timeout_seconds=None):
            return {"error": "TMUX_ERROR", "sessions": [{"name": "lc-err"}]}

    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    _register_fake_remote(controller, "err-node", ErrorListing({"lc-err": {}}))
    controller.terminal_list_sessions()
    assert "lc-err" not in controller._session_location_cache


def test_list_sessions_does_not_evict_on_absence(tmp_path):
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    _register_fake_remote(controller, "a-node", FakeNodeClient({"lc-a1": {}}))
    entry = SessionLocation(node_id="gone-node", cached_at=time.monotonic())
    controller._session_location_cache["lc-elsewhere"] = entry
    controller.terminal_list_sessions()
    assert controller._session_location_cache["lc-elsewhere"] is entry


# -- (d) parallel unbounded probe keeps every outcome -----------------------

def _warm(controller) -> None:
    # Production nodes carry probe history; warm once so the test isolates
    # the listing cost from first-time health probing.
    assert all(node.status == "online" for node in controller.list_nodes())


def test_unbounded_probe_is_parallel_and_keeps_outcomes(tmp_path):
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    _register_fake_remote(controller, "a-slow", _SlowListNode({"lc-target": {}}, delay=0.5))
    _register_fake_remote(controller, "b-slow", _SlowListNode({"lc-other": {}}, delay=0.5))
    _register_fake_remote(controller, "c-slow", _SlowListNode({}, delay=0.5))
    _register_fake_remote(controller, "d-broken", _ListingBrokenClient({"lc-hidden": {}}))
    _warm(controller)

    started = time.monotonic()
    resolved = controller.resolve_session("lc-target")
    elapsed = time.monotonic() - started
    assert resolved == {"node_id": "a-slow", "session": "lc-target"}
    assert elapsed < 3 * 0.5, f"probe was not parallel: {elapsed:.2f}s"  # serial = sum of sleeps

    controller._session_location_cache.clear()
    missing = controller.resolve_session("lc-absent")
    assert missing["error"] == "SESSION_LOCATION_UNKNOWN"
    assert [entry["node_id"] for entry in missing["unprobed_nodes"]] == ["d-broken"]
    assert "session listing failed" in missing["unprobed_nodes"][0]["reason"]


def test_unbounded_probe_never_times_out_a_slow_answering_node(tmp_path, monkeypatch):
    """No new budget in the unbounded path: a node slower than the fleet
    fan-out default still answers and is still probed."""
    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    _register_fake_remote(controller, "a-slow", _SlowListNode({"lc-dup": {}}, delay=0.4))
    _register_fake_remote(controller, "b-fast", FakeNodeClient({"lc-dup": {}}))
    _warm(controller)
    monkeypatch.setattr(controller_module, "DEFAULT_FLEET_FANOUT_BUDGET_SECONDS", 0.05)

    result = controller.resolve_session("lc-dup")
    assert result["error"] == "AMBIGUOUS_SESSION"
    assert result["nodes"] == ["a-slow", "b-fast"]  # node iteration order, not completion order
    assert controller.resolve_session("lc-nowhere")["error"] == "SESSION_NOT_FOUND"


def test_unbounded_probe_still_raises_non_transport_errors(tmp_path):
    class Exploding(FakeNodeClient):
        def list_sessions(self, *, timeout_seconds=None):
            raise RuntimeError("programming error, not a transport failure")

    controller, _service = _controller(tmp_path)
    _heartbeat_local(controller)
    _register_fake_remote(controller, "a-node", FakeNodeClient({}))
    _register_fake_remote(controller, "boom-node", Exploding({}))
    _warm(controller)
    with pytest.raises(RuntimeError):
        controller.resolve_session("lc-anything")


def test_wait_for_all_fanout_ignores_budget():
    def slow() -> Any:
        time.sleep(0.2)
        return "done"

    answers = controller_module._fanout([("a", slow), ("b", lambda: "fast")], budget_seconds=0.01,
                                        label="t", wait_for_all=True)
    assert answers == {"a": (True, "done"), "b": (True, "fast")}
    bounded = controller_module._fanout([("a", slow), ("b", lambda: "fast")], budget_seconds=0.01,
                                        label="t")
    assert bounded["a"][0] is False and isinstance(bounded["a"][1], TimeoutError)
