"""Rescope of PR #95: spaced DONE marker + Codex menu/trust-modal detection.

Detection only. Nothing in this slice registers folder trust (no
codex_trust / trust_level writes), answers a trust/update modal, or selects
an update. The two pane fixtures are the real codex-cli 0.162.0 captures
from #95 (trust modal hard-wrapped at 120 columns; update menu at 80).
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_mcp import adapters, status
from terminal_mcp.direct_task import completion_instruction, continuation_prompt, find_marker

FIXTURES = Path(__file__).parent / "fixtures"
TRUST = (FIXTURES / "codex_0162_folder_trust_worktree_120col.txt").read_text()
UPDATE = (FIXTURES / "codex_0162_update_menu_80col.txt").read_text()
TASK_ID = "dt_9907a6a3c68f445b"


# -- spaced completion marker -------------------------------------------------

@pytest.mark.parametrize("line", [
    f"• TMCP-DONE: {TASK_ID}",           # the exact line Codex printed live
    f"TMCP-DONE:{TASK_ID}",
    f"● TMCP-DONE:\t{TASK_ID}",
    f"  TMCP-DONE:   {TASK_ID}  ",
])
def test_done_marker_accepts_whitespace_after_colon(line):
    assert find_marker(f"work\n{line}\n", TASK_ID) == ("DONE", "")


def test_blocked_marker_with_space_keeps_reason():
    out = f"• TMCP-BLOCKED: {TASK_ID} authenticated Cloudflare Access session\n  required\n"
    assert find_marker(out, TASK_ID) == (
        "BLOCKED", "authenticated Cloudflare Access session required")


@pytest.mark.parametrize("line", [
    f"TMCP-DONE: {TASK_ID}0",            # a longer id is a different task
    f"TMCP-DONE:\n{TASK_ID}",            # the id on another row is prose
    f"> TMCP-DONE: {TASK_ID}",           # a composer echo is never a marker
    f"TMCP-DONE: dt_0000000000000000",   # another task's marker
])
def test_marker_still_rejects_non_markers(line):
    assert find_marker(line, TASK_ID) is None


def test_instructions_echoed_in_the_pane_never_complete_the_task():
    echoed = completion_instruction(TASK_ID) + "\n" + continuation_prompt(TASK_ID, 6, 6)
    assert find_marker(echoed, TASK_ID) is None


# -- wrapped folder-trust modal: detection only, never answered ---------------

def test_wrapped_codex_folder_trust_modal_is_waiting_input():
    lines = TRUST.splitlines()
    assert adapters.codex_folder_trust_prompt(lines)
    waiting, reason = status.detect_waiting_input(TRUST)
    assert waiting and reason.startswith("CODEX_FOLDER_TRUST")
    info = SimpleNamespace(pane_current_command="codex", pane_dead=False, activity_epoch=0)
    assert status.classify_status(info, TRUST, now=10)[0] == "WAITING_INPUT"
    adapter = adapters.CodexAdapter()
    assert adapter.identify_target_state(lines) == adapters.TARGET_WAITING
    # Neither a task submit nor Enter-only recovery may answer the modal.
    assert adapter.can_submit_now(lines) is False
    assert adapter.safe_recovery_allowed(lines) is False


def test_folder_trust_modal_is_not_auto_accepted_at_startup():
    from terminal_mcp.lifecycle import _authorized_startup_step, _codex_readiness
    assert _codex_readiness(TRUST.splitlines()) == ("BLOCKED", "CODEX_TRUST_PROMPT")
    assert _authorized_startup_step(TRUST.splitlines()) is None


# -- Codex update menu: detection only, never selected ------------------------

def test_codex_update_menu_is_waiting_input_not_unknown():
    lines = UPDATE.splitlines()
    assert adapters.codex_update_menu(lines)
    waiting, reason = status.detect_waiting_input(UPDATE)
    assert waiting and reason.startswith("CODEX_UPDATE_MENU")
    info = SimpleNamespace(pane_current_command="codex", pane_dead=False, activity_epoch=0)
    state, input_required, _ = status.classify_status(info, UPDATE, now=3)
    assert (state, input_required) == ("WAITING_INPUT", True)
    adapter = adapters.CodexAdapter()
    assert adapter.identify_target_state(lines) == adapters.TARGET_WAITING
    assert adapter.can_submit_now(lines) is False
    assert adapter.safe_recovery_allowed(lines) is False


# -- false positives: scrollback and prose ------------------------------------

@pytest.mark.parametrize("pane", [TRUST, UPDATE])
def test_answered_menu_left_in_scrollback_is_not_a_live_prompt(pane):
    answered = pane + "\n".join(["• Ran the task"] + ["  ok"] * 20
                                 + ["› Ask Codex to do anything"])
    assert not adapters.codex_folder_trust_prompt(answered.splitlines())
    assert not adapters.codex_update_menu(answered.splitlines())
    assert status.detect_waiting_input(answered)[0] is False
    assert adapters.CodexAdapter().identify_target_state(
        answered.splitlines()) == adapters.TARGET_COMPOSER


@pytest.mark.parametrize("lines", [
    ["Trust this folder?"],                                        # title alone
    ["Trust and continue", "Quit"],                                # no trust context
    ["Folder settings can run code automatically", "quite sure"],  # no menu choices
    ["Update available"],                                          # title alone
    ["Update available", "1. Update now", "2. Skip"],              # no esc chrome
    ["we discussed whether to update now or skip it"],             # prose
])
def test_partial_menus_and_prose_are_not_prompts(lines):
    assert not adapters.codex_folder_trust_prompt(lines)
    assert not adapters.codex_update_menu(lines)
