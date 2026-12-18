"""P1 #6: idempotency claim / pane lease renewal during a slow send.

Bug (verified on main c0a24fc7): the idempotency claim went stale after
30s and the pane lease expired after 20s, neither renewed, while a send
could legitimately run longer (composer grace alone is config-legal at
30s). A same-key retry then reclaimed the claim and dispatched a second
time, another process could take the pane mid-send, and the slow first
caller's unconditional receipt store overwrote the second caller's
receipt.

Fix: owner-token claim (audit claim_owner) + owner-checked renew and
receipt store, and a bounded heartbeat in core.py renewing claim+lease
while the send is in progress. Time is faked by backdating rows, never
by sleeping out a TTL.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from terminal_mcp import core
from terminal_mcp.audit import AuditStore
from terminal_mcp.bindings import BindingStore
from terminal_mcp.config import AppConfig, InputPolicyConfig, PermissionsConfig
from terminal_mcp.core import TerminalService
from terminal_mcp.lease import PaneLeaseStore


def _backdate_claim(audit: AuditStore, key: str, seconds: float = 120) -> None:
    old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    with audit._connection() as connection:
        connection.execute(
            "UPDATE idempotent_sends SET created_at = ? WHERE idempotency_key = ?",
            (old, key))


def _claim_age(audit: AuditStore, key: str) -> float:
    with audit._connection() as connection:
        row = connection.execute(
            "SELECT created_at FROM idempotent_sends WHERE idempotency_key = ?",
            (key,)).fetchone()
    return time.time() - datetime.fromisoformat(row[0]).timestamp()


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _service(tmp_path) -> TerminalService:
    config = AppConfig(
        PermissionsConfig(True, True), ("test-*",), 200, 100,
        InputPolicyConfig(allowed_session_patterns=("test-*",), max_text_length=2000),
    )
    service = TerminalService(
        config,
        bindings=BindingStore(tmp_path / "bindings.db"),
        audit=AuditStore(tmp_path / "audit.db"),
        leases=PaneLeaseStore(tmp_path / "leases.db"),
    )
    service.resolve_identity = lambda session: None  # lock_key = name:<session>
    return service


# --- audit level: owner-checked renew + settle -----------------------------

def test_claim_renewal_is_owner_checked_and_prevents_stale_reclaim(tmp_path):
    audit = AuditStore(tmp_path / "audit.db")
    assert audit.claim_idempotency_key("k", owner_id="owner-a")
    # A slow send: the claim ages past the 30s stale threshold...
    _backdate_claim(audit, "k")
    # ...but the owner's heartbeat renews it, so a same-key duplicate
    # still cannot reclaim (and therefore cannot dispatch a second time).
    assert audit.renew_idempotency_claim("k", "owner-a") is True
    assert _claim_age(audit, "k") < 5
    assert audit.claim_idempotency_key("k", owner_id="owner-b") is False
    # Nobody else can renew A's claim, and a legacy ownerless claim
    # cannot be renewed at all.
    assert audit.renew_idempotency_claim("k", "owner-b") is False
    assert audit.claim_idempotency_key("legacy")
    assert audit.renew_idempotency_claim("legacy", "owner-a") is False


def test_receipt_store_is_owner_checked_cas_not_overwrite(tmp_path):
    audit = AuditStore(tmp_path / "audit.db")
    assert audit.claim_idempotency_key("k", owner_id="owner-a")
    _backdate_claim(audit, "k")  # A wedged past the stale window
    assert audit.claim_idempotency_key("k", owner_id="owner-b")  # B reclaims
    # A's late store must not settle B's claim...
    assert audit.store_idempotent_result("k", {"from": "A"}, owner_id="owner-a") is False
    assert audit.get_idempotent_result("k") is None
    # ...nor renew it (keeping B's claim fresh is not A's to do).
    assert audit.renew_idempotency_claim("k", "owner-a") is False
    # B settles its own claim; A's even-later store cannot clobber it.
    assert audit.store_idempotent_result("k", {"from": "B"}, owner_id="owner-b") is True
    assert audit.store_idempotent_result("k", {"from": "A-late"}, owner_id="owner-a") is False
    assert audit.get_idempotent_result("k") == {"from": "B"}
    # A settled claim is not renewable.
    assert audit.renew_idempotency_claim("k", "owner-b") is False


def test_claim_owner_migration_upgrades_a_v5_database(tmp_path):
    path = tmp_path / "audit.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE idempotent_sends (idempotency_key TEXT PRIMARY KEY, "
        "result_json TEXT, created_at TEXT NOT NULL)")
    connection.execute(
        "INSERT INTO idempotent_sends VALUES ('old', NULL, ?)",
        ((datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(),))
    connection.execute("PRAGMA user_version = 5")
    connection.commit()
    connection.close()

    audit = AuditStore(path)  # applies migration 6
    with audit._connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        columns = {row[1] for row in conn.execute("PRAGMA table_info(idempotent_sends)")}
    assert "claim_owner" in columns
    # The pre-existing stale NULL claim is reclaimable exactly as before,
    # now with an owner that can renew and settle it.
    assert audit.claim_idempotency_key("old", owner_id="owner-a")
    assert audit.renew_idempotency_claim("old", "owner-a") is True
    assert audit.store_idempotent_result("old", {"ok": True}, owner_id="owner-a") is True
    assert audit.get_idempotent_result("old") == {"ok": True}


# --- core level: slow send, duplicate must not dispatch twice -------------

def test_slow_send_renews_claim_and_lease_duplicate_gets_in_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "PANE_LEASE_RENEW_INTERVAL_SECONDS", 0.05)
    service = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow_locked(session, text, press_enter, *, correlation_id, prompt_response=False):
        calls.append(correlation_id)
        entered.set()
        assert release.wait(timeout=10)
        return {"session": session, "sent": True, "enter_sent": True,
                "press_enter": press_enter, "correlation_id": correlation_id,
                "delivery_state": "SUBMIT_CONFIRMED"}

    service._send_text_and_verify_locked = slow_locked
    outcome: dict = {}
    thread = threading.Thread(target=lambda: outcome.update(
        service._send_text_and_verify("test-slow", "hi", True, idempotency_key="slow-key")))
    thread.start()
    try:
        assert entered.wait(timeout=5)
        # Simulate >30s of send time (fake clock): claim stale, lease
        # about to expire. The heartbeat must renew both.
        _backdate_claim(service.audit, "slow-key")
        soon = (datetime.now(timezone.utc) + timedelta(seconds=0.12)).isoformat()
        with service.leases._connection() as connection:
            connection.execute(
                "UPDATE pane_leases SET expires_at = ? WHERE pane_key = 'name:test-slow'",
                (soon,))
        assert _wait_until(lambda: _claim_age(service.audit, "slow-key") < 5)
        assert _wait_until(
            lambda: datetime.fromisoformat(
                service.leases.holder("name:test-slow")["expires_at"]).timestamp()
            > time.time() + 10)
        # Duplicate same-key during the slow send: in-progress, no dispatch.
        duplicate = service._send_text_and_verify(
            "test-slow", "hi", True, idempotency_key="slow-key")
        assert duplicate["error"] == "DUPLICATE_IN_PROGRESS"
        # And no other process can take the pane mid-send.
        assert service.leases.acquire("name:test-slow", "other-owner") is False
        assert len(calls) == 1
    finally:
        release.set()
        thread.join(timeout=10)
    assert outcome["sent"] is True
    assert "idempotency_receipt_stored" not in outcome
    # A later retry replays the original receipt; still exactly one dispatch.
    replay = service._send_text_and_verify("test-slow", "hi", True, idempotency_key="slow-key")
    assert replay == outcome
    assert len(calls) == 1


def test_heartbeat_is_bounded_and_late_receipt_cannot_clobber(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "PANE_LEASE_RENEW_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(core, "PANE_LEASE_RENEW_MAX_SECONDS", 0.12)
    service = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def wedged_locked(session, text, press_enter, *, correlation_id, prompt_response=False):
        entered.set()
        assert release.wait(timeout=10)
        return {"session": session, "sent": True, "enter_sent": True,
                "press_enter": press_enter, "correlation_id": correlation_id,
                "delivery_state": "SUBMIT_CONFIRMED"}

    service._send_text_and_verify_locked = wedged_locked
    outcome: dict = {}
    thread = threading.Thread(target=lambda: outcome.update(
        service._send_text_and_verify("test-wedged", "hi", True, idempotency_key="wedged-key")))
    thread.start()
    try:
        assert entered.wait(timeout=5)
        time.sleep(0.5)  # heartbeat bound (0.12s) has passed; renewal stopped
        _backdate_claim(service.audit, "wedged-key")
        time.sleep(0.2)  # several intervals: nothing renews it any more
        assert _claim_age(service.audit, "wedged-key") > 30
        # Crash/wedge recovery still works: a newer caller reclaims.
        assert service.audit.claim_idempotency_key("wedged-key", owner_id="owner-b")
    finally:
        release.set()
        thread.join(timeout=10)
    # The wedged caller's receipt store lost the CAS and says so; the
    # newer owner's claim is untouched and settles normally.
    assert outcome["idempotency_receipt_stored"] is False
    assert service.audit.get_idempotent_result("wedged-key") is None
    assert service.audit.store_idempotent_result(
        "wedged-key", {"from": "B"}, owner_id="owner-b") is True
    assert service.audit.get_idempotent_result("wedged-key") == {"from": "B"}


def test_send_keys_lease_is_renewed_during_verified_enter(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "PANE_LEASE_RENEW_INTERVAL_SECONDS", 0.05)
    service = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def slow_enter(session, keys, *, correlation_id):
        entered.set()
        assert release.wait(timeout=10)
        return {"session": session, "sent": True, "keys": keys,
                "correlation_id": correlation_id}

    service._send_enter_key_verified_locked = slow_enter
    outcome: dict = {}
    thread = threading.Thread(target=lambda: outcome.update(
        service._send_keys_leased("test-keys", ["Enter"])))
    thread.start()
    try:
        assert entered.wait(timeout=5)
        soon = (datetime.now(timezone.utc) + timedelta(seconds=0.12)).isoformat()
        with service.leases._connection() as connection:
            connection.execute(
                "UPDATE pane_leases SET expires_at = ? WHERE pane_key = 'name:test-keys'",
                (soon,))
        assert _wait_until(
            lambda: datetime.fromisoformat(
                service.leases.holder("name:test-keys")["expires_at"]).timestamp()
            > time.time() + 10)
        assert service.leases.acquire("name:test-keys", "other-owner") is False
    finally:
        release.set()
        thread.join(timeout=10)
    assert outcome["sent"] is True
    assert service.leases.holder("name:test-keys") is None  # released as before
