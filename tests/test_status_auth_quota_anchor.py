"""Auth/quota notices are recognised only as CLI rows, never in agent prose.

Regression for the 2026-12-19 post-merge audit P1-1 (#201): the auth/quota
WAIT_PATTERNS were unanchored, so an agent's own sentence in the last four
rows ("...return 401 'Authentication required - please sign in'") classified
an idle Codex pane, and even a RUNNING Claude pane, as WAITING_INPUT with
input_required=True. That refused guarded dispatch (DIRECT_TARGET_NOT_IDLE)
and parked supervised tasks in WAITING_INPUT: the "unexpected input block".
"""
from __future__ import annotations

import pytest

from terminal_mcp.models import SessionInfo
from terminal_mcp.status import classify_status, detect_waiting_input


def info(command):
    return SessionInfo("t", False, 1, 1, 999_990, 123, command, False)


# Shapes from the audit repro (review-A/repro/test_agA_status.py).
CODEX_IDLE_AFTER_AUTH_PROSE = (
    "› fix the login page\n"
    "• Updated api/auth.py: unauthenticated requests now return 401 "
    "'Authentication required - please sign in'.\n"
    "─ Worked for 2m 10s ─\n"
    "› \n"
    "  ? for shortcuts                                   92% context left\n"
)
CODEX_IDLE_AFTER_QUOTA_PROSE = (
    "› explain the 429 handler\n"
    "• When the upstream says usage limit reached, the client backs off and will try again later.\n"
    "─ Worked for 12s ─\n"
    "› \n"
    "  ? for shortcuts                                   92% context left\n"
)
CLAUDE_RUNNING_WITH_PROSE = (
    "⏺ Wiring the weekly usage limit banner (resets Monday) into the dashboard\n"
    "✶ Compiling… (12s · esc to interrupt)\n"
    "> \n"
    "  ⏵⏵ auto mode on\n"
)


@pytest.mark.parametrize("pane", [CODEX_IDLE_AFTER_AUTH_PROSE, CODEX_IDLE_AFTER_QUOTA_PROSE])
def test_codex_prose_about_auth_or_quota_is_not_waiting_input(pane):
    state, required, reason = classify_status(info("codex"), pane, now=1_000_000)
    assert state != "WAITING_INPUT" and required is False, reason


def test_running_claude_with_quota_prose_stays_running():
    state, required, reason = classify_status(info("claude"), CLAUDE_RUNNING_WITH_PROSE, now=1_000_000)
    assert state == "RUNNING" and required is False, reason


@pytest.mark.parametrize("bullet", ["•", "⏺", "●", "-", "*", "> "])
@pytest.mark.parametrize("prose", [
    "The API answers 'Authentication required, please sign in' on 401.",
    "Docs: usage limit reached means the SDK will try again later.",
    "Banner text: weekly usage limit (resets Monday).",
    "If usage limit reached, try again after reset.",
])
def test_fault_injection_prose_bullets_never_wait(bullet, prose):
    # Agent prose glyphs in front of the notice wording: never a dialog.
    waiting, why = detect_waiting_input(f"{bullet} {prose}\n› ", command="codex")
    assert not waiting, why


@pytest.mark.parametrize("row", [
    # #201's own positive fixtures (must keep working).
    "Usage limit reached; try again when your weekly usage resets",
    # CLI notice rows with a notice glyph or indentation.
    "■ Usage limit reached. Try again at 5:00 PM (resets weekly).",
    "  ⎿  Usage limit reached · resets 5pm",
    "⚠ Weekly usage limit reached, resets Mon 09:00",
    "│ Authentication required. Please sign in to continue.",
    "Authentication required — run /login to log in",
    # Provider-prefixed notices (independent review P2).
    "  ⎿  Claude usage limit reached · resets 5pm",
    "⚠ Claude AI usage limit reached, try again at 17:00",
    "■ Codex usage limit reached. Try again in 2 hours.",
])
def test_cli_notice_rows_are_still_waiting_input(row):
    waiting, why = detect_waiting_input(f"{row}\n› ", command="claude")
    assert waiting, row


def test_browser_code_dialog_unchanged():
    waiting, _ = detect_waiting_input(
        "Open https://example.test\nEnter the code from your browser to sign in", command="codex")
    assert waiting


@pytest.mark.parametrize("row", [
    # Independent review P3: a bullet DIRECTLY in front of the exact notice
    # wording is still agent prose (quoting or paraphrasing), never a dialog.
    "• Authentication required. Please sign in.",
    "⏺ Weekly usage limit reached, resets Monday.",
    "● Usage limit reached. Try again tomorrow.",
    "• Claude usage limit reached · resets 5pm",
])
def test_bullet_led_notice_wording_is_prose_not_a_dialog(row):
    waiting, why = detect_waiting_input(f"{row}\n› ", command="codex")
    assert not waiting, why


def test_wrapped_prose_continuation_with_provider_word_is_not_a_dialog():
    """Independent re-review P2: the wrapped second row of agent prose loses
    its bullet; a provider name at its start must not make it a notice."""
    pane = ("• I updated the troubleshooting guide to explain what happens when the\n"
            "  Codex weekly usage limit resets on Monday.\n"
            "› ")
    waiting, why = detect_waiting_input(pane, command="codex")
    assert not waiting, why
    waiting, why = detect_waiting_input(
        "• Docs now say what happens when\n  Claude usage limit reached, try again later.\n› ",
        command="claude")
    assert not waiting, why


def test_documented_residual_bare_notice_wording_on_a_wrapped_row():
    """Known, accepted residual (narrower than #201): a wrapped prose row
    that BEGINS with the bare notice wording is indistinguishable from the
    CLI's own unglyphed notice row. Pinned so a future change is deliberate."""
    waiting, _ = detect_waiting_input(
        "• The client backs off when\n  usage limit reached and will try again.\n› ", command="codex")
    assert waiting
