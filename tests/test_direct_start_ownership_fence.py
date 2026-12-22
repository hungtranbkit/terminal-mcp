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
# Production status carries the routed node_id; the rig's registry row for it
# supplies positive disk capacity (disk admission, 9c50a5d). Without it every
# start here is DISK_CAPACITY_BLOCKED before the fence is ever exercised.
NODE = {"node_id": "macbook"}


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
        return {**NODE, "state": "RUNNING", "agent_type": "codex", "exists": True}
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
        {**NODE, "state": "IDLE", "agent_type": "claude", "exists": True})
    assert result is not None, "A delegated after losing the key"
    assert result == seen["b"]["result"]
    assert stored == seen["b"]
    assert controller.send_calls == []


def test_stale_a_non_codex_after_b_delegated_does_not_delegate_again(rig, monkeypatch):
    result, stored, seen, controller = interleave(
        rig, monkeypatch, "nc-delegated", "delegated",
        {**NODE, "state": "IDLE", "agent_type": "claude", "exists": True})
    assert result is not None and result["error"] == "DIRECT_START_OWNERSHIP_LOST"
    assert result["input_sent"] is False and result["dispatched"] is False
    assert stored == seen["b"]
    assert controller.send_calls == []


@pytest.mark.parametrize("b_outcome", ["send", "completed", "delegated"])
def test_stale_a_codex_idle_never_sends(rig, monkeypatch, b_outcome):
    result, stored, seen, controller = interleave(
        rig, monkeypatch, f"cx-{b_outcome}", b_outcome,
        {**NODE, "state": "IDLE", "agent_type": "codex", "exists": True})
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
                        lambda s, t: {**NODE, "state": "IDLE", "agent_type": "claude", "exists": True})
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
            return {**NODE, "state": "RUNNING", "agent_type": "codex", "exists": True}
        if flavour == "mixed" and n % 3 == 1:
            return {"error": "SESSION_NOT_FOUND"}
        if flavour == "mixed" and n % 3 == 2:
            return {**NODE, "state": "IDLE", "agent_type": "claude", "exists": True}
        return {**NODE, "state": "IDLE", "agent_type": "codex", "exists": True}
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
        if key == cache_key:   # the keyed record itself; the nested ":send" key is not it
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
        # truthfully reports TASK_DISPATCHED / START_UNVERIFIED ("do not resend").
        assert len(controller.send_calls) == 1, controller.send_calls
        assert final.get("submission_id") == "sub-1" and "send" in final, final
        assert (final["status"] == "TASK_STARTED"
                or (final["status"] == "TASK_DISPATCHED"
                    and final.get("error") == "EXECUTION_UNVERIFIED"
                    and final.get("dispatched") is True)), final
    assert cas["lost"] >= 1, cas   # the interleaving really happened and was fenced
    assert writes == []            # every keyed write is the atomic claim or a CAS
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


# ---------------------------------------------------------------------------
# Golden SPEC "Atomic Initial Claim" (#164 V1.1). The key must never be
# visible as a bare NULL claim: the claim and the complete PREFLIGHT record
# (digest, generation, timestamps, input_sent=false) commit in ONE SQLite
# transaction, timestamps are taken after the write lock, and a legacy NULL
# claim is never taken over on age alone.
# ---------------------------------------------------------------------------
import contextlib
import sqlite3
from datetime import datetime

from terminal_mcp import audit as audit_module
from terminal_mcp.audit import AuditStore

T0 = 1_900_000_000.0
STALE = compact_tools.DIRECT_START_PREFLIGHT_STALE_SECONDS
CODEX_IDLE = {**NODE, "state": "IDLE", "agent_type": "codex", "exists": True}


@pytest.fixture
def clock(monkeypatch):
    """One fake wall clock for compact_tools (time.time) and audit
    (time.time and datetime.now), so staleness is decided without sleeping."""
    now = [T0]
    monkeypatch.setattr(time, "time", lambda: now[0])

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now[0], tz)
    monkeypatch.setattr(audit_module, "datetime", FakeDatetime)
    return now


def raw_row(terminal, cache_key):
    """Read through an independent connection: what any other process sees."""
    with contextlib.closing(sqlite3.connect(terminal.audit.path, timeout=5)) as connection:
        return connection.execute(
            "SELECT result_json, created_at FROM idempotent_sends WHERE idempotency_key = ?",
            (cache_key,)).fetchone()


def independent(terminal):
    return sqlite3.connect(terminal.audit.path, timeout=5, isolation_level=None)


def pause_after_claim(terminal, monkeypatch, thread_name="A"):
    """Stop thread `thread_name` right after its claim returns, whichever
    claim API the code under test uses."""
    gate = {"paused": threading.Event(), "go": threading.Event()}
    for name in ("claim_idempotency_key", "claim_idempotent_record"):
        real = getattr(terminal.audit, name, None)
        if real is None:
            continue

        def wrapped(*args, _real=real, **kwargs):
            out = _real(*args, **kwargs)
            if threading.current_thread().name == thread_name and not gate["paused"].is_set():
                gate["paused"].set()
                assert gate["go"].wait(10)
            return out
        monkeypatch.setattr(terminal.audit, name, wrapped)
    return gate


def counting_probe(controller, monkeypatch, reply=None):
    probes = []

    def probe(session, timeout_seconds):
        probes.append(session)
        if reply is not None:
            return reply
        return {**NODE, "state": "RUNNING" if controller.send_calls else "IDLE",
                "agent_type": "codex", "exists": True}
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    return probes


def go(tools, request_key, text=TEXT):
    return tools._codex_direct_start(TARGET, text, timeout=1, request_key=request_key)


def test_initial_claim_never_exposes_a_null_row(rig, monkeypatch, clock):
    tools, terminal, controller = rig
    cache_key, digest = keys("atomic")
    counting_probe(controller, monkeypatch, {"error": "SESSION_NOT_FOUND"})
    gate = pause_after_claim(terminal, monkeypatch)
    a = threading.Thread(target=go, args=(tools, "atomic"), name="A")
    a.start()
    try:
        assert gate["paused"].wait(10)
        row = raw_row(terminal, cache_key)
    finally:
        gate["go"].set()
        a.join(10)
    assert row is not None and row[0] is not None, "the claimed key is visible as a bare NULL row"
    saved = json.loads(row[0])
    assert saved["request_digest"] == digest
    pre = saved["result"]
    assert pre["phase"] == "PREFLIGHT" and pre["input_sent"] is False
    assert pre["error"] == "DIRECT_DISPATCH_IN_PROGRESS" and pre["generation"]
    assert pre["preflight_started_at"] == T0


def test_stale_initial_owner_never_overwrites_newer_owner(rig, monkeypatch, clock):
    """Review P1: A claims, stalls past every staleness threshold before its
    first write, B takes the key and starts the task, then A resumes."""
    tools, terminal, controller = rig
    cache_key, _ = keys("gap")
    counting_probe(controller, monkeypatch)
    gate = pause_after_claim(terminal, monkeypatch)
    out = {}
    a = threading.Thread(target=lambda: out.__setitem__("a", go(tools, "gap")), name="A")
    a.start()
    try:
        assert gate["paused"].wait(10)
        clock[0] += STALE + 1
        b = go(tools, "gap")
    finally:
        gate["go"].set()
        a.join(10)
    assert b["status"] == "TASK_STARTED", b
    stored = terminal.audit.get_idempotent_result(cache_key)
    assert stored["result"] == b, "stale initial owner A overwrote B's receipt"
    assert out["a"] == b, "A must answer with the current receipt"
    assert len(controller.send_calls) == 1


def test_claim_timestamps_are_sampled_after_the_write_lock(rig, monkeypatch, clock):
    tools, terminal, controller = rig
    cache_key, _ = keys("late")
    seen = {}

    def probe(session, timeout_seconds):
        seen.setdefault("pre", json.loads(raw_row(terminal, cache_key)[0])["result"])
        return {"error": "SESSION_NOT_FOUND"}
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    connecting = threading.Event()
    real_connect = terminal.audit._connect

    def connect():
        if threading.current_thread().name == "A":
            connecting.set()
        return real_connect()
    monkeypatch.setattr(terminal.audit, "_connect", connect)
    holder = independent(terminal)
    holder.execute("BEGIN IMMEDIATE")
    a = threading.Thread(target=go, args=(tools, "late"), name="A")
    a.start()
    try:
        assert connecting.wait(10)
        threading.Event().wait(0.3)   # A is now waiting on the write lock
        clock[0] += 5
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        a.join(15)
    assert seen["pre"]["preflight_started_at"] == T0 + 5, seen


def test_no_database_lock_is_held_during_probe_or_send(rig, monkeypatch):
    tools, terminal, controller = rig
    free = []

    def write_lock_is_free():
        connection = independent(terminal)
        connection.execute("PRAGMA busy_timeout = 0")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("ROLLBACK")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            connection.close()

    def probe(session, timeout_seconds):
        free.append(("probe", write_lock_is_free()))
        return {**NODE, "state": "RUNNING" if controller.send_calls else "IDLE",
                "agent_type": "codex", "exists": True}
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    real_send = controller.terminal_send_text

    def send(*args, **kwargs):
        free.append(("send", write_lock_is_free()))
        return real_send(*args, **kwargs)
    monkeypatch.setattr(controller, "terminal_send_text", send)
    assert go(tools, "nolock")["status"] == "TASK_STARTED"
    assert free and all(ok for _, ok in free), free
    assert {kind for kind, _ in free} == {"probe", "send"}


@pytest.mark.parametrize("age", [0, 29])
def test_fresh_legacy_null_claim_is_in_progress(rig, monkeypatch, clock, age):
    tools, terminal, controller = rig
    cache_key, _ = keys(f"fresh-null-{age}")
    assert terminal.audit.claim_idempotency_key(cache_key)   # an older writer's bare claim
    before = raw_row(terminal, cache_key)
    clock[0] += age
    probes = counting_probe(controller, monkeypatch)
    result = go(tools, f"fresh-null-{age}")
    assert result["error"] == "DIRECT_DISPATCH_IN_PROGRESS", result
    # Codex review 2026-12-13 round 2 P1: the older writer may already have
    # sent, so this answer must not claim dispatched=False.
    assert result.get("dispatched") is None and result.get("input_sent") is None, result
    assert probes == [] and controller.send_calls == []
    assert raw_row(terminal, cache_key) == before


@pytest.mark.parametrize("age", [31, 3600])
def test_stale_legacy_null_claim_is_held_not_taken_over(rig, monkeypatch, clock, age):
    """No per-record evidence says what the older writer did, so age alone
    never recovers the key: HOLD for an operator, no probe, no send."""
    tools, terminal, controller = rig
    cache_key, _ = keys(f"stale-null-{age}")
    assert terminal.audit.claim_idempotency_key(cache_key)
    before = raw_row(terminal, cache_key)
    clock[0] += age
    probes = counting_probe(controller, monkeypatch)
    result = go(tools, f"stale-null-{age}")
    assert result["error"] == "DIRECT_START_LEGACY_CLAIM_HOLD", result
    assert result.get("input_sent") is not False   # unknown: never claimed as nothing-sent
    assert result["dispatched"] is None            # unknown too (Codex round 2 P1)
    assert probes == [] and controller.send_calls == []
    assert raw_row(terminal, cache_key) == before
    clock[0] += 10 ** 6   # still held however old it gets
    assert go(tools, f"stale-null-{age}")["error"] == "DIRECT_START_LEGACY_CLAIM_HOLD"
    assert controller.send_calls == []


def test_digest_mismatch_at_claim_is_a_conflict(rig, monkeypatch, clock):
    tools, terminal, controller = rig
    cache_key, _ = keys("digest")
    probes = counting_probe(controller, monkeypatch, {"error": "SESSION_NOT_FOUND"})
    assert go(tools, "digest")["error"] == "SESSION_NOT_FOUND"
    before = raw_row(terminal, cache_key)
    probes.clear()
    assert go(tools, "digest", text="another prompt")["error"] == "IDEMPOTENCY_CONFLICT"
    assert probes == [] and controller.send_calls == []
    assert raw_row(terminal, cache_key) == before


def test_digest_is_checked_when_ownership_is_lost(rig, monkeypatch):
    """A loser answers with the current receipt only when it belongs to the
    same request; a foreign record is a conflict, never echoed."""
    tools, terminal, controller = rig
    cache_key, _ = keys("foreign")
    foreign = {"request_digest": "0" * 64, "result": {
        "status": "TASK_STARTED", "dispatched": True, "submission_id": "foreign-sub"}}

    def probe(session, timeout_seconds):
        with contextlib.closing(independent(terminal)) as connection:
            connection.execute("UPDATE idempotent_sends SET result_json = ? WHERE idempotency_key = ?",
                               (json.dumps(foreign), cache_key))
        return CODEX_IDLE
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    result = go(tools, "foreign")
    assert result["error"] == "IDEMPOTENCY_CONFLICT", result
    assert "foreign-sub" not in json.dumps(result)
    assert controller.send_calls == []
    assert json.loads(raw_row(terminal, cache_key)[0]) == foreign


@pytest.mark.parametrize("prior", [
    {"status": "FAILED", "error": "DIRECT_DISPATCH_IN_PROGRESS", "phase": "SEND",
     "input_sent": False, "retryable": True, "preflight_started_at": 0},
    {"status": "TASK_STARTED", "task_state": "RUNNING", "dispatched": True,
     "retryable": True, "input_sent": False, "submission_id": "sub-0"},
    {"status": "FAILED", "error": "DIRECT_DISPATCH_IN_PROGRESS", "phase": "SEND"},
], ids=["send-marked-retryable", "completed-marked-retryable", "send"])
def test_send_or_completed_rows_are_never_reclaimed(rig, monkeypatch, clock, prior):
    tools, terminal, controller = rig
    cache_key, digest = keys("final")
    assert terminal.audit.claim_idempotency_key(cache_key)
    terminal.audit.store_idempotent_result(cache_key, {"request_digest": digest, "result": prior})
    before = raw_row(terminal, cache_key)
    clock[0] += 10 ** 6
    probes = counting_probe(controller, monkeypatch)
    assert go(tools, "final") == prior
    assert probes == [] and controller.send_calls == []
    assert raw_row(terminal, cache_key) == before


def short_lock_timeout(terminal, monkeypatch):
    def connect():
        connection = sqlite3.connect(terminal.audit.path, timeout=0.2)
        connection.row_factory = sqlite3.Row
        return connection
    monkeypatch.setattr(terminal.audit, "_connect", connect)


def assert_claim_failed_closed(result, probes, controller):
    assert result["error"] == "DIRECT_START_CLAIM_UNCERTAIN", result
    assert result["dispatched"] is False and result.get("retryable") is not True
    assert "same idempotency key" in result["next_action"]
    assert probes == [] and controller.send_calls == []


def test_claim_fails_closed_when_the_database_is_locked(rig, monkeypatch):
    tools, terminal, controller = rig
    cache_key, _ = keys("locked")
    probes = counting_probe(controller, monkeypatch)
    short_lock_timeout(terminal, monkeypatch)
    holder = independent(terminal)
    holder.execute("BEGIN IMMEDIATE")
    try:
        result = go(tools, "locked")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert_claim_failed_closed(result, probes, controller)
    assert raw_row(terminal, cache_key) is None
    assert go(tools, "locked")["status"] == "TASK_STARTED"   # same key reconciles
    assert len(controller.send_calls) == 1


@pytest.mark.parametrize("path", ["insert", "reclaim"])
def test_claim_fails_closed_on_a_write_failure(rig, monkeypatch, path):
    tools, terminal, controller = rig
    cache_key, digest = keys(f"write-{path}")
    if path == "reclaim":   # a retryable nothing-sent receipt is waiting
        assert terminal.audit.claim_idempotency_key(cache_key)
        terminal.audit.store_idempotent_result(cache_key, {"request_digest": digest, "result": {
            "status": "FAILED", "error": "SESSION_NOT_FOUND", "phase": "PREFLIGHT",
            "input_sent": False, "retryable": True}})
    before = raw_row(terminal, cache_key)
    probes = counting_probe(controller, monkeypatch)
    event = "INSERT" if path == "insert" else "UPDATE"
    with contextlib.closing(independent(terminal)) as connection:
        connection.execute(f"CREATE TRIGGER inject_failure BEFORE {event} ON idempotent_sends "
                           "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END")
    result = go(tools, f"write-{path}")
    assert_claim_failed_closed(result, probes, controller)
    assert raw_row(terminal, cache_key) == before
    with contextlib.closing(independent(terminal)) as connection:
        connection.execute("DROP TRIGGER inject_failure")
    assert go(tools, f"write-{path}")["status"] == "TASK_STARTED"
    assert len(controller.send_calls) == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_around_claim_commit_fails_closed_and_reconciles_same_key(
        rig, monkeypatch, clock, when):
    tools, terminal, controller = rig
    cache_key, _ = keys(f"crash-{when}")
    probes = counting_probe(controller, monkeypatch)
    real_commit = AuditStore._commit_claim

    def failing_commit(connection):
        if when == "after":
            real_commit(connection)
        raise sqlite3.OperationalError("disk I/O error (injected)")
    monkeypatch.setattr(AuditStore, "_commit_claim", staticmethod(failing_commit))
    assert_claim_failed_closed(go(tools, f"crash-{when}"), probes, controller)
    monkeypatch.setattr(AuditStore, "_commit_claim", staticmethod(real_commit))
    row = raw_row(terminal, cache_key)
    if when == "before":
        assert row is None   # rolled back: nothing was ever visible
        assert go(tools, f"crash-{when}")["status"] == "TASK_STARTED"
    else:
        pre = json.loads(row[0])["result"]
        assert pre["phase"] == "PREFLIGHT" and pre["input_sent"] is False
        assert go(tools, f"crash-{when}")["error"] == "DIRECT_DISPATCH_IN_PROGRESS"
        assert controller.send_calls == []
        clock[0] += STALE + 1   # a crashed owner's PREFLIGHT is recovered by the same key
        assert go(tools, f"crash-{when}")["status"] == "TASK_STARTED"
    assert len(controller.send_calls) == 1


def test_write_failure_before_send_never_sends(rig, monkeypatch):
    tools, terminal, controller = rig
    cache_key, _ = keys("cas-fail")

    def probe(session, timeout_seconds):
        with contextlib.closing(independent(terminal)) as connection:
            connection.execute("CREATE TRIGGER IF NOT EXISTS inject_failure BEFORE UPDATE ON "
                               "idempotent_sends BEGIN SELECT RAISE(ABORT, 'injected'); END")
        return CODEX_IDLE
    monkeypatch.setattr(controller, "terminal_status_bounded", probe)
    result = go(tools, "cas-fail")
    assert result["status"] == "FAILED" and result.get("input_sent") is not True, result
    assert controller.send_calls == []
    assert json.loads(raw_row(terminal, cache_key)[0])["result"]["phase"] == "PREFLIGHT"


def test_write_failure_after_send_never_reports_nothing_sent(rig, monkeypatch):
    tools, terminal, controller = rig
    cache_key, _ = keys("final-fail")
    counting_probe(controller, monkeypatch)
    real_send = controller.terminal_send_text

    def send(*args, **kwargs):
        out = real_send(*args, **kwargs)
        with contextlib.closing(independent(terminal)) as connection:
            connection.execute(
                "CREATE TRIGGER inject_failure BEFORE UPDATE ON idempotent_sends "
                f"WHEN old.idempotency_key = '{cache_key}' "
                "BEGIN SELECT RAISE(ABORT, 'injected'); END")
        return out
    monkeypatch.setattr(controller, "terminal_send_text", send)
    result = go(tools, "final-fail")
    assert len(controller.send_calls) == 1
    assert result.get("input_sent") is not False and result.get("retryable") is not True, result
    # Codex review 2026-12-13 P1: the text reached the terminal, so the answer
    # must not say dispatched=False either (it used to echo the stored SEND
    # pending record); it must say the receipt is uncertain.
    assert result.get("dispatched") is not False, result
    assert result["error"] == "DIRECT_RECEIPT_UNCERTAIN", result
    assert result["status"] == "FAILED" and "do not resend" in result["next_action"].lower()
    assert json.loads(raw_row(terminal, cache_key)[0])["result"]["phase"] == "SEND"


def test_keyless_start_is_unchanged(rig, monkeypatch):
    tools, terminal, controller = rig
    counting_probe(controller, monkeypatch)
    monkeypatch.setattr(terminal.audit, "claim_idempotent_record",
                        lambda *a, **kw: pytest.fail("a keyless start takes no pre-probe claim"),
                        raising=False)
    assert tools._codex_direct_start(TARGET, TEXT, timeout=1, request_key=None)["status"] \
        == "TASK_STARTED"
    assert len(controller.send_calls) == 1


# --- AuditStore.claim_idempotent_record unit level ---------------------------

def test_claim_returns_the_exact_committed_record(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    out = store.claim_idempotent_record(
        "k", lambda state, saved, now, age: {"request_digest": "d", "result": {
            "x": 0.1 + 0.2, "at": now, "state": state}})
    assert out["state"] == "ABSENT" and out["saved"] is None
    with contextlib.closing(sqlite3.connect(store.path)) as connection:
        stored = json.loads(connection.execute("SELECT result_json FROM idempotent_sends").fetchone()[0])
    assert out["committed"] == stored
    assert store.reclaim_idempotent_result("k", out["committed"], {"request_digest": "d", "result": {}})


def test_claim_never_takes_over_a_bare_null_claim(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    assert store.claim_idempotency_key("k")
    with pytest.raises(ValueError):
        store.claim_idempotent_record("k", lambda *a: {"request_digest": "d", "result": {}})
    assert store.get_idempotent_result("k") is None
    out = store.claim_idempotent_record("k", lambda *a: None)
    assert out["state"] == "NULL" and out["committed"] is None and 0 <= out["age"] < 30


def test_concurrent_initial_claims_have_one_winner_and_no_null_window(tmp_path):
    store = AuditStore(tmp_path / "audit.db")
    stop, nulls, reads = threading.Event(), [], [0]

    def watch():
        with contextlib.closing(sqlite3.connect(store.path, timeout=5)) as connection:
            while not stop.is_set():
                row = connection.execute(
                    "SELECT result_json FROM idempotent_sends WHERE idempotency_key = 'k'").fetchone()
                reads[0] += 1
                if row is not None and row[0] is None:
                    nulls.append(row)
    results, lock = [], threading.Lock()

    def claim(n):
        out = store.claim_idempotent_record(
            "k", lambda state, saved, now, age: (
                {"request_digest": "d", "result": {"owner": n}} if state == "ABSENT" else None))
        with lock:
            results.append(out)
    watcher = threading.Thread(target=watch)
    watcher.start()
    threads = [threading.Thread(target=claim, args=(n,)) for n in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    stop.set()
    watcher.join(10)
    winners = [r for r in results if r["committed"] is not None]
    assert len(results) == 16 and len(winners) == 1
    assert all(r["state"] == "RESULT" and r["saved"] == winners[0]["committed"]
               for r in results if r is not winners[0])
    assert nulls == [] and reads[0] > 0
