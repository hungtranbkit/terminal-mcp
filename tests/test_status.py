import pytest

from terminal_mcp.models import SessionInfo
from terminal_mcp.status import (
    classify_status,
    classify_supervisor_state,
    detect_agent_ui_state,
    detect_waiting_input,
    parse_completion_marker,
    shell_prompt_is_back,
    verify_completion_marker,
)


def info(command="bash", activity=100, dead=False):
    return SessionInfo("test-x", False, 1, 1, activity, 123, command, dead)


def test_waiting_prompt_near_bottom():
    waiting, reason = detect_waiting_input("work\nDo you want to continue? [y/N]")
    assert waiting
    assert "matched" in reason


@pytest.mark.parametrize("historical_output", [
    "Do you want to continue? [y/N]",
    "⏵⏵ esc to interrupt · working",
])
def test_dead_pane_status_ignores_historical_prompt_and_busy_footer(historical_output):
    state, input_required, reason = classify_status(
        info("codex", activity=0, dead=True), historical_output, now=10_000)

    assert state == "UNKNOWN"
    assert input_required is False
    assert "pane is dead" in reason
    assert "outcome is unknown" in reason


def test_live_pane_permission_prompt_still_requires_owner_input():
    state, input_required, _reason = classify_status(
        info("codex", activity=0, dead=False),
        "Do you want to continue? [y/N]", now=10_000)

    assert (state, input_required) == ("WAITING_INPUT", True)


def test_missing_pane_output_does_not_infer_dead_or_completion():
    state, input_required, _reason = classify_status(
        info("codex", activity=0, dead=False), "", now=10_000)

    assert state == "UNKNOWN"
    assert input_required is False


CODEX_RATE_LIMIT_MENU = "\n".join((
    "Approaching rate limits",
    "Switch to gpt-6-luna for lower credit usage?",
    "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier",
    "   tasks.",
    "2. Keep current model",
    "3. Keep current model (never show again)  Hide future rate limit reminders",
    "   about switching models",
    "enter select · esc back",
))


def test_codex_actual_rate_limit_model_switch_remains_owner_attention():
    output = CODEX_RATE_LIMIT_MENU
    state, required, reason = classify_status(info("codex", activity=0), output, now=10_000)
    assert state == "WAITING_INPUT"
    assert required is True
    assert "owner selection required" in reason


def test_codex_rate_limit_advisory_does_not_mask_permission_prompt():
    output = (CODEX_RATE_LIMIT_MENU + "\n"
              "› 1. Allow once\n2. Always allow\n3. Cancel\nEsc to cancel")
    state, required, reason = classify_status(info("codex", activity=0), output, now=10_000)
    assert state == "WAITING_INPUT"
    assert required is True
    assert "owner selection required" not in reason


def test_codex_rate_limit_menu_outside_current_viewport_is_not_an_advisory():
    output = CODEX_RATE_LIMIT_MENU + "\n" + "\n".join(f"output {i}" for i in range(14))
    state, _required, reason = classify_status(info("codex", activity=0), output, now=10_000)
    assert state == "UNKNOWN"
    assert "owner selection required" not in reason


def test_active_codex_footer_wins_over_rate_limit_menu():
    output = (CODEX_RATE_LIMIT_MENU + "\n"
              "⏵⏵ esc to interrupt · running request")
    state, required, reason = classify_status(info("codex", activity=0), output, now=10_000)
    assert state == "RUNNING"
    assert required is False
    assert "busy footer" in reason


def test_codex_login_prompt_does_not_match_rate_limit_advisory():
    output = CODEX_RATE_LIMIT_MENU + "\nNot logged in · Run /login"
    state, _required, reason = classify_status(info("codex", activity=0), output, now=10_000)
    assert state != "WAITING_INPUT" or "owner selection required" not in reason


def test_old_prompt_not_false_positive():
    output = "Do you want to continue? [y/N]\n" + "\n".join(f"line {i}" for i in range(20))
    assert not detect_waiting_input(output)[0]


def test_git_credential_prompt_at_pane_bottom_is_waiting_input():
    for prompt in (
        "Username for 'https://github.com': ",
        "Password for 'https://github.com': ",
    ):
        state, required, reason = classify_status(
            info("git", activity=0), "git clone started\n" + prompt, now=10_000)
        assert state == "WAITING_INPUT"
        assert required is True
        assert "credential prompt" in reason


def test_grdctl_credential_prompt_at_pane_bottom_is_waiting_input():
    state, required, _ = classify_status(
        info("grdctl", activity=0), "Configuring remote access\nUsername: ", now=10_000)
    assert state == "WAITING_INPUT"
    assert required is True


def test_credential_mention_in_old_output_or_unrelated_command_not_waiting():
    historical = "Username for 'https://github.com': \nstep 2: response emitted\n"
    for command in ("git", "grdctl", "bash", "claude"):
        state, required, _ = classify_status(
            info(command, activity=0), historical, now=10_000)
        assert state != "WAITING_INPUT"
        assert required is False
    state, required, _ = classify_status(
        info("bash", activity=0), "Username: ", now=10_000)
    assert state != "WAITING_INPUT"
    assert required is False


def test_claude_expired_login_banner_requires_input():
    output = (
        "✻ Cogitated for 0s · done 10:32 AM\n"
        "Not logged in · Run /login\n"
        "────────────────────────────────────\n"
        "❯\n"
        "⏵⏵ auto mode on (shift+tab to cycle)"
    )
    state, required, reason = classify_status(
        info("claude", activity=0), output, now=10_000)
    assert (state, required) == ("WAITING_INPUT", True)
    assert "login required" in reason


def test_claude_login_text_is_not_recognized_in_old_logs_or_shell():
    prior = "Not logged in · Run /login\n" + "\n".join(f"line {i}" for i in range(12))
    for command in ("claude", "bash", "git"):
        state, required, _ = classify_status(
            info(command, activity=0), prior, now=10_000)
        assert state != "WAITING_INPUT"
        assert not required


def test_running_and_idle_classification():
    assert classify_status(info("python", 95), "working", now=100)[0] == "RUNNING"
    assert classify_status(info("bash", 1), "$", now=100)[0] == "IDLE"


def test_stale_shell_activity_without_a_returned_prompt_is_unknown():
    # A running command may be quiet longer than the activity threshold.
    # Stale tmux activity is not evidence that it returned to the shell.
    state, input_required, reason = classify_status(
        info("bash", activity=0), "command started\nwaiting for output", now=10_000)
    assert state == "UNKNOWN"
    assert input_required is False
    assert "activity age" in reason


def test_stale_shell_error_output_is_not_reported_as_a_live_failure():
    state, reason = classify_supervisor_state(
        "UNKNOWN", "current command is 'bash'; activity age is 10000s",
        "Traceback (most recent call last):\n  File x")
    assert state == "UNKNOWN"
    assert "Traceback" not in reason


def test_ordinary_composer_mentioning_permission_is_not_waiting_input():
    # Real false positive, found LIVE against a real attended session
    # (`window2`, 2026-09-07): status.py's own WAIT_PATTERNS used to
    # duplicate adapters.py's now-fixed bare r"\bpermission\b" bug --
    # this exact reported composer/status-line shape used to make
    # classify_status report WAITING_INPUT/input_required=True for a
    # completely ordinary, idle session.
    output = (
        "hết, JS chỉ render, mọi quyền/luật/audit/transaction nằm ở .NET bridge/service.\n"
        "✻ Worked for 14m 33s · done 2:31 AM\n"
        "                    new task? /clear to save 891k tokens\n"
        "> Làm Role/Permission step 2 custom role web đi\n"
        "  ⏵⏵ auto mode on (shift+tab to cycle) · install gh for PR status · ← for agents"
    )
    waiting, reason = detect_waiting_input(output)
    assert waiting is False
    state, input_required, _reason = classify_status(info("claude", 5), output, now=100)
    assert state != "WAITING_INPUT"
    assert input_required is False


# ---------------------------------------------------------------------------
# Claude Code 2.1.277 pane captures, taken LIVE from this host on 2026-09-19
# (tmux capture-pane against the real sessions named in each constant). These
# are the exact outputs that used to classify as UNKNOWN. Reproduced verbatim,
# including the middle dots, box-drawing borders and trailing padding tmux
# renders, because the padding and the line positions are part of what the
# classifier reads.
# ---------------------------------------------------------------------------
RULE = "─" * 80


def test_claude_278_live_spinner_wins_over_empty_composer():
    pane = "\n".join(("● Auditing the corrected routing rules.",
        "✢ Imagining… (58s · ↓ 2.6k tokens · thinking)", RULE, "❯", RULE,
        "[Opus 5 (1M context)] │ facebook-sales-radar git:(main*)",
        "Context ██░░░░ 36%", "⏵⏵ auto mode on (shift+tab to cycle) · ← for agents"))
    state, required, _ = classify_status(info("claude", 1), pane, now=120)
    assert state == "RUNNING"
    assert not required

# terminal-mcp-claude-tests: genuinely WORKING, but tmux reported an activity
# age of 663s -- an Ink UI whose spinner had not redrawn while it waited on a
# long shell command. This is the capture that made "agent + stale activity"
# indistinguishable from a mystery.
CLAUDE_WORKING = "\n".join((
    "● Baseline at ~48%. Waiting for completion.",
    "",
    "● Waiting for baseline suite completion · 2m 28s",
    "  ⏎  $ until ! pgrep -f 'pytest -q -p no:cacheprovider --maxfail=40' >/dev/null;",
    "     do sleep 20; done; echo \"BASELINE DONE\"; tail -40",
    "     /tmp/terminal-mcp-main-baseline.log (2m 26s)",
    "     (ctrl+b ctrl+b (twice) to run in background)",
    "",
    "✻ Billowing… (10m 25s · ↓ 17.9k tokens)",
    RULE,
    "❯",
    RULE,
    "  ⏵⏵ auto mode on · 1 shell · esc to interrupt · ⇤ for agents · ⇥ to manage",
))

# hp-work: finished turn, idle for days. Carries BOTH idle markers -- the
# "done 7:25 AM" status line and the "new task?" affordance.
CLAUDE_IDLE_NEW_TASK = "\n".join((
    "  my last message is still the fix if you want a retry to be readable.",
    "",
    "✻ Sautéed for 20s · done 7:25 AM",
    "                                        new task? /clear to save 167.7k tokens",
    RULE,
    "❯ reset coordinator_attempts to 0",
    RULE,
    "  ⏵⏵ auto mode on (shift+tab to cycle) · ← for agents",
))

# terminal-mcp-claude-audit: finished turn with a background shell still
# alive, and NO "new task?" line (an update notice occupies that row instead)
# -- so the "done 10:05 AM" status line alone has to carry the verdict, from
# six non-empty lines above the bottom. "1 shell still running" is on that
# very line and must NOT be read as the agent running.
CLAUDE_IDLE_DONE_ONLY = "\n".join((
    "  Standing by — no further edits until you've merged and smoked efc9bb9.",
    "",
    "✻ Cogitated for 39m 35s · done 10:05 AM · 1 shell still running",
    "                                        ✔ Update installed · Restart to update",
    RULE,
    "❯ viết report AUDIT-TERMINAL-MCP-2026-09-19.md ngay",
    RULE,
    "  ⏵⏵ auto mode on · 1 shell · ⇤ for agents · ⇥ to manage",
))

# Claude Code's own numbered permission widget. Its chrome line was carried by
# adapters._WAITING_PATTERNS but not by this module's WAIT_PATTERNS, so a
# session sitting on a real approval prompt classified as UNKNOWN here while
# adapters refused the send as TARGET_AWAITING_APPROVAL.
CLAUDE_PERMISSION_MENU = "\n".join((
    "  Do you want to make this edit to core.py?",
    "  ❯ 1. Yes",
    "    2. Yes, and don't ask again this session",
    "    3. No, tell Claude what to do differently",
    "  Enter to select · Tab/arrow keys to navigate · Esc to cancel",
))


def test_working_claude_pane_is_running_despite_stale_tmux_activity():
    # The exact regression: pane_current_command="claude" with an activity age
    # far past the 60s ACTIVE_COMMANDS window used to fall through to UNKNOWN.
    assert detect_agent_ui_state(CLAUDE_WORKING)[0] == "RUNNING"
    state, input_required, reason = classify_status(info("claude", activity=0), CLAUDE_WORKING, now=663)
    assert state == "RUNNING"
    assert input_required is False
    assert "esc to interrupt" in reason
    # terminal_wall.command_from() parses the command back out of this string.
    assert "current command is 'claude'" in reason


def test_finished_claude_turn_with_new_task_affordance_is_idle():
    assert detect_agent_ui_state(CLAUDE_IDLE_NEW_TASK)[0] == "IDLE"
    state, input_required, _reason = classify_status(
        info("claude", activity=0), CLAUDE_IDLE_NEW_TASK, now=438_554)
    assert state == "IDLE"
    assert input_required is False


def test_finished_claude_turn_is_idle_from_the_done_status_line_alone():
    assert detect_agent_ui_state(CLAUDE_IDLE_DONE_ONLY)[0] == "IDLE"
    state, _input_required, _reason = classify_status(
        info("claude", activity=0), CLAUDE_IDLE_DONE_ONLY, now=2497)
    assert state == "IDLE"


def test_idle_claude_that_redrew_recently_is_idle_not_running():
    # The activity-age rule alone would say RUNNING here purely because the
    # pane redrew within 60s -- the pane's own footer says the turn is done,
    # and pane evidence must win over the proxy.
    state, _input_required, _reason = classify_status(
        info("claude", activity=95), CLAUDE_IDLE_DONE_ONLY, now=100)
    assert state == "IDLE"


def test_busy_footer_beats_a_previous_turns_done_marker():
    # A working pane can still show the PREVIOUS turn's "done" line inside the
    # marker window. The live busy footer is the current state.
    mixed = CLAUDE_IDLE_DONE_ONLY + "\n  ⏵⏵ auto mode on · esc to interrupt · ⇤ for agents"
    assert detect_agent_ui_state(mixed)[0] == "RUNNING"


def test_claude_permission_menu_is_waiting_input():
    waiting, _reason = detect_waiting_input(CLAUDE_PERMISSION_MENU)
    assert waiting is True
    state, input_required, _reason = classify_status(
        info("claude", activity=0), CLAUDE_PERMISSION_MENU, now=5)
    assert state == "WAITING_INPUT"
    assert input_required is True


def test_permission_request_scopes_read_retries_to_allowed_roots(tmp_path):
    from terminal_mcp.status import classify_permission_request

    workspace = tmp_path / "workspace"
    sibling = tmp_path / "shared"
    workspace.mkdir()
    sibling.mkdir()
    prompt = (f"Read {sibling / 'notes.txt'}?\n❯ 1. Allow once\n2. Always allow\n"
              "3. Cancel\nEsc to cancel")
    scoped = classify_permission_request(prompt, cwd=str(workspace), allowed_roots=(str(tmp_path),))
    assert scoped["classification"] == "SAFE_SCOPED_READ"
    assert scoped["retry_allowed"] is True

    outside = classify_permission_request(prompt, cwd=str(workspace), allowed_roots=(str(workspace),))
    assert outside["classification"] == "OUTSIDE_ALLOWED_ROOT"
    assert outside["retry_allowed"] is False


def test_permission_request_never_marks_secret_paths_safe(tmp_path):
    from terminal_mcp.status import classify_permission_request

    root = tmp_path / "workspace"
    root.mkdir()
    prompt = (f"Read {root / '.env'}?\n❯ 1. Allow once\n2. Always allow\n"
              "3. Cancel\nEsc to cancel")
    result = classify_permission_request(prompt, cwd=str(root), allowed_roots=(str(root),))
    assert result["classification"] == "RISKY_PERMISSION"
    assert result["retry_allowed"] is False


# Two more LIVE captures, 2026-09-19, both sessions genuinely stuck on a real
# approval dialog that classify_status reported as UNKNOWN before this change
# -- the worst possible answer for this state, since nothing tells an operator
# or a supervisor that the session is blocked on them.
CLAUDE_READ_PERMISSION_DIALOG = "\n".join((
    " tools follow next session, sandboxed commands at once.",
    "",
    " Allow reads outside the working directories?",
    " ❯ 1. Yes, keep allowing reads outside the working directories",
    "   2. No, block reads outside the working directories from now on",
    "   3. No, ask again next time",
    "",
    " Esc to cancel · Tab to amend",
))

# Codex CLI's own tool-approval menu -- a different CLI, a different footer
# ("enter to submit | esc to cancel"), the same shared chrome string.
CODEX_TOOL_APPROVAL_MENU = "\n".join((
    "  Allow Terminal MCP to run tool \"terminal_mcp.terminal_status\"?",
    " ",
    "  session: nova-claude-long",
    " ",
    "  › 1. Allow                   Run the tool and continue.",
    "    2. Allow for this session  Run the tool and remember this choice for this",
    "                               session.",
    "    3. Always allow            Run the tool and remember this choice for",
    "                               future tool calls.",
    "    4. Cancel                  Cancel this tool call",
    "  enter to submit | esc to cancel",
))


def test_live_claude_read_permission_dialog_is_waiting_input():
    state, input_required, _reason = classify_status(
        info("claude", activity=0), CLAUDE_READ_PERMISSION_DIALOG, now=900)
    assert state == "WAITING_INPUT"
    assert input_required is True


def test_live_codex_tool_approval_menu_is_waiting_input():
    state, input_required, _reason = classify_status(
        info("codex", activity=0), CODEX_TOOL_APPROVAL_MENU, now=30)
    assert state == "WAITING_INPUT"
    assert input_required is True


def test_pager_prompt_is_waiting_input_not_an_ambiguous_agent_state():
    pane = "\n".join(("long command output", "line 2", "line 3", "--More--"))
    state, input_required, reason = classify_status(info("less", activity=0), pane, now=100)
    assert state == "WAITING_INPUT"
    assert input_required is True
    assert "pager" in reason.casefold()


def test_codex_idle_composer_beats_stale_question_and_pager_text():
    pane = "\n".join(("Earlier output: press q to quit", "gpt-5.6 · ~/workspace/project",
                        "› Ask Codex to do anything"))
    state, input_required, reason = classify_status(info("codex", activity=99), pane, now=100)
    assert state == "IDLE"
    assert input_required is False
    assert "composer" in reason.casefold()


def test_ambiguous_agent_pane_stays_unknown():
    # No busy footer, no finished-turn marker, no prompt: the honest answer is
    # still UNKNOWN. This is what keeps the two markers above from becoming a
    # general-purpose guess.
    ambiguous = "\n".join(("  reading files...", "", "❯", RULE))
    assert detect_agent_ui_state(ambiguous)[0] is None


def test_codex_idle_composer_is_idle_even_when_process_is_recent():
    pane = """gpt-5.6 · ~/workspace/project
› Ask Codex to do anything"""
    state, input_required, reason = classify_status(info("codex", activity=99), pane, now=100)
    assert state == "IDLE"
    assert input_required is False
    assert "composer" in reason.casefold()


def test_codex_newer_ready_composer_supersedes_stale_busy_footer():
    # Require actual completion chrome, not just the ready-looking composer.
    pane = "\n".join((
        "  • Working (15m 10s • esc to interrupt)",
        "  ─ Worked for 2m 33s ─────────────────────────",
        "  Tip: Press ^t to open the full transcript.",
        "› Ask Codex to do anything",
        "  GPT-6-Luna medium · ~/workspace · Main [default]",
        "  ← for agents · ? for shortcuts",
    ))
    state, input_required, reason = classify_status(
        info("codex", activity=1), pane, now=191758
    )
    assert state == "IDLE"
    assert input_required is False
    assert "composer" in reason.casefold()


def test_codex_composer_with_ambiguous_interrupt_hint_is_unknown():
    pane = "\n".join((
        "  Working (esc to interrupt)",
        "  Tip: Press ^t to open the full transcript.",
        "› Ask Codex to do anything",
        "  GPT-6-Luna medium · ~/workspace · Main [default]",
    ))
    state, input_required, reason = classify_status(
        info("codex", activity=1), pane, now=191758
    )
    assert state == "UNKNOWN"
    assert input_required is False
    assert "ambiguous" in reason


def test_codex_timed_busy_with_visible_composer_is_still_running():
    pane = "\n".join((
        "• Working (2m 36s • esc to interrupt)",
        "› Ask Codex to do anything",
        "  GPT-6-Luna medium · ~/workspace · Main [default]",
    ))
    assert classify_status(info("codex", activity=1), pane, now=191758)[:2] == (
        "RUNNING", False
    )


def test_codex_busy_with_background_terminal_and_composer_is_not_idle():
    pane = "\n".join((
        "• Working (15m 10s • esc to interrupt) · 1 background terminal running · /ps to view",
        "  Tip: Use /fork to branch",
        "› Ask Codex to do anything",
        "  GPT-6-Luna medium · ~/workspace · Main [default]",
    ))
    assert classify_status(info("codex", activity=1), pane, now=191758)[:2] == (
        "RUNNING", False
    )


def test_codex_queued_followup_with_pending_question_requires_input():
    pane = "\n".join((
        "• Working (2m 36s • esc to interrupt)",
        "• Queued follow-up inputs",
        "  ? 1 question",
        "    shift + ← to answer",
        "› Ask Codex to do anything",
        "  GPT-6-Luna medium · ~/workspace · Main [default]",
    ))
    assert classify_status(info("codex", activity=1), pane, now=191758)[:2] == (
        "WAITING_INPUT", True
    )


def test_codex_question_chip_supersedes_stale_busy_and_blocks_dispatch():
    from terminal_mcp.adapters import select_adapter, TARGET_WAITING
    for question in ("? 1 question", "? 2 questions"):
        pane = "\n".join((
            "  Working (esc to interrupt)",
            "  " + question,
            "    shift + ← to answer",
            "",
            "› Ask Codex to do anything",
            "  gpt-6-astra high · ~/workspace · Main [default]",
        ))
        state, required, reason = classify_status(info("codex", activity=1), pane, now=191758)
        assert (state, required) == ("WAITING_INPUT", True)
        assert "pending question" in reason
        adapter = select_adapter("codex")
        assert adapter.identify_target_state(pane.splitlines()) == TARGET_WAITING
        assert not adapter.can_submit_now(pane.splitlines())
        assert not adapter.safe_recovery_allowed(pane.splitlines())


def test_codex_question_chip_without_busy_is_not_idle():
    pane = "? 1 question\nshift + ← to answer\n› Ask Codex to do anything\nMain [default]"
    assert classify_status(info("codex", activity=1), pane, now=191758)[:2] == (
        "WAITING_INPUT", True
    )


def test_codex_question_chrome_requires_current_pair_and_composer():
    from terminal_mcp.adapters import codex_pending_question
    incomplete = [
        "? 1 question\n› Ask Codex to do anything",
        "shift + ← to answer\n› Ask Codex to do anything",
        "? 1 question\nshift + ← to answer\nno composer",
        "? 1 question\nshift + ← to answer\n" + "\n".join("old output" for _ in range(10))
        + "\n› Ask Codex to do anything",
        "? 1 question\nshift + ← to answer\n› Ask Codex to do anything\nWorking (esc to interrupt)",
        "? for shortcuts\n› Ask Codex to do anything",
    ]
    for pane in incomplete:
        assert not codex_pending_question(pane.splitlines())
    pane = "? 1 question\nshift + ← to answer\n› Ask Codex to do anything"
    assert classify_status(info("bash", activity=1), pane, now=191758)[0] != "WAITING_INPUT"


def test_codex_newer_busy_footer_still_wins_over_older_composer():
    pane = "\n".join((
        "› Ask Codex to do anything",
        "  reading files",
        "  Working (esc to interrupt)",
    ))
    state, input_required, reason = classify_status(
        info("codex", activity=1), pane, now=191758
    )
    assert state == "RUNNING"
    assert input_required is False
    assert "esc to interrupt" in reason


def test_codex_ready_composer_never_overrides_live_permission_dialog():
    pane = "\n".join((
        "  Working (esc to interrupt)",
        "› Ask Codex to do anything",
        "  Allow terminal.start_process?",
        "› 1. Allow once",
        "  2. Always allow",
        "  3. Cancel",
        "  Enter to select · Esc to cancel",
    ))
    state, input_required, _ = classify_status(
        info("codex", activity=1), pane, now=191758
    )
    assert state == "WAITING_INPUT"
    assert input_required is True


def test_codex_process_and_recent_activity_alone_are_not_running_evidence():
    state, input_required, _reason = classify_status(
        info("codex", activity=99), "task contract text without Codex UI chrome", now=100)
    assert state == "UNKNOWN"
    assert input_required is False


def test_done_marker_far_above_the_footer_region_is_not_idle():
    # Bounded window: a "done" line scrolled well up into the transcript is
    # history, not the current state.
    buried = ("✻ Worked for 14m 33s · done 2:31 AM\n"
              + "\n".join(f"  transcript line {i}" for i in range(12)))
    assert detect_agent_ui_state(buried)[0] is None


def test_prose_mentioning_a_new_task_mid_sentence_is_not_idle():
    # "new task?" only counts as the CLI's own affordance line, never as words
    # inside a sentence -- the line-start anchor is what makes that true.
    prose = "\n".join((
        "  So should I pick up the new task? I can start on it now.",
        "❯",
    ))
    assert detect_agent_ui_state(prose)[0] is None


def test_real_yn_dialog_still_detected_as_waiting_input():
    # Removing the bare "approve"/"permission" words must not weaken
    # real detection -- the actual y/n dialog shape is unaffected.
    waiting, _reason = detect_waiting_input("Allow this command to run?\napprove or deny? [y/n]")
    assert waiting is True


# ---------------------------------------------------------------------------
# P0-7: structured completion marker
# ---------------------------------------------------------------------------

MARKER_OK = (
    "###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1 "
    "task_id=abc123 attempt=1 status=completion_candidate "
    "summary_sha256=deadbeef1234 checks=tests,lint nonce=n0nce###"
)


def test_parse_completion_marker_well_formed():
    fields = parse_completion_marker(f"some output\n{MARKER_OK}\nmore output")
    assert fields is not None
    assert fields["task_id"] == "abc123"
    assert fields["status"] == "completion_candidate"
    assert fields["summary_sha256"] == "deadbeef1234"
    assert fields["nonce"] == "n0nce"


def test_parse_completion_marker_returns_none_when_absent():
    assert parse_completion_marker("just plain output, task complete") is None


def test_parse_completion_marker_missing_required_field_is_absent():
    incomplete = "###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1 task_id=abc status=completion_candidate###"
    assert parse_completion_marker(incomplete) is None  # missing summary_sha256


def test_parse_completion_marker_wrong_status_value_is_absent():
    wrong_status = MARKER_OK.replace("status=completion_candidate", "status=running")
    assert parse_completion_marker(wrong_status) is None


def test_parse_completion_marker_picks_the_last_of_several():
    two = f"{MARKER_OK}\nmore work happened\n" + MARKER_OK.replace("task_id=abc123", "task_id=xyz789")
    fields = parse_completion_marker(two)
    assert fields["task_id"] == "xyz789"


def test_parse_completion_marker_survives_real_terminal_line_wrapping():
    # Real, live-discovered bug (P0 QUEUE + SUPERVISOR LIVE TEST
    # checkpoint, 2026-09-07): a real disposable Claude session, in a
    # real ~80-column tmux pane, printed the marker exactly as
    # instructed -- but the pane's own row-wrapping (padding each
    # visual row to full width before a real '\n') split it across
    # several physical lines, and the OLD regex (`[^#\n]*?`, excluding
    # '\n') never matched at all -- the task sat in VERIFYING forever
    # even though the agent had genuinely completed it. This is a
    # faithful reproduction of the actual captured pane text from that
    # live session (trailing space padding before each wrap included).
    wrapped = (
        "  ###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1                \n"
        "  task_id=5455ccf75f314318886140bc48689d5d attempt=1                            \n"
        "  nonce=2dd1b21656084b6ca675cbc711c3f295 status=completion_candidate            \n"
        "  summary_sha256=e8899e7889d721c3###                                            \n"
    )
    fields = parse_completion_marker(f"some output\n{wrapped}\nmore output")
    assert fields is not None
    assert fields["task_id"] == "5455ccf75f314318886140bc48689d5d"
    assert fields["nonce"] == "2dd1b21656084b6ca675cbc711c3f295"
    assert fields["status"] == "completion_candidate"
    assert fields["summary_sha256"] == "e8899e7889d721c3"


def test_parse_completion_marker_wrapped_still_never_bridges_past_a_hash():
    # The relaxed `[^#]*?` (was `[^#\n]*?`) must still never match PAST
    # a real '#' -- confirms this isn't an unbounded/greedy regression:
    # two wrapped markers stay correctly separate, and a stray '#'
    # inside unrelated prose between them still terminates the match at
    # the FIRST closing ### it finds, never swallowing everything up to
    # a later one.
    stray_hash = "note: see issue #42 for context\n"
    two_wrapped = (
        "###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1\n"
        "task_id=first attempt=1 status=completion_candidate\n"
        "summary_sha256=aaaa###\n"
        f"{stray_hash}"
        "###TERMINAL_MCP_COMPLETION protocol=terminal-mcp-completion/v1\n"
        "task_id=second attempt=1 status=completion_candidate\n"
        "summary_sha256=bbbb###\n"
    )
    fields = parse_completion_marker(two_wrapped)
    assert fields["task_id"] == "second"  # last well-formed match, same as before this fix


def test_quoted_or_pasted_marker_text_is_still_just_a_marker_match():
    # This module has no concept of "quoting" -- a marker match is a
    # marker match regardless of surrounding context. That is fine: the
    # marker (like DONE_PATTERNS) only ever produces a COMPLETION_CANDIDATE
    # classification here -- never trusted as verified from this
    # classification alone (promotion to VERIFIED_DONE requires a later
    # poll to corroborate a quiet window; see supervisor.py's
    # _handle_completion_candidate).
    quoted = f'the user pasted this earlier: "{MARKER_OK}" -- not a real completion'
    assert parse_completion_marker(quoted) is not None
    state, reason = classify_supervisor_state("RUNNING", "r", quoted)
    assert state == "COMPLETION_CANDIDATE"
    assert "structured completion marker" in reason


def test_adversarial_marker_cannot_forge_a_different_status_value():
    forged = MARKER_OK.replace("status=completion_candidate", "status=verified_done")
    assert parse_completion_marker(forged) is None  # only completion_candidate is a recognized status


def test_classify_supervisor_state_marker_present_yields_candidate_not_verified():
    state, reason = classify_supervisor_state("RUNNING", "r", MARKER_OK)
    assert state == "COMPLETION_CANDIDATE"  # never direct proof of verification
    assert "structured completion marker" in reason


# ---------------------------------------------------------------------------
# P0-7 phase 2: nonce verification. MARKER_OK's fields: task_id=abc123,
# attempt=1, nonce=n0nce.
# ---------------------------------------------------------------------------

MARKER_OK_FIELDS = parse_completion_marker(MARKER_OK)


def test_verify_completion_marker_matches_current_unconsumed_attempt():
    assert verify_completion_marker(
        MARKER_OK_FIELDS, task_id="abc123", attempt=1, nonce="n0nce", nonce_consumed=False
    ) is True


def test_verify_completion_marker_none_marker_is_never_verified():
    assert verify_completion_marker(None, task_id="abc123", attempt=1, nonce="n0nce", nonce_consumed=False) is False


def test_verify_completion_marker_wrong_task_id_fails():
    # A marker echoing a different (or stale) watch's task_id must never
    # verify against this watch's token.
    assert verify_completion_marker(
        MARKER_OK_FIELDS, task_id="some-other-watch", attempt=1, nonce="n0nce", nonce_consumed=False
    ) is False


def test_verify_completion_marker_wrong_attempt_fails():
    # Same task_id/nonce but a stale attempt number (e.g. a marker copied
    # forward from a previous watch/rewatch cycle) must not verify.
    assert verify_completion_marker(
        MARKER_OK_FIELDS, task_id="abc123", attempt=2, nonce="n0nce", nonce_consumed=False
    ) is False


def test_verify_completion_marker_wrong_nonce_fails():
    assert verify_completion_marker(
        MARKER_OK_FIELDS, task_id="abc123", attempt=1, nonce="different-nonce", nonce_consumed=False
    ) is False


def test_verify_completion_marker_already_consumed_nonce_is_a_replay_and_fails():
    # Correct task_id/attempt/nonce, but the token was already spent --
    # this is exactly the replay case: an old, already-verified marker
    # (pasted back in, scrolled into view again, or reused deliberately)
    # must never verify a second time.
    assert verify_completion_marker(
        MARKER_OK_FIELDS, task_id="abc123", attempt=1, nonce="n0nce", nonce_consumed=True
    ) is False


def test_verify_completion_marker_none_nonce_on_watch_side_fails():
    # A watch with no nonce minted yet (shouldn't happen post-upsert_watch,
    # but defense in depth) never verifies, regardless of marker content.
    assert verify_completion_marker(
        MARKER_OK_FIELDS, task_id="abc123", attempt=1, nonce=None, nonce_consumed=False
    ) is False



# ---------------------------------------------------------------------------
# ERROR freshness (audited live on hp-linux, 2026-09-21). All five sessions
# the dashboard reported as ERROR were idle shells showing old text; one was
# matching against the operator's own typed command. Each case below is a
# verbatim line from that audit.
# ---------------------------------------------------------------------------

def test_stale_error_on_an_idle_shell_is_not_reported_as_error():
    # mesflow-ha-g3-hp: psql error still on screen 44 hours later, shell idle.
    pane = 'ERROR:  column "received_lsn" does not exist\nkimex@hp:~$'
    state, _ = classify_supervisor_state("IDLE", "shell pane has no tmux activity for 159483s", pane)
    assert state == "IDLE"


def test_fresh_error_on_an_active_pane_is_still_reported():
    # The freshness rule must not silence a real, current failure: a shell
    # with activity inside the last minute classifies RUNNING, not IDLE.
    pane = "Traceback (most recent call last):\n  File x\nValueError: boom"
    state, why = classify_supervisor_state("RUNNING", "r", pane)
    assert state == "ERROR" and "traceback" in why.lower()


def test_error_word_inside_the_typed_command_is_not_evidence_of_failure():
    # urbanflow-hp-relay2: the word EXCEPTION was in the command, not output.
    pane = 'kimex@hp:~$ adb logcat -t 600 2>/dev/null | grep -Ec "FATAL EXCEPTION|AndroidRuntime:"'
    state, _ = classify_supervisor_state("RUNNING", "r", pane)
    assert state != "ERROR"


def test_error_scrolled_out_of_the_bottom_window_is_not_reported():
    # repoport-public-smoke matched at offset 15 of the old 20-line window.
    pane = "Error locating origin cert: client didn't specify origincert path\n" + \
           "\n".join(f"line {i}" for i in range(12))
    state, _ = classify_supervisor_state("RUNNING", "r", pane)
    assert state != "ERROR"


# ---------------------------------------------------------------------------
# Shell readiness from the prompt instead of a timer. Measured 2026-09-21: a
# bash pane that had already finished its command reported RUNNING at every age
# from 0s to 60s and only flipped at 61s, so terminal_turn(send_wait) on a shell
# burned up to a minute after the work was done.
# ---------------------------------------------------------------------------

def _shell(age, cmd="bash"):
    return SessionInfo(name="s", activity_epoch=1_000_000 - age, pane_current_command=cmd,
                       pane_dead=False, created_epoch=0, windows=1, attached=False,
                       pane_pid=0, session_id="", pane_id="", pane_in_mode=False,
                       pane_current_path="")


def test_finished_shell_is_idle_immediately_not_after_sixty_seconds():
    pane = "$ echo hi\nhi\ndell@dell-Latitude-5511:~/workspace$ "
    for age in (0, 5, 30, 59):
        state, _, _ = classify_status(_shell(age), pane, now=1_000_000)
        assert state == "IDLE", f"age {age}s should already be IDLE"


def test_a_command_still_on_the_prompt_line_is_not_treated_as_finished():
    # The prompt is there, but something is typed after it -- the trailing
    # `\\s*$` must refuse this, or send_wait would return before the work ran.
    pane = "dell@dell-Latitude-5511:~/workspace$ sleep 30"
    state, _, _ = classify_status(_shell(0), pane, now=1_000_000)
    assert state == "RUNNING"


def test_bash_continuation_prompt_is_not_idle():
    # A bare ">" in bash means an unterminated quote: the shell is WAITING for
    # input, so calling it idle would be wrong in the dangerous direction.
    pane = "dell@host:~$ echo 'oops\n>"
    state, _, _ = classify_status(_shell(0), pane, now=1_000_000)
    assert state != "IDLE"


def test_powershell_prompt_counts_as_ready():
    pane = "PS C:\\Users\\tranv> dir\nDirectory listing\nPS C:\\Users\\tranv>"
    assert shell_prompt_is_back(pane) is True


def test_windows_powershell_and_pwsh_prompt_classify_idle():
    pane = "command output\nPS C:\\Users\\tranv\\workspace>"
    for command in ("powershell.exe", "pwsh.exe"):
        state, waiting, reason = classify_status(_shell(10, cmd=command), pane, now=1_000_000)
        assert state == "IDLE", (command, state, reason)
        assert waiting is False


def test_windows_prompt_with_spaces_in_path_classify_idle():
    pane = "command output\nPS C:\\Users\\John Doe\\workspace>"
    state, waiting, _reason = classify_status(
        _shell(10, cmd="pwsh.exe"), pane, now=1_000_000)
    assert (state, waiting) == ("IDLE", False)


def test_windows_prompt_with_typed_command_is_not_idle():
    pane = "PS C:\\Users\\tranv> Get-ChildItem"
    state, _waiting, _reason = classify_status(
        _shell(10, cmd="powershell.exe"), pane, now=1_000_000)
    assert state != "IDLE"
    # A typed redirection ending in ">" is an unfinished command, not a
    # bare prompt, even though the line ends with the prompt character.
    pane = "PS C:\\Users\\tranv> Get-ChildItem >"
    assert shell_prompt_is_back(pane) is False


def test_powershell_continuation_prompt_is_waiting_not_running_or_idle():
    pane = "PS C:\\Users\\tranv> $config = @'\n>>"
    state, waiting, reason = classify_status(_shell(10, cmd="pwsh.exe"), pane, now=1_000_000)
    assert state == "WAITING_INPUT"
    assert waiting is True
    assert "continuation" in reason.lower()


def test_continuation_marker_outside_powershell_is_not_waiting():
    # A bare ">>" is only PowerShell's continuation prompt; in a bash or
    # agent pane it is ordinary output and must not manufacture waiting.
    for command in ("bash", "claude", "codex"):
        waiting, _reason = detect_waiting_input("output\n>>", command=command)
        assert waiting is False, command


def test_cmd_prompt_is_idle_and_continuation_is_not_idle():
    prompt = "command output\nC:\\Users\\tranv>"
    assert classify_status(_shell(10, cmd="cmd.exe"), prompt, now=1_000_000)[0] == "IDLE"
    continuation = "C:\\Users\\tranv> echo ^\nMore?"
    assert classify_status(_shell(10, cmd="cmd.exe"), continuation, now=1_000_000)[0] != "IDLE"


def test_auth_and_quota_dialogs_are_waiting_input_but_transcript_mentions_are_not():
    auth = "Open https://example.test\nEnter the code from your browser to sign in"
    quota = "Usage limit reached; try again when your weekly usage resets"
    for pane in (auth, quota):
        state, required, _reason = classify_status(info("codex", 0), pane, now=1_000_000)
        assert state == "WAITING_INPUT"
        assert required is True
    prose = "The README explains that the account login may hit a weekly usage limit.\n\u276f"
    assert classify_status(info("codex", 0), prose, now=1_000_000)[0] != "WAITING_INPUT"
    # The same dialog text buried above the recent-lines window is history,
    # not a current prompt.
    buried = auth + "\n" + "\n".join(f"later output {i}" for i in range(6))
    assert detect_waiting_input(buried)[0] is False


def test_an_agent_pane_is_never_short_circuited_by_a_prompt_line():
    # claude/codex are not shells: a prompt-looking line in their output must
    # not make a thinking agent look finished.
    pane = "some output\ndell@host:~/ws$ "
    state, _, _ = classify_status(_shell(0, cmd="claude"), pane, now=1_000_000)
    assert state == "RUNNING"


def test_unrecognised_prompt_falls_back_to_the_timer():
    pane = "output\n\u276f "          # a customised prompt this regex does not know
    assert shell_prompt_is_back(pane) is False
    state, _, _ = classify_status(_shell(0), pane, now=1_000_000)
    assert state == "RUNNING"


# ---------------------------------------------------------------------------
# Agent panes: evidence, not a timer (audited live on this host, 2026-09-21).
# All ten nova-claude-* sessions sat idle at their composer; classify_status
# reported RUNNING for every one whose tmux activity age was under 60s, purely
# because "claude" is in ACTIVE_COMMANDS. Panes below are verbatim tails.
# ---------------------------------------------------------------------------

IDLE_CLAUDE_PANE = (
    "  Both peers have frozen and nothing is outstanding between the lanes.\n"
    "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
    "\u276f \n"
    "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
    "  [Opus 5 (1M context)] \u2502 novaretail-chatgpt-prod git:(feature/x)\n"
    "  Context \u2588\u2591 74% \u2502 Usage \u2591 2% (resets in 4h 50m)\n"
    "  \u23f5\u23f5 auto mode on (shift+tab to cycle) \u00b7 \u2190 for agents"
)

BUSY_CLAUDE_PANE = (
    "  Reading tests/test_status.py\n"
    "\u273b Brewing\u2026 (12s \u00b7 esc to interrupt)\n"
    "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
    "  \u23f5\u23f5 auto mode on (shift+tab to cycle) \u00b7 \u2190 for agents"
)


def test_idle_claude_composer_is_idle_immediately_not_after_sixty_seconds():
    # nova-claude-single-account: turn finished, composer back, activity 0s old.
    for age in (0, 5, 30, 59):
        state, waiting, why = classify_status(
            info("claude", 100 - age), IDLE_CLAUDE_PANE, now=100)
        assert state == "IDLE", f"age {age}s classified {state}"
        assert waiting is False
        assert "composer" in why


def test_claude_mid_turn_is_running_even_when_tmux_activity_is_stale():
    # The interrupt hint is live evidence; a quiet pane redraw must not make a
    # turn in flight look finished.
    state, _waiting, why = classify_status(info("claude", 1), BUSY_CLAUDE_PANE, now=10_000)
    assert state == "RUNNING"
    assert "esc to interrupt" in why


def test_claude_pane_without_composer_chrome_falls_back_to_the_old_rules():
    # No footer, no interrupt hint: the adapter has no opinion, so the existing
    # ACTIVE_COMMANDS age gate must still decide exactly as it did before.
    pane = "some half-drawn output with no composer at all"
    assert classify_status(info("claude", 95), pane, now=100)[0] == "RUNNING"
    # Unchanged from before this check existed: "claude" is not one of the
    # shells the age>60 rule turns IDLE, so an unreadable pane stays UNKNOWN.
    assert classify_status(info("claude", 1), pane, now=100)[0] == "UNKNOWN"


def test_a_permission_prompt_still_wins_over_the_composer_check():
    # detect_waiting_input runs first; an approval dialog must never read IDLE
    # just because the footer is on screen underneath it.
    pane = IDLE_CLAUDE_PANE + "\nDo you want to proceed? [y/N]"
    state, waiting, _why = classify_status(info("claude", 100), pane, now=100)
    assert state == "WAITING_INPUT"
    assert waiting is True


def test_codex_rate_limit_model_selection_menu_waits_and_blocks_dispatch():
    from terminal_mcp.adapters import CodexAdapter, TARGET_WAITING
    pane = (
        "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier\n"
        "                                            tasks.\n"
        "  2. Keep current model\n"
        "  3. Keep current model (never show again)  Hide future rate limit reminders\n"
        "                                            about switching models\n"
        "  enter select · esc back\n"
    )
    for command in ("codex", "node"):
        state, needed, reason = classify_status(info(command, activity=1), pane, now=200000)
        assert (state, needed) == ("WAITING_INPUT", True)
        assert "model selection" in reason
    adapter = CodexAdapter()
    assert adapter.identify_target_state(pane.splitlines()) == TARGET_WAITING
    assert not adapter.can_submit_now(pane.splitlines())
    assert not adapter.safe_recovery_allowed(pane.splitlines())


def test_codex_rate_limit_menu_other_footer_and_selection():
    pane = (
        "  1. Switch to gpt-5.6-luna                 Legacy fast model for simpler\n"
        "                                            tasks.\n"
        "› 2. Keep current model\n"
        "  3. Keep current model (never show again)  Hide future rate limit reminders\n"
        "                                            about switching models.\n"
        "  Press enter to confirm or esc to go back"
    )
    assert classify_status(info("codex"), pane, now=200000)[:2] == ("WAITING_INPUT", True)


def test_codex_model_selection_rejects_historical_or_incomplete_chrome():
    from terminal_mcp.adapters import codex_model_choice_prompt
    menu = (
        "› 1. Switch to gpt-6-luna\n"
        "  2. Keep current model\n"
        "  3. Keep current model (never show again)\n"
        "enter select · esc back"
    )
    assert codex_model_choice_prompt(menu.splitlines())
    for pane in (
        "enter select · esc back",
        menu.replace("2. Keep current model\n", ""),
        menu.replace("› ", ""),
        menu + "\n› Ask Codex to do anything\nGPT-6-Luna default · workspace",
        menu + "\n" + "\n".join("new output" for _ in range(14)),
    ):
        assert not codex_model_choice_prompt(pane.splitlines())
