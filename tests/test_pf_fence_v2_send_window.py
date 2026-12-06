"""pf-fence-v2 F4: the post-gate write window must fit the send budget.

Only the FIRST pane write of a timed send is gated; the same send's later
Enters (the Codex verified path's per-run attempts) follow it. The takeover
grace G >= 2*skew + send_budget covers a write after the gate only up to
send_budget. The repo's own config.yaml sets submit.codex.max_enter_attempts
6: 6 x (5.0 + 0.4) = 32.4 s > 25 s. Such a timed send is now refused before
any write (SEND_WINDOW_EXCEEDS_BUDGET), on the real suite-private tmux.
"""
from __future__ import annotations

import dataclasses
import subprocess
import time

import pytest

from terminal_mcp.config import SubmitConfig, SubmitProfile, load_config
from terminal_mcp.core import TerminalService
from terminal_mcp.grants import SessionGrantStore
from terminal_mcp.models import SessionIdentity
from tests.conftest import tmux_cmd
from tests.test_node_agent import _config


def _service(tmp_path, *, codex_attempts=None):
    config = _config(tmp_path)
    if codex_attempts is not None:
        config = dataclasses.replace(config, submit=SubmitConfig(
            codex=SubmitProfile(max_enter_attempts=codex_attempts)))
    return TerminalService(config, grants=SessionGrantStore(tmp_path / "g.db"))


def test_default_windows_fit_the_budget(tmp_path):
    service = _service(tmp_path)
    assert service.post_gate_write_window_seconds("codex") == pytest.approx(2 * 5.4)
    assert service.post_gate_write_window_seconds("claude") < 25
    assert service.post_gate_write_window_seconds("generic") < 25


def test_repo_config_codex_profile_exceeds_the_budget():
    config = load_config("config.yaml")
    assert config.submit.codex.max_enter_attempts == 6
    service = TerminalService.__new__(TerminalService)
    service.config = config
    from terminal_mcp.submit_watchdog import VerifiedSubmitWatchdog, WatchdogConfig
    wd = config.submit_watchdog
    service.submit_watchdog = VerifiedSubmitWatchdog(None, WatchdogConfig(
        poll_interval_seconds=wd.poll_interval_seconds, timeout_seconds=wd.timeout_seconds,
        max_enter_attempts=wd.max_enter_attempts, max_total_enters=wd.max_total_enters,
        retry_agent_types=wd.retry_agent_types))
    window = service.post_gate_write_window_seconds("codex")
    assert window == pytest.approx(6 * 5.4) and window > 25


@pytest.fixture
def pane(tmp_path):
    created = []

    def make(service, name):
        subprocess.run([*tmux_cmd(), "new-session", "-d", "-s", name, "-x", "200", "-y", "50", "bash", "--norc"],
                       check=True, capture_output=True)
        created.append(name)
        time.sleep(0.3)
        info = service.tmux.get_session(name)
        return SessionIdentity.from_session_info(info).instance_token(service.REGISTRY_LOCAL_NODE_ID)

    yield make
    for name in created:
        subprocess.run([*tmux_cmd(), "kill-session", "-t", name], check=False, capture_output=True)


def test_timed_send_with_a_window_beyond_the_budget_types_nothing(tmp_path, pane, monkeypatch):
    service = _service(tmp_path)
    instance = pane(service, "agent-v2-window")
    monkeypatch.setattr(service, "post_gate_write_window_seconds", lambda agent: 32.4)
    out = service.terminal_send_text("agent-v2-window", "printf 'WIN_%s' VIOLATION", press_enter=True,
                                     idempotency_key="w1", expected_instance=instance,
                                     send_deadline=time.time() + 60)
    assert out["error"] == "SEND_WINDOW_EXCEEDS_BUDGET" and out["sent"] is False, out
    time.sleep(0.3)
    assert "WIN_" not in "\n".join(service.tmux.capture_lines("agent-v2-window", 40))


def test_untimed_sends_are_unaffected_and_timed_sends_within_budget_proceed(tmp_path, pane, monkeypatch):
    service = _service(tmp_path)
    instance = pane(service, "agent-v2-ok")
    monkeypatch.setattr(service, "post_gate_write_window_seconds", lambda agent: 32.4)
    untimed = service.terminal_send_text("agent-v2-ok", "printf 'UNTIMED_%s' OK", press_enter=True,
                                         idempotency_key="u1", expected_instance=instance)
    assert untimed.get("error") is None, untimed
    monkeypatch.setattr(service, "post_gate_write_window_seconds", lambda agent: 10.8)
    timed = service.terminal_send_text("agent-v2-ok", "printf 'TIMED_%s' OK", press_enter=True,
                                       idempotency_key="t1", expected_instance=instance,
                                       send_deadline=time.time() + 60)
    assert timed.get("error") is None and timed.get("sent") is True, timed


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "x"])
def test_invalid_budget_override_refuses_timed_sends(tmp_path, pane, monkeypatch, raw):
    monkeypatch.setenv("TERMINAL_MCP_PF_FENCE_SEND_BUDGET", raw)
    service = _service(tmp_path)
    instance = pane(service, "agent-v2-bad")
    out = service.terminal_send_text("agent-v2-bad", "printf 'BAD_%s' X", press_enter=True,
                                     idempotency_key="b1", expected_instance=instance,
                                     send_deadline=time.time() + 60)
    assert out["error"] == "SEND_WINDOW_EXCEEDS_BUDGET", out


# -- Codex review of #173 at 463281e: the bound must hold for the path actually used ---------

def test_watchdog_disabled_codex_window_is_the_legacy_path(tmp_path):
    from terminal_mcp.config import SubmitWatchdogConfig
    config = _config(tmp_path)
    config = dataclasses.replace(config, submit=SubmitConfig(codex=SubmitProfile(
        max_enter_attempts=4, enter_interval_ms=4000, composer_grace_ms=3000)),
        submit_watchdog=SubmitWatchdogConfig(enabled=False, timeout_seconds=0.5, poll_interval_seconds=0.1))
    service = TerminalService(config, grants=SessionGrantStore(tmp_path / "g.db"))
    window = service.post_gate_write_window_seconds("codex")
    assert window > 25, window  # 4 x (2 x 4 s + 3 s) + 6 s, not 4 x 0.6 s


def test_every_later_write_is_fenced_at_deadline_plus_budget(tmp_path, pane, monkeypatch):
    """Whatever the path's timing, an Enter that would land past
    send_deadline + send_budget is withheld (point-of-write fence)."""
    monkeypatch.setenv("TERMINAL_MCP_PF_FENCE_SEND_BUDGET", "0.5")
    service = _service(tmp_path)
    instance = pane(service, "agent-v2-late")
    monkeypatch.setattr(service, "post_gate_write_window_seconds", lambda agent: 0.1)
    real = service.tmux.send_text_pinned

    def slow_after_text(identity, text, **kw):
        real(identity, text, **kw)
        time.sleep(1.2)  # the process stalls between the text and its Enter

    monkeypatch.setattr(service.tmux, "send_text_pinned", slow_after_text)
    out = service.terminal_send_text("agent-v2-late", "printf 'LATE_%s' VIOLATION", press_enter=True,
                                     idempotency_key="l1", expected_instance=instance,
                                     send_deadline=time.time() + 0.3)
    assert out["error"] == "SEND_WINDOW_EXPIRED" and out["enter_sent"] is None, out
    time.sleep(0.5)
    assert "LATE_VIOLATION" not in "\n".join(service.tmux.capture_lines("agent-v2-late", 40))
