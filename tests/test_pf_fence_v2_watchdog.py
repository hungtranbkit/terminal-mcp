"""pf-fence-v2 F4: the send deadline gates the FIRST ACTUAL pane write.

Independent Codex reviews of #173:
- at 6f2e3e8 (P1): on the Codex submit-watchdog path the deadline was checked
  before the durable submission record and watchdog bookkeeping, not before the
  injection;
- at d798ad3 (P1): on the pinned text path it was checked before `tmux
  load-buffer`, not before the fenced paste; and an Enter-only recovery (empty
  text) consumed the gate without writing, so its Enter went out unchecked.

The gate now runs inside the fenced tmux write (after load-buffer), is not
consumed by a write that writes nothing, and a timed send without a pin is
refused (SEND_DEADLINE_REQUIRES_PIN) rather than silently ungated.

Fake transports for the watchdog and TmuxClient-ordering tests; the real
suite-private tmux socket for the core tests.
"""
from __future__ import annotations

import subprocess
import time

import pytest

from terminal_mcp.core import TerminalService
from terminal_mcp.grants import SessionGrantStore
from terminal_mcp.models import SessionIdentity
from terminal_mcp.submit_watchdog import VerifiedSubmitWatchdog, WatchdogConfig
from terminal_mcp.tmux import TmuxClient
from tests.conftest import tmux_cmd
from tests.test_codex_paste_settle import PROMPT, ComposerTransport, submit_service
from tests.test_node_agent import _config


class PinnedComposer(ComposerTransport, TmuxClient):
    """The Codex composer fake, speaking the pinned (fenced) write API."""

    def __init__(self, frames):
        ComposerTransport.__init__(self, frames)
        self.info.__dict__.update(tmux_server_pid=4242, tmux_server_start=1700000000)
        self.writes = []

    def send_text_pinned(self, identity, text, *, before_write=None):
        if not text:
            return
        if before_write is not None:
            before_write()
        self.writes.append(("text", text))
        self.send_text("test-paste", text, False)

    def send_keys_pinned(self, identity, keys, *, before_write=None):
        for key in keys:
            if before_write is not None:
                before_write()
            self.writes.append(("key", key))
            self.send_keys("test-paste", [key])


def _watchdog_service(tmp_path, backend):
    service = submit_service(tmp_path, backend)
    service.submit_watchdog = VerifiedSubmitWatchdog(service.submissions, WatchdogConfig(
        poll_interval_seconds=.01, timeout_seconds=.5, max_enter_attempts=2))
    return service


def _instance(service, backend):
    return SessionIdentity.from_session_info(backend.info).instance_token(service.REGISTRY_LOCAL_NODE_ID)


def _send(service, backend, deadline, key="k1", text=PROMPT):
    return service.terminal_send_text("test-paste", text, press_enter=True, idempotency_key=key,
                                      expected_instance=_instance(service, backend), send_deadline=deadline)


# -- Codex watchdog path (review at 6f2e3e8) ----------------------------------

def test_deadline_passing_inside_the_watchdog_before_injection_types_nothing(tmp_path):
    backend = PinnedComposer([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _watchdog_service(tmp_path, backend)
    original = service.submissions.create

    def slow_create(*args, **kwargs):
        time.sleep(0.4)  # the stall between the old gate and the first write
        return original(*args, **kwargs)

    service.submissions.create = slow_create
    result = _send(service, backend, time.time() + 0.2)
    assert result.get("error") == "SEND_DEADLINE_PASSED", result
    assert result["sent"] is False and result["enter_sent"] is False
    assert backend.writes == [] and backend.injections == [] and backend.enters == []


def test_watchdog_path_still_sends_before_the_deadline(tmp_path):
    backend = PinnedComposer([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _watchdog_service(tmp_path, backend)
    result = _send(service, backend, time.time() + 30)
    assert result.get("sent") is True, result
    assert backend.injections == [PROMPT] and len(backend.enters) == 1


def test_enter_after_the_injected_text_is_not_withheld(tmp_path):
    """Only the FIRST write is gated: once the text is typed, Enter follows even
    if the deadline passes meanwhile (withholding it would strand the text)."""
    backend = PinnedComposer([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _watchdog_service(tmp_path, backend)
    original = backend.send_text

    def slow_inject(session, prompt, press_enter):
        original(session, prompt, press_enter)
        time.sleep(0.3)

    backend.send_text = slow_inject
    result = _send(service, backend, time.time() + 0.2)
    assert backend.injections == [PROMPT]
    assert result.get("error") != "SEND_DEADLINE_PASSED", result


def test_a_timed_send_without_a_pin_is_refused_not_ungated(tmp_path):
    backend = ComposerTransport([[f"› [Pasted Content {len(PROMPT)} chars]"]])
    service = _watchdog_service(tmp_path, backend)
    result = service.terminal_send_text("test-paste", PROMPT, press_enter=True, idempotency_key="k-unpinned",
                                        send_deadline=time.time() + 30)
    assert result.get("error") == "SEND_DEADLINE_REQUIRES_PIN", result
    assert backend.injections == [] and backend.enters == []


# -- TmuxClient: the gate sits between load-buffer and the fenced paste --------

IDENTITY = SessionIdentity(name="test-pane", session_id="$1", pane_id="%1", created_epoch=1, pane_pid=123,
                           tmux_server_pid=4242, tmux_server_start=1700000000)


def _recording_tmux(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        out = "TMCP_INSTANCE_WRITE\n" if "if-shell" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")
    monkeypatch.setattr(subprocess, "run", run)
    return TmuxClient(socket_name="test-isolated-order"), calls


def test_pinned_text_gate_runs_after_load_buffer_and_before_the_paste(monkeypatch):
    client, calls = _recording_tmux(monkeypatch)
    order = []
    client.send_text_pinned(IDENTITY, "hello", before_write=lambda: order.append(len(calls)))
    verbs = [next(a for a in argv[3:] if not a.startswith("-")) for argv in calls]
    assert verbs[0] == "load-buffer" and "if-shell" in verbs
    assert order == [1], "the gate ran after load-buffer and before the fenced paste"


def test_a_refusing_gate_means_no_paste(monkeypatch):
    client, calls = _recording_tmux(monkeypatch)

    def refuse():
        raise RuntimeError("deadline")

    with pytest.raises(RuntimeError):
        client.send_text_pinned(IDENTITY, "hello", before_write=refuse)
    assert not any("if-shell" in argv for argv in calls)
    assert any("delete-buffer" in argv for argv in calls), "the loaded buffer is still cleaned up"


def test_empty_text_writes_nothing_and_does_not_consume_the_gate(monkeypatch):
    client, calls = _recording_tmux(monkeypatch)
    order = []
    client.send_text_pinned(IDENTITY, "", before_write=lambda: order.append("gate"))
    assert order == [] and calls == []
    client.send_keys_pinned(IDENTITY, ["Enter"], before_write=lambda: order.append("gate"))
    assert order == ["gate"] and len(calls) == 1


# -- core on the real (suite-private) tmux socket ------------------------------

@pytest.fixture
def terminal(tmp_path):
    service = TerminalService(_config(tmp_path), grants=SessionGrantStore(tmp_path / "grants.db"))
    created = []

    def make(name):
        subprocess.run([*tmux_cmd(), "new-session", "-d", "-s", name, "-x", "200", "-y", "50", "bash", "--norc"],
                       check=True, capture_output=True)
        created.append(name)
        time.sleep(0.3)
        info = service.tmux.get_session(name)
        return SessionIdentity.from_session_info(info).instance_token(service.REGISTRY_LOCAL_NODE_ID)

    service.make = make
    yield service
    for name in created:
        subprocess.run([*tmux_cmd(), "kill-session", "-t", name], check=False, capture_output=True)


def _screen(service, name):
    return "\n".join(service.tmux.capture_lines(name, 40))


def test_load_buffer_stall_across_the_deadline_pastes_nothing(terminal, monkeypatch):
    instance = terminal.make("agent-v2-stall")
    real_run = subprocess.run

    def run(argv, **kwargs):
        if "load-buffer" in argv:
            time.sleep(0.5)  # stalls across the deadline AFTER the old gate
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    out = terminal.terminal_send_text("agent-v2-stall", "printf 'STALL_%s' VIOLATION", press_enter=True,
                                      idempotency_key="stall-1", expected_instance=instance,
                                      send_deadline=time.time() + 0.3)
    monkeypatch.setattr(subprocess, "run", real_run)
    assert out.get("error") == "SEND_DEADLINE_PASSED", out
    time.sleep(0.3)
    assert "STALL_" not in _screen(terminal, "agent-v2-stall")


def test_enter_only_recovery_keeps_the_gate_armed_for_its_enter(terminal, monkeypatch):
    """Recovery = empty text + Enter. The empty text writes nothing, so the
    deadline must still be checked before the Enter (the first real write)."""
    instance = terminal.make("agent-v2-recover")
    # A pending, unsubmitted line in the pane: the "old holder's" composer content.
    terminal.terminal_send_text("agent-v2-recover", "printf 'RECOV_%s' EXECUTED", press_enter=False,
                                idempotency_key="draft", expected_instance=instance)
    time.sleep(0.3)
    real_capture, real_pinned = terminal.tmux.capture_lines, terminal.tmux.send_text_pinned
    after_empty_write = []

    def pinned(*args, **kwargs):
        after_empty_write.append(True)  # the empty text "write" (writes nothing)
        return real_pinned(*args, **kwargs)

    def slow_capture(*args, **kwargs):
        if after_empty_write:
            time.sleep(0.4)  # capture/settle AFTER the empty write, BEFORE the Enter
        return real_capture(*args, **kwargs)

    monkeypatch.setattr(terminal.tmux, "send_text_pinned", pinned)
    monkeypatch.setattr(terminal.tmux, "capture_lines", slow_capture)
    out = terminal.terminal_send_text("agent-v2-recover", "", press_enter=True, idempotency_key="recover-1",
                                      expected_instance=instance, send_deadline=time.time() + 0.25)
    monkeypatch.setattr(terminal.tmux, "capture_lines", real_capture)
    monkeypatch.setattr(terminal.tmux, "send_text_pinned", real_pinned)
    assert after_empty_write, "the stall sits after the empty write"
    time.sleep(0.4)
    assert "RECOV_EXECUTED" not in _screen(terminal, "agent-v2-recover"), out
    assert out.get("enter_sent") is not True, out
