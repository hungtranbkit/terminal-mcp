"""pf-fence-v2 F4 on the Codex submit-watchdog path (Codex review of #173 at 6f2e3e8, P1).

The deadline was checked BEFORE `_verified_codex_submit_locked`, but that path
first creates a durable submission record and runs watchdog bookkeeping, and
only then injects into the pane. A stall in between (slow database, GC, a
paused process) let the first pane write land after the deadline. The gate now
runs immediately before the first pane write inside the watchdog path.

Fake transport (no tmux), disposable audit/submission stores.
"""
from __future__ import annotations

import time

from terminal_mcp.submit_watchdog import VerifiedSubmitWatchdog, WatchdogConfig
from tests.test_codex_paste_settle import PROMPT, ComposerTransport, submit_service


def _service(tmp_path, backend):
    service = submit_service(tmp_path, backend)
    service.submit_watchdog = VerifiedSubmitWatchdog(service.submissions, WatchdogConfig(
        poll_interval_seconds=.01, timeout_seconds=.5, max_enter_attempts=2))
    return service


def _send(service, deadline, key="k1"):
    return service.terminal_send_text("test-paste", PROMPT, press_enter=True, idempotency_key=key,
                             send_deadline=deadline)


def test_deadline_passing_inside_the_watchdog_before_injection_types_nothing(tmp_path):
    backend = ComposerTransport([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _service(tmp_path, backend)
    original = service.submissions.create

    def slow_create(*args, **kwargs):
        time.sleep(0.4)  # the stall between the old gate and the first write
        return original(*args, **kwargs)

    service.submissions.create = slow_create
    result = _send(service, time.time() + 0.2)
    assert result.get("error") == "SEND_DEADLINE_PASSED", result
    assert result["sent"] is False and result["enter_sent"] is False
    assert backend.injections == [] and backend.enters == []


def test_watchdog_path_still_sends_before_the_deadline(tmp_path):
    backend = ComposerTransport([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _service(tmp_path, backend)
    result = _send(service, time.time() + 30)
    assert result.get("sent") is True, result
    assert backend.injections == [PROMPT] and len(backend.enters) == 1


def test_enter_after_the_injected_text_is_not_withheld(tmp_path):
    """Only the FIRST write is gated: once the text is typed, Enter follows even
    if the deadline passes meanwhile (withholding it would strand the text)."""
    backend = ComposerTransport([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _service(tmp_path, backend)
    original = backend.send_text

    def slow_inject(session, prompt, press_enter):
        original(session, prompt, press_enter)
        time.sleep(0.3)

    backend.send_text = slow_inject
    result = _send(service, time.time() + 0.2)
    assert backend.injections == [PROMPT]
    assert result.get("error") != "SEND_DEADLINE_PASSED", result
