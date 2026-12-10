"""PR #164 P1 review: a stale preflight owner must never overwrite a newer
owner's receipt, and must never delegate or send after losing the key.

Interleaving under test: call A takes the key (PREFLIGHT, generation gA) and
stalls inside its status probe. Past the stale threshold call B reclaims the
key (PREFLIGHT, generation gB) and advances to SEND, or completes. Then A's
probe returns: with an error, with a non-Codex agent, or with Codex IDLE.
Before the fence A's `finish()` replaced B's SEND/completed receipt with
`retryable=true, input_sent=false`, so a later same-key call could reclaim it
and the receipt falsely said nothing was sent.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time

import pytest

from terminal_mcp import compact_tools
from tests.test_codex_direct_dispatch import rig  # noqa: F401 -- fixture

TARGET, TEXT = "codex", "inert"


def keys(request_key: str) -> tuple[str, str]:
    cache_key = "codex-direct-start:" + hashlib.sha256(request_key.encode()).hexdigest()
    digest = hashlib.sha256(json.dumps([TARGET, TEXT], ensure_ascii=False).encode()).hexdigest()
    return cache_key, digest


def b_send_record(digest: str, saved: dict) -> dict:
    return {"request_digest": digest, "result": {
        **{k: v for k, v in saved["result"].items() if k != "preflight_started_at"},
        "phase": "SEND", "generation": "generation-of-B", "error": "DIRECT_DISPATCH_IN_PROGRESS",
        "status": "FAILED"}}


def b_completed_record(digest: str) -> dict:
    return {"request_digest": digest, "result": {
        "action": "start", "mode": "direct", "session": TARGET, "status": "TASK_STARTED",
        "task_state": "RUNNING", "dispatched": True, "submission_id": "sub-B",
        "next_action": "none"}}


def b_delegated_record(digest: str) -> dict:
    return {"request_digest": digest, "result": {"status": compact_tools.DIRECT_START_DELEGATED}}


def interleave(rig, monkeypatch, request_key: str, b_outcome: str, a_probe_reply: dict):
    """A's first probe is where B reclaims A's stale PREFLIGHT and moves on
    to `b_outcome`; A's probe then returns `a_probe_reply`."""
    tools, terminal, controller = rig
    cache_key, digest = keys(request_key)
    seen = {}

    def probe(session, timeout_seconds):
        if "a" not in seen:
            saved = terminal.audit.get_idempotent_result(cache_key)
            seen["a"] = saved
            assert saved["result"]["phase"] == "PREFLIGHT"
            b_pre = {"request_digest": digest, "result": {
                **saved["result"], "generation": "generation-of-B"}}
            # B: reclaim as stale (CAS), then advance (CAS from its own record).
            assert terminal.audit.reclaim_idempotent_result(cache_key, saved, b_pre)
            nxt = {"send": b_send_record(digest, saved), "completed": b_completed_record(digest),
                   "delegated": b_delegated_record(digest)}[b_outcome]
            assert terminal.audit.reclaim_idempotent_result(cache_key, b_pre, nxt)
            seen["b"] = nxt
            return a_probe_reply
        if "error" in a_probe_reply:
            # A transient error is retried inside A's request: keep failing so
            # A really ends on its error-receipt write.
            return a_probe_reply
        return {"state": "RUNNING", "agent_type": "codex", "exists": True}
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    result = tools._codex_direct_start(TARGET, TEXT, timeout=1, request_key=request_key)
    stored = terminal.audit.get_idempotent_result(cache_key)
    return result, stored, seen, controller


@pytest.mark.parametrize("b_outcome", ["send", "completed"])
@pytest.mark.parametrize("error", ["SESSION_NOT_FOUND", "STATUS_PROBE_TIMEOUT"])
def test_stale_a_error_never_overwrites_b(rig, monkeypatch, b_outcome, error):
    result, stored, seen, controller = interleave(
        rig, monkeypatch, f"err-{b_outcome}-{error}", b_outcome, {"error": error})
    assert stored == seen["b"], "A overwrote B's receipt"
    assert result == seen["b"]["result"]           # A answers with the CURRENT receipt
    assert result.get("retryable") is not True
    assert controller.send_calls == []


@pytest.mark.parametrize("b_outcome", ["send", "completed"])
def test_stale_a_non_codex_never_delegates_or_overwrites(rig, monkeypatch, b_outcome):
    result, stored, seen, controller = interleave(
        rig, monkeypatch, f"nc-{b_outcome}", b_outcome,
        {"state": "IDLE", "agent_type": "claude", "exists": True})
    assert result is not None, "A delegated after losing the key"
    assert result == seen["b"]["result"]
    assert stored == seen["b"]
    assert controller.send_calls == []


def test_stale_a_non_codex_after_b_delegated_does_not_delegate_again(rig, monkeypatch):
    result, stored, seen, controller = interleave(
        rig, monkeypatch, "nc-delegated", "delegated",
        {"state": "IDLE", "agent_type": "claude", "exists": True})
    assert result is not None and result["error"] == "DIRECT_START_OWNERSHIP_LOST"
    assert result["input_sent"] is False and result["dispatched"] is False
    assert stored == seen["b"]
    assert controller.send_calls == []


@pytest.mark.parametrize("b_outcome", ["send", "completed", "delegated"])
def test_stale_a_codex_idle_never_sends(rig, monkeypatch, b_outcome):
    result, stored, seen, controller = interleave(
        rig, monkeypatch, f"cx-{b_outcome}", b_outcome,
        {"state": "IDLE", "agent_type": "codex", "exists": True})
    assert controller.send_calls == []
    assert stored == seen["b"]
    assert result.get("status") != "TASK_STARTED" or result == seen["b"]["result"]


def test_review_repro_newer_send_row_survives_stale_probe_error(rig, monkeypatch):
    """The reviewer's focused check on 905a73db: expected SEND, got PREFLIGHT."""
    _, stored, _, _ = interleave(rig, monkeypatch, "repro", "send",
                                 {"error": "STATUS_PROBE_TIMEOUT"})
    assert stored["result"]["phase"] == "SEND"


def test_owner_that_kept_the_key_still_writes_its_receipts(rig, monkeypatch):
    """No regression: without interference the owner's own CAS chain works,
    for an error receipt, a retry, and a delegation."""
    tools, terminal, controller = rig
    replies = iter([{"error": "SESSION_NOT_FOUND"}])
    monkeypatch.setattr(controller, "terminal_status_bounded", lambda s, t: next(replies))
    first = tools._codex_direct_start(TARGET, TEXT, timeout=1, request_key="own")
    cache_key, _ = keys("own")
    assert first["error"] == "SESSION_NOT_FOUND" and first["retryable"] is True
    assert terminal.audit.get_idempotent_result(cache_key)["result"] == first
    monkeypatch.setattr(controller, "terminal_status_bounded",
                        lambda s, t: {"state": "IDLE", "agent_type": "claude", "exists": True})
    assert tools._codex_direct_start(TARGET, TEXT, timeout=1, request_key="own") is None
    assert terminal.audit.get_idempotent_result(cache_key)["result"]["status"] == \
        compact_tools.DIRECT_START_DELEGATED


def test_each_call_has_its_own_generation(rig, monkeypatch):
    tools, terminal, controller = rig
    gens = []
    cache_key, _ = keys("gen")

    def probe(session, timeout_seconds):
        gens.append(terminal.audit.get_idempotent_result(cache_key)["result"]["generation"])
        return {"error": "SESSION_NOT_FOUND"}
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    tools._codex_direct_start(TARGET, TEXT, timeout=1, request_key="gen")
    tools._codex_direct_start(TARGET, TEXT, timeout=1, request_key="gen")  # retryable re-run
    assert len(gens) == 2 and gens[0] != gens[1]


@pytest.mark.parametrize("flavour", ["mixed", "codex"])
def test_concurrent_same_key_starts_with_stale_reclaim_send_once(rig, monkeypatch, flavour):
    """Real threads, real AuditStore, real _bounded_read. The first probes are
    slow and the stale threshold is tiny, and callers arrive staggered, so
    later calls reclaim earlier PREFLIGHTs while those are still probing, and
    the earlier owners come back with an error, a non-Codex answer or Codex
    IDLE. Exactly one physical send, at least one stale write is refused by
    the fence, and the sender's receipt is never rewritten as nothing-sent."""
    tools, terminal, controller = rig
    tools.monotonic, tools.sleep = time.monotonic, time.sleep
    monkeypatch.setattr(compact_tools, "DIRECT_START_PREFLIGHT_STALE_SECONDS", 0.01)
    lock = threading.Lock()
    counter = {"n": 0}

    def probe(session, timeout_seconds):
        with lock:
            counter["n"] += 1
            n = counter["n"]
            sent = bool(controller.send_calls)
        time.sleep(0.25 if n <= 4 else 0.03)   # early owners stall past the threshold
        if sent:
            return {"state": "RUNNING", "agent_type": "codex", "exists": True}
        if flavour == "mixed" and n % 3 == 1:
            return {"error": "SESSION_NOT_FOUND"}
        if flavour == "mixed" and n % 3 == 2:
            return {"state": "IDLE", "agent_type": "claude", "exists": True}
        return {"state": "IDLE", "agent_type": "codex", "exists": True}
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    real_send = controller.terminal_send_text

    def slow_send(*args, **kwargs):  # the physical send (pane input)
        time.sleep(0.05)
        return real_send(*args, **kwargs)
    monkeypatch.setattr(controller, "terminal_send_text", slow_send)
    real_cas = terminal.audit.reclaim_idempotent_result
    cas = {"won": 0, "lost": 0}

    def counting_cas(*args, **kwargs):
        ok = real_cas(*args, **kwargs)
        with lock:
            cas["won" if ok else "lost"] += 1
        return ok
    monkeypatch.setattr(terminal.audit, "reclaim_idempotent_result", counting_cas)
    cache_key, _ = keys("race")
    writes = []
    real_store = terminal.audit.store_idempotent_result

    def recording_store(key, value):
        writes.append(value["result"])
        return real_store(key, value)
    monkeypatch.setattr(terminal.audit, "store_idempotent_result", recording_store)
    results: list = []

    def call(delay):
        time.sleep(delay)
        for _ in range(4):
            results.append(tools._codex_direct_start(TARGET, TEXT, timeout=2, request_key="race"))
            time.sleep(0.03)
    threads = [threading.Thread(target=call, args=(0.04 * i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    final = terminal.audit.get_idempotent_result(cache_key)["result"]
    assert len(controller.send_calls) <= 1, controller.send_calls
    if flavour == "codex":
        # Exactly one send, and the stored receipt is the SENDER's own final
        # receipt. It is usually TASK_STARTED; when another caller's probe of
        # the same pane holds the reader, the sender cannot observe RUNNING and
        # truthfully reports DIRECT_START_NOT_RUNNING ("do not resend").
        assert len(controller.send_calls) == 1, controller.send_calls
        assert final.get("submission_id") == "sub-1" and "send" in final, final
        assert (final["status"] == "TASK_STARTED"
                or final.get("error") == "DIRECT_START_NOT_RUNNING"), final
    assert cas["lost"] >= 1, cas   # the interleaving really happened and was fenced
    assert len(writes) == 1        # only the very first claim stores without a CAS
    if controller.send_calls:
        assert final.get("input_sent") is not False and final.get("retryable") is not True, final
        assert final.get("phase") != "PREFLIGHT", final
    import collections, os
    if os.environ.get("FENCE_STATS"):
        print("STATS sends=%d probes=%d cas=%s final=%s outcomes=%s" % (
            len(controller.send_calls), counter["n"], cas, final.get("status"),
            dict(collections.Counter(
                (r or {}).get("status", "DELEGATED") + ":" + str((r or {}).get("error"))
                for r in results))))
