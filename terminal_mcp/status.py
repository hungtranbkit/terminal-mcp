from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path

from . import adapters
from .adapters import normalize_command, select_adapter
from .models import SessionInfo

WAIT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"do you want to continue",
        r"what should claude do instead",
        r"press enter",
        r"enter password",
        r"password\s*:\s*$",
        r"\[y/n\]",
        r"\[Y/n\]",
        r"continue\?\s*$",
        r"waiting for input",
        # Authentication and quota dialogs, matched only as recent UI text
        # (detect_waiting_input scans the last four non-empty lines). Each
        # pattern requires the dialog's own actionable wording -- a sign-in
        # instruction or a reset/retry horizon -- so a transcript merely
        # mentioning login or a usage limit does not read as WAITING_INPUT.
        r"enter the code from your browser",
        r"press enter to open the browser",
        # The auth/quota notices are ANCHORED to the start of the row: the
        # CLI prints them as their own line, optionally behind a notice glyph
        # (■ ⎿ ✗ ⚠ │). Unanchored (#201) they matched agent PROSE anywhere in
        # the last four rows -- "• ...return 401 'Authentication required -
        # please sign in'", "⏺ ...weekly usage limit banner (resets Monday)"
        # -- and blocked dispatch to idle or RUNNING sessions (2026-12-19
        # post-merge audit P1-1). Agent-prose bullets (• ⏺ ●) are deliberately
        # NOT accepted as a prefix.
        # A provider name may lead the notice ("⎿  Claude usage limit
        # reached", as direct_task._USAGE_LIMIT accepts) but ONLY behind a
        # notice glyph: a bare row starting "Codex weekly usage limit..." is
        # far more often the wrapped second line of agent prose.
        # Residual, documented: a wrapped prose row that itself begins with
        # the bare notice wording can still match (much narrower than #201).
        r"^(?:[■⎿✗⚠│][■⎿✗⚠│ \t]*(?:(?:claude(?: ai)?|codex)\s+)?|[ \t]*)authentication required\b.*(?:sign in|log in)",
        r"^(?:[■⎿✗⚠│][■⎿✗⚠│ \t]*(?:(?:claude(?: ai)?|codex)\s+)?|[ \t]*)weekly usage limit\b.*(?:resets|try again)",
        r"^(?:[■⎿✗⚠│][■⎿✗⚠│ \t]*(?:(?:claude(?: ai)?|codex)\s+)?|[ \t]*)usage limit reached\b.*(?:resets|try again)",
        # Claude Code's own multi-choice selection widget (numbered options,
        # arrow-key/Tab navigation, Enter to accept the highlighted choice).
        # These three are the widget's UI-chrome strings, live-verified
        # against a real attended session and already carried by
        # adapters._WAITING_PATTERNS, which is where this set was found to
        # be missing them: a session sitting on a real permission menu
        # reported state=UNKNOWN/input_required=False from classify_status
        # while the very same pane content made adapters refuse the send as
        # TARGET_AWAITING_APPROVAL. The two pattern sets disagreeing about
        # the same observed dialog is exactly the class of bug the removal
        # note just below documents, in the other direction.
        r"enter to select",
        r"tab/arrow keys to navigate",
        r"esc to cancel",
        # Agent boot dialogs (issue #52), captured live on hp-linux
        # 2026-10-12: Codex 0.154's hook-trust menu ("Hooks need review ...
        # Press enter to confirm or esc to go back") and Claude's folder trust.
        r"hooks need review",
        r"trust this folder",
        # REMOVED (2026-09-07, real false positive found LIVE against a
        # real attended session, `window2`): this list used to also
        # include bare r"\bapprove\b" and r"\bpermission\b" word-boundary
        # matches -- a real duplicate of the same bug already found and
        # fixed in adapters.py's own _WAITING_PATTERNS (see that
        # module's own docstring for the full root-cause writeup; the
        # exact same reasoning applies here verbatim). An ordinary
        # composer line about this project's own subject matter (a
        # permissions/roles feature) wrongly reported classify_status's
        # `state` as WAITING_INPUT/`input_required` as True for a
        # completely idle, ordinary session -- confirmed live via
        # terminal_status against window2 itself. Removed rather than
        # narrowed, same reasoning as adapters.py: no real, observed
        # Claude/Codex dialog on record uses the bare word "approve" or
        # "permission" outside a numbered-menu/y-n shape already caught
        # by the patterns above.
    )
)
_AGENT_COMMANDS = {"claude", "codex"}
#: Key-hint lines agent CLIs draw only on a modal dialog/menu (Claude:
#: "Enter to confirm · Esc to cancel"/"Enter to select"; Codex: "Press enter
#: to confirm or esc to go back"), plus the hook/trust dialog titles.
DIALOG_CHROME = re.compile(
    r"enter to (?:confirm|select)\s*·\s*esc to (?:cancel|go back|exit)"
    r"|press enter to confirm or esc"
    r"|hooks need review",
    re.IGNORECASE)

ACTIVE_COMMANDS = {"claude", "codex", "python", "python3", "pytest", "node", "npm", "bash", "zsh",
                   "powershell", "pwsh", "cmd"}


# The shell counterpart of detect_agent_ui_state() below: same principle --
# the pane's own bottom line is direct evidence, activity_epoch is a proxy.
# A shell pane whose LAST non-empty line is a bare prompt, with nothing typed
# after it, has handed control back and the command is over. Without this a
# finished bash pane reports RUNNING for a full 60s purely because "bash" is in
# ACTIVE_COMMANDS. Measured 2026-09-21: ages 0s..60s all RUNNING, flipping only
# at 61s, while the prompt sat visible the whole time -- so
# terminal_turn(send_wait) on a shell burned up to a minute after the work was
# done, which reads as "Terminal MCP is slow / hanging".
#
# Deliberately narrow. A line with a command echoed after the prompt does NOT
# match (\s*$ requires the prompt to end the line), so it cannot fire while a
# command is still on screen waiting to run. A bare ">" is NOT accepted: in bash
# that is a continuation prompt for an unterminated quote, where the shell is
# waiting for input, not idle. An unrecognised prompt does not match and falls
# back to the old timer -- degrading to today's behaviour, never a wrong answer.
_SHELL_PROMPT_READY = re.compile(
    # Windows prompts may contain spaces in the path ("PS C:\Users\John
    # Doe>"), hence [^<>|]* up to the closing ">" instead of \S*. Windows
    # paths cannot contain <, > or |, so excluding them also refuses a
    # prompt line with a typed command/redirection after it ("PS C:\\> dir >").
    r"^(?:\S+@\S+:\S*[$#]|PS [A-Za-z]:\\[^<>|]*>|[A-Za-z]:\\[^<>|]*>|[$#])\s*$"
)
_SHELLS = {"bash", "zsh", "sh", "fish", "dash", "powershell", "pwsh", "cmd"}


def shell_prompt_is_back(output: str) -> bool:
    """True when the bottom of the pane is a bare shell prompt."""
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    return bool(lines) and bool(_SHELL_PROMPT_READY.match(lines[-1]))


# ---------------------------------------------------------------------------
# Agent-CLI state markers -- the fix for "terminal_status says UNKNOWN for a
# session whose own pane plainly shows what it is doing".
#
# Why the command+activity_epoch rules in classify_status are not enough:
# tmux's #{session_activity} is unreliable for an Ink-rendered agent CLI, in
# BOTH directions (terminal_wall.py's OutputChangeTracker reached the same
# conclusion independently, from the same fleet). Captured LIVE on this host,
# 2026-09-19, against real Claude Code 2.1.277 sessions:
#
#   terminal-mcp-claude-tests -- activity age 663s, yet genuinely WORKING:
#     "* Billowing... (10m 25s . 17.9k tokens)"
#     ">> auto mode on . 1 shell . esc to interrupt . <- for agents ..."
#     pane_current_command="claude" with age>60 falls through every rule
#     below to UNKNOWN, for a session that is unmistakably RUNNING.
#
#   hp-work / hp2 / terminal-mcp-claude-audit -- finished turns, idle:
#     "* Sauteed for 20s . done 7:25 AM"
#     "                    new task? /clear to save 167.7k tokens"
#     "* Brewed for 19s . done 10:06 AM"
#     "* Cogitated for 39m 35s . done 10:05 AM . 1 shell still running"
#     same fall-through to UNKNOWN, for sessions that are unmistakably IDLE.
#
# Deliberately only these two markers, both read off the CLI's OWN chrome
# (never the model's prose), both verified against those captures:
#
#   RUNNING -- "esc to interrupt". The busy footer, and already the one
#     working-evidence marker adapters.py has real Claude AND real Codex
#     evidence for; reused here rather than invented. NOT extended with
#     adapters' looser \bworking\b/\bthinking\b, which an agent's own
#     conversational text reaches trivially.
#   IDLE -- the turn-finished status line "<middle dot> done H:MM AM/PM",
#     and the "new task?" affordance on its own line. The U+00B7 separator
#     and the 12-hour clock are both part of the captures above; the
#     line-start anchor on "new task?" is what keeps it off a sentence that
#     merely contains those words.
#
# Anything else stays UNKNOWN. Codex has no verified finished-turn marker on
# record here, so none is guessed at -- the same standing rule the bare
# \bapprove\b/\bpermission\b patterns above were deleted under.
# ---------------------------------------------------------------------------
AGENT_RUNNING_PATTERNS = (
    re.compile(r"esc to interrupt", re.IGNORECASE),
    # Claude 2.1.278 auto mode omits the interrupt hint while still
    # rendering its empty composer. Match the live spinner's timed chrome,
    # not conversational mentions of "thinking" or the finished "for ...".
    re.compile(r"^\s*[✢✳✶✻✽·*]\s+[^\n…]+…\s+\(\d+(?:h|m|s)\b[^\n]*\)\s*$"),
)
# Codex renders its ready-looking composer during a live turn, too. These
# exact UI shapes were captured during the 2026-11-27 Dell/HP audit, including
# "Working (15m 10s • esc to interrupt)" with a background terminal and
# "─ Worked for 2m 33s ─" after a completed turn.
_CODEX_TIMED_BUSY = re.compile(
    r"^\s*[•·]\s+Working\s+\((?:\d+[hms]\s*)+[•·]\s*esc to interrupt\)",
    re.IGNORECASE,
)
_CODEX_FINISHED = re.compile(
    r"^\s*─+\s*Worked for\s+(?:\d+[hms]\s*)+─+\s*$", re.IGNORECASE
)
_CODEX_PENDING_UI = re.compile(
    r"^\s*[•·]\s+Queued follow-up inputs\s*$|\b\d+ background terminals? running\b",
    re.IGNORECASE,
)
AGENT_IDLE_PATTERNS = (
    re.compile(r"·\s*done\s+\d{1,2}:\d{2}\s*[ap]\.?m\.?\b", re.IGNORECASE),
    re.compile(r"^\s*new task\?", re.IGNORECASE),
)
# The footer/status-line region. In every capture above the finished-turn
# status line sits 6 non-empty lines from the bottom (status line, an
# update/affordance line, a composer-box border, the composer, the other
# border, the mode footer), so 8 covers it with margin without reaching back
# into the conversation transcript above.
AGENT_UI_MARKER_LINES = 8


def detect_agent_ui_state(
    output: str, *, command: str | None = None
) -> tuple[str | None, str]:
    """RUNNING/IDLE read from an agent CLI's own footer, or (None, why-not).

    Prefer a live busy footer over a previous turn's done marker. Codex
    and Claude can paint empty composers during live work. For Codex, only
    a newer completion marker plus composer can establish IDLE in the
    presence of an old busy hint; an ambiguous hint is UNKNOWN. A timed
    busy footer indicates CLI activity, not verified code progress.
    """
    recent = [line for line in output.splitlines() if line.strip()][-AGENT_UI_MARKER_LINES:]
    for offset, line in enumerate(reversed(recent)):
        for pattern in AGENT_RUNNING_PATTERNS:
            if pattern.search(line):
                if command == "codex" and offset:
                    newer = recent[-offset:]
                    if select_adapter(command).identify_target_state(newer) == adapters.TARGET_COMPOSER:
                        # Queued work and background terminal indicators are
                        # not evidence of code progress, but they prohibit an
                        # idle verdict or age-based session cleanup.
                        if any(_CODEX_PENDING_UI.search(row) for row in [line, *newer]):
                            return "RUNNING", "codex busy hint with queued/background activity"
                        if any(_CODEX_FINISHED.fullmatch(row) for row in newer):
                            return "IDLE", "codex finished-turn marker and ready composer supersede older busy hint"
                        if not _CODEX_TIMED_BUSY.search(line):
                            return "UNKNOWN", "codex composer and ambiguous busy hint coexist; no completion evidence"
                return "RUNNING", (f"agent CLI busy footer matched {pattern.pattern!r} "
                                   f"at bottom offset {offset}")
    for offset, line in enumerate(reversed(recent)):
        for pattern in AGENT_IDLE_PATTERNS:
            if pattern.search(line):
                return "IDLE", (f"agent CLI finished-turn marker matched {pattern.pattern!r} "
                                f"at bottom offset {offset}")
    return None, "no high-confidence agent CLI state marker near the pane bottom"


def detect_waiting_input(output: str, *, command: str | None = None) -> tuple[bool, str]:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    # PowerShell's continuation prompt: an unterminated string/block is
    # waiting for more input, not idle and not running. Scoped to the
    # PowerShell commands so a ">>" line in any other pane (a quoted
    # prompt, a diff, agent prose) cannot manufacture a waiting state.
    if normalize_command(command or "") in {"powershell", "pwsh"} and lines and lines[-1] == ">>":
        return True, "PowerShell continuation prompt is waiting for a closing token or more input"
    if adapters.tool_permission_prompt(lines):
        return True, "tool approval requires an explicit owner decision; no automatic permission grant"
    if adapters.codex_folder_trust_prompt(lines):
        return True, ("CODEX_FOLDER_TRUST: Codex folder trust dialog is open; "
                      "requires an explicit owner decision; never answered automatically")
    if adapters.codex_update_menu(lines):
        return True, ("CODEX_UPDATE_MENU: Codex update menu is open; "
                      "requires an explicit owner decision; no update selected automatically")
    if adapters.codex_model_choice_prompt(lines):
        return True, "Codex model selection menu requires input; no model selected automatically"
    recent = lines[-12:]
    # Common full-screen pagers are interactive even when their prompt has no
    # question mark. Restrict these exact affordances to the bottom line so
    # examples in command output do not turn into false input requests.
    if recent and re.fullmatch(r"(?:--More--|\(END\))", recent[-1], re.IGNORECASE):
        return True, f"pager prompt {recent[-1]!r} is waiting for input"
    # Agent CLI dialogs (issue #52, captured live 2026-10-12): Claude draws
    # its own dialogs ABOVE the composer box and mode footer -- "Teach auto
    # mode about your environment? ... ❯ 1. Yes ... Enter to confirm · Esc to
    # cancel" ended 4 non-empty lines above the pane bottom, so the 4-line
    # window below missed it and the pane read RUNNING. Only the dialog's own
    # key-hint chrome is matched here (never prose), over the last 12 lines.
    for offset, line in enumerate(reversed(recent)):
        if DIALOG_CHROME.search(line):
            return True, f"agent dialog chrome {line[:80]!r} at bottom offset {offset}"
    # A prompt must be very near the current pane bottom to avoid matching old logs.
    for offset, line in enumerate(reversed(recent[-4:])):
        for pattern in WAIT_PATTERNS:
            if pattern.search(line):
                return True, f"recent prompt matched {pattern.pattern!r} at bottom offset {offset}"
    return False, "no high-confidence input prompt in the last four non-empty lines"


def codex_rate_limit_model_switch_menu(output: str) -> bool:
    """Recognize only Codex's visible rate-limit model-switch advisory.

    This is still an interactive UI state: callers must preserve the human
    attention signal and must never select a model automatically. Requiring
    the exact advisory, exact option, and selection/cancel chrome keeps this
    distinct from permission, login, credential, and arbitrary unknown text.
    """
    lines = [line.strip() for line in str(output or "").splitlines() if line.strip()][-12:]
    if not lines:
        return False
    title_index = next((i for i, line in enumerate(lines)
                        if re.fullmatch(r"Approaching rate limits", line, re.IGNORECASE)), None)
    question_index = next((i for i, line in enumerate(lines)
                           if re.fullmatch(
                               r"Switch to gpt-6-luna for lower credit usage\?", line,
                               re.IGNORECASE)), None)
    option_index = next((i for i, line in enumerate(lines)
                         if re.match(r"^(?:[›❯>]\s*)?1\.\s+Switch to gpt-6-luna\b",
                                     line, re.IGNORECASE)), None)
    if (title_index is None or question_index is None or option_index is None
            or not title_index < question_index < option_index
            or not adapters.codex_model_choice_prompt(lines)):
        return False
    # A genuine permission/authentication prompt always remains a human gate,
    # even if stale model-switch text is still visible in the same viewport.
    text = "\n".join(lines)
    if re.search(r"\b(permission|approval|approve|allow|trust|login|password|credential|authenticate)\b"
                 r"|do you want to|run this command", text, re.IGNORECASE):
        return False
    return True


def classify_permission_request(output: str, *, cwd: str | None,
                                allowed_roots: tuple[str, ...] | list[str]) -> dict | None:
    """Classify a visible tool permission prompt without approving it.

    Only a read-only path outside cwd but contained by an explicitly allowed
    root is marked eligible for one scoped retry *after the owner resolves the
    prompt*. Secrets, command execution, writes, missing paths, and paths
    outside allowed roots always require a human decision and are never retried.
    """
    lines = [line.strip() for line in str(output or "").splitlines() if line.strip()]
    if not adapters.tool_permission_prompt(lines):
        return None
    normalized = "\n".join(lines[-16:])
    fingerprint = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
    paths = re.findall(r"(?<![\w])(?:[A-Za-z]:[\\/][^\s\"'<>]+|/(?:[^\s\"'<>]+))", normalized)
    path = paths[-1].rstrip(".,:;!?)]}") if paths else None
    base = {"path": path, "fingerprint": fingerprint, "requires_human_approval": True,
            "retry_allowed": False}
    if not path:
        return {**base, "classification": "HUMAN_APPROVAL", "reason": "approval prompt has no scoped path"}
    lowered = path.casefold()
    if any(marker in lowered for marker in (".env", ".ssh", "secret", "credential", "token", "id_rsa", "id_ed25519", "private_key")):
        return {**base, "classification": "RISKY_PERMISSION", "reason": "sensitive path requires explicit owner approval"}
    if not re.search(r"\b(?:read|open|view|list|inspect)\b", normalized, re.IGNORECASE) or re.search(
            r"\b(?:write|edit|delete|remove|execute|run|shell|command|install)\b", normalized, re.IGNORECASE):
        return {**base, "classification": "HUMAN_APPROVAL", "reason": "permission is not an isolated read"}
    target = Path(os.path.expanduser(path)).resolve(strict=False)
    roots = tuple(allowed_roots) or (str(Path.home()),)
    contained = False
    for root in roots:
        try:
            resolved_root = Path(os.path.expanduser(root)).resolve(strict=False)
            contained = os.path.commonpath((str(target), str(resolved_root))) == str(resolved_root)
        except (OSError, ValueError):
            contained = False
        if contained:
            break
    if not contained:
        return {**base, "classification": "OUTSIDE_ALLOWED_ROOT", "reason": "requested path is outside allowed roots"}
    if cwd:
        try:
            resolved_cwd = Path(os.path.expanduser(cwd)).resolve(strict=False)
            if os.path.commonpath((str(target), str(resolved_cwd))) == str(resolved_cwd):
                return {**base, "classification": "HUMAN_APPROVAL", "reason": "path is already inside the working directory"}
        except (OSError, ValueError):
            pass
    return {**base, "classification": "SAFE_SCOPED_READ", "reason": "read path is outside cwd but inside an allowed root",
            "retry_allowed": True}


def classify_status(session: SessionInfo, output: str, now: int | None = None) -> tuple[str, bool, str]:
    command = normalize_command(session.pane_current_command)
    # tmux pane liveness is authoritative process evidence. A dead pane may
    # still have old approval dialogs or agent footers in its captured
    # transcript; those describe history and must not mask the exit. Keep the
    # task outcome UNKNOWN: process exit alone is never task completion.
    if session.pane_dead:
        return "UNKNOWN", False, "tmux reports the active pane is dead; task outcome is unknown"
    codex_advisory = command == "codex" and codex_rate_limit_model_switch_menu(output)
    waiting, reason = detect_waiting_input(output, command=command)
    if waiting:
        if codex_advisory:
            ui_state, ui_reason = detect_agent_ui_state(output, command=command)
            if ui_state == "RUNNING":
                return "RUNNING", False, f"{ui_reason}; current command is codex"
            return ("WAITING_INPUT", True,
                    "Codex rate-limit model-switch advisory; owner selection required")
        # The command is restated so a caller can tell an agent's dialog
        # (e.g. Codex's boot hooks menu) from a shell prompt (issue #52: a
        # supervised task on a Codex pane was misfiled as mode=shell).
        return "WAITING_INPUT", True, f"{reason}; current command is {command or 'unknown'!r}"
    if codex_advisory:
        ui_state, ui_reason = detect_agent_ui_state(output, command=command)
        if ui_state == "RUNNING":
            return "RUNNING", False, f"{ui_reason}; current command is codex"
        return "WAITING_INPUT", True, "Codex rate-limit model-switch advisory; owner selection required"
    if command == "codex" and adapters.codex_pending_question(output.splitlines()):
        return ("WAITING_INPUT", True,
                "Codex pending question requires an answer; preserve session, do not infer progress")
    # Claude is visibly unusable until its owner completes /login.  This
    # is an authentication blocker, not a running task or an empty composer.
    # Only trust the CLI's exact status chrome close to the pane footer.
    if not session.pane_dead and command == "claude":
        footer = [line.strip() for line in output.splitlines() if line.strip()][-8:]
        if any(re.fullmatch(r"Not logged in\s*·\s*Run /login", line, re.IGNORECASE)
               for line in footer):
            return ("WAITING_INPUT", True,
                    "Claude login required; owner must authenticate, never autofill credentials")
    # Git/grdctl credential prompts must not disappear into UNKNOWN.  A shell
    # command can wait indefinitely without changing the tmux activity time.
    # Scope exact bottom-of-pane prompts to the current foreground command.
    if not session.pane_dead and command in {"git", "grdctl"}:
        nonempty = [line.strip() for line in output.splitlines() if line.strip()]
        if nonempty:
            last = nonempty[-1]
            if (command == "git" and re.fullmatch(
                r"(?:Username|Password) for '[^']{1,200}':", last, re.IGNORECASE
            )) or (command == "grdctl" and re.fullmatch(
                r"(?:Username|Password):", last, re.IGNORECASE
            )):
                return ("WAITING_INPUT", True,
                        f"{command} credential prompt at pane bottom; human authentication required")
    age = max(0, (now if now is not None else int(time.time())) - session.activity_epoch)
    # Checked BEFORE the activity-age rules below, not after: the pane's own
    # footer is direct evidence of what the target is doing right now, while
    # activity_epoch is an unreliable proxy that is wrong in both directions
    # for an Ink-rendered agent CLI (see AGENT_RUNNING_PATTERNS above for the
    # live captures). Ordering it after would leave an idle Claude session
    # that merely redrew within 60s reporting RUNNING on the strength of that
    # redraw, and a working one whose spinner has not moved reporting UNKNOWN.
    # The command is restated in the reason string because that is where
    # terminal_wall.command_from() reads it from.
    ui_state, ui_reason = detect_agent_ui_state(output, command=command)
    if ui_state is not None:
        return ui_state, False, f"{ui_reason}; current command is {command or 'unknown'!r}"
    # Shell equivalent of the agent-UI check above, and placed AFTER it so an
    # agent pane is still classified by its own footer first.
    if command in _SHELLS and shell_prompt_is_back(output):
        return "IDLE", False, "shell prompt is back at the bottom of the pane; the command has finished"
    if command in _AGENT_COMMANDS:
        target = select_adapter(command).identify_target_state(output.splitlines())
        if target == adapters.TARGET_RUNNING:
            return "RUNNING", False, f"{command} adapter reports a turn in flight"
        if target == adapters.TARGET_COMPOSER:
            return "IDLE", False, f"{command} is back at its composer; the turn has finished"
    # An agent CLI is a persistent interactive process: its pane command and
    # a recent redraw do not prove that a task is executing. Agent commands
    # reach RUNNING only through their own UI/footer or adapter evidence above.
    if command in ACTIVE_COMMANDS and (command != "codex") and age <= 60:
        return "RUNNING", False, f"current command is {command!r}; tmux activity age is {age}s"
    # A shell's old activity timestamp is not proof the command exited. A
    # quiet process can run for minutes without writing output; only the shell
    # prompt at the pane bottom (checked above) is completion evidence.
    return "UNKNOWN", False, f"current command is {command or 'unknown'!r}; activity age is {age}s; {reason}"


# ---------------------------------------------------------------------------
# Supervisor extension: layers DONE/ERROR on top of classify_status() above
# rather than re-deriving RUNNING/IDLE/WAITING_INPUT/UNKNOWN. Kept in this
# module (not supervisor.py) because it is squarely "extend existing session
# classification" — the same heuristic family as WAIT_PATTERNS above, not a
# separate detector. Patterns are the same conservative, bottom-of-pane-only
# shape already used above and in the sibling projectflow-watch tool.
# ---------------------------------------------------------------------------

ERROR_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"traceback \(most recent call last\)",
        r"\bexception\b.*:",
        r"\bfatal:\s",
        r"\bpanic:\s",
        r"npm err!",
        r"^\s*error\b[:\s]",
        r"\d+\s+failed\b",
        r"non-zero exit status",
        r"exited with code [1-9]",
        r"^\s*✗",
    )
)
DONE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bfinal report\b",
        r"\btask complete\b",
        r"\ball tests passed\b",
        r"✅.*\b(done|complete|passed)\b",
    )
)
SUPERVISOR_STATES = (
    "RUNNING", "IDLE", "WAITING_INPUT", "BLOCKED", "FAILED",
    "COMPLETION_CANDIDATE", "VERIFYING", "VERIFIED_DONE",
    "ERROR", "UNKNOWN",
)
# P0 Part C: three states added on top of the original seven, none of them
# ever produced by classify_supervisor_state itself (which only knows
# about pane-output patterns) -- they exist purely as targets of
# supervisor.py's own promotion state machine (_handle_completion_candidate)
# once independent verification is involved, for a watch under autonomous
# policy (see supervisor.py's SupervisorService.autonomous_check):
#   VERIFYING -- a COMPLETION_CANDIDATE that has cleared the existing
#     nonce/quiet-window+self-reported-evidence gate for an *autonomous*
#     watch is not promoted straight to VERIFIED_DONE the way a non-
#     autonomous watch's would be; it moves here while an independent
#     verifier (verifier.py -- real git/test-command execution outside the
#     target pane, never prose-derived) actually runs. Durable: written to
#     the watches table before the verifier runs, so a crash mid-
#     verification leaves an observable VERIFYING row a later poll safely
#     re-verifies, rather than a silent gap.
#   FAILED -- an autonomous watch's independent verifier ran and reported
#     a definitive fail (non-zero test exit, dirty worktree where clean
#     was required, commit/worktree mismatch). Terminal: never auto-
#     promotes to VERIFIED_DONE from here; an operator must intervene
#     (fix and re-watch) and the v2 policy is blocked so no further
#     autonomous action is taken against a claim independent verification
#     just rejected.
#   BLOCKED -- an autonomous watch reached the completion gate with no
#     independent verifier configured at all (or one that could not run --
#     e.g. a misconfigured/unreachable worktree). Prohibits exactly the
#     thing P0 Part C exists to prohibit: quiet-window/prose-only
#     promotion to VERIFIED_DONE for a watch that can actually act
#     autonomously. Also terminal until an operator configures a verifier
#     policy (or downgrades the watch out of autonomous policy) and
#     re-watches.
# "DONE" is no longer a value classify_supervisor_state (or anything built
# on it) ever produces -- it is legacy-only, available strictly through
# to_legacy_state()/to_legacy_event_type() below, never as the primary
# state model. A raw consumer (a watch row, an event, supervisor_status's
# counts) must handle COMPLETION_CANDIDATE (unverified: prose/marker
# evidence seen, not yet corroborated) and VERIFIED_DONE (corroborated:
# quiet window held, no regression, any configured nonce/verifier passed)
# as genuinely different things -- prose alone was never proof, and
# treating it as interchangeable with "DONE" is exactly the false-positive
# risk this two-state split exists to eliminate. VERIFYING/BLOCKED/FAILED
# (P0 Part C) are new, distinct states with no legacy equivalent at all --
# to_legacy_state deliberately leaves them exactly as themselves rather
# than folding them into "DONE" (VERIFYING/BLOCKED are explicitly NOT
# done) or inventing a legacy meaning that never existed.
LEGACY_DONE_STATES = ("COMPLETION_CANDIDATE", "VERIFIED_DONE")


def to_legacy_state(state: str) -> str:
    """Explicit compatibility adapter, never the primary model: collapses
    both new completion states back to the pre-existing "DONE" a caller
    written against the old 6-state vocabulary expects. Call this
    deliberately at an integration boundary -- never let it leak into new
    code as a substitute for checking the real state."""
    return "DONE" if state in LEGACY_DONE_STATES else state


def to_legacy_event_type(event_type: str) -> str:
    """Same adapter for event_type: both new completion event types map
    back to the pre-existing "completed"."""
    return "completed" if event_type in ("completion_candidate", "verified_done") else event_type


# A line that IS a shell prompt plus the command typed at it -- an echo of
# input, never program output. Audited live 2026-09-21 on hp-linux: session
# `urbanflow-hp-relay2` classified ERROR purely because the command the
# operator had typed contained the word EXCEPTION, matching ERROR_PATTERNS'
# r"\bexception\b.*:". Scanning what the user typed for evidence of a
# failure is a category error, so those lines are skipped.
_PROMPT_LINE = re.compile(r"^\S+@\S+:.*[$#]\s|^\s*[$#>]\s+\S|^PS [A-Za-z]:\\.*>\s")

# ERROR looks only at the very bottom of the pane, the same posture
# detect_waiting_input already takes (its window is 4). The shared 20-line
# default let a failure that had already scrolled most of the way out of
# view still mark a session ERROR -- measured on hp 2026-09-21,
# `repoport-public-smoke` matched at offset 15 of 20 on an hours-old error.
ERROR_WINDOW = 5


def _match_recent(patterns: tuple[re.Pattern[str], ...], output: str, window: int = 20,
                  skip_prompt_lines: bool = False) -> tuple[bool, str]:
    lines = [line for line in output.splitlines() if line.strip()][-window:]
    for offset, line in enumerate(reversed(lines)):
        if skip_prompt_lines and _PROMPT_LINE.search(line):
            continue
        for pattern in patterns:
            if pattern.search(line):
                return True, f"matched {pattern.pattern!r} at offset {offset} from bottom"
    return False, ""


# ---------------------------------------------------------------------------
# P0-7: structured completion marker. DONE_PATTERNS above is deliberately
# never treated as final proof of a verified completion (see supervisor2.py
# _reconcile_observing_actions's completion-candidate gate) -- it is one
# input to a COMPLETION_CANDIDATE determination, never a direct
# VERIFIED_DONE. An agent that wants stronger, harder-to-spoof-by-accident
# completion evidence can emit this structured marker instead of/alongside
# prose; task_id/nonce let a caller correlate it to a specific attempt (a
# supervisor-issued nonce, once a delivery mechanism to the agent exists,
# would let genuine completion be distinguished from a coincidental or
# copied-in string -- not built here, see the P0 final report's remaining-
# heuristic-limitations section).
# ---------------------------------------------------------------------------

# Real, live-discovered bug (P0 QUEUE + SUPERVISOR LIVE TEST checkpoint,
# 2026-09-07): the marker's own printed form (~150-160 chars on one
# LOGICAL line) routinely exceeds a normal terminal's column width (e.g.
# 80), so a captured pane genuinely WRAPS it across multiple physical
# rows -- each padded with trailing spaces before its own real '\n' (real
# tmux/pyte row-rendering behavior, not a hypothetical). The original
# `[^#\n]*?` middle group excluded '\n', so a wrapped marker was NEVER
# matched at all -- confirmed live: a disposable Claude session
# correctly replied "alpha" and printed the exact expected marker
# (visually confirmed in the pane), yet `parse_completion_marker`
# returned None and the task sat in VERIFYING forever. Fixed by
# excluding only '#' (never '\n') -- the marker's own fields (hex ids,
# integers, a fixed enum value) never contain '#', so this still
# terminates correctly at the real closing '###' and cannot run away
# past it; `_MARKER_FIELD_RE`'s own `\w+=\S+` extraction is already
# whitespace/newline-agnostic. `verify_completion_marker`'s exact task_
# id/attempt/nonce match (not just "some fields were found") remains the
# real defense against a false positive from incidental text landing
# inside a match span.
COMPLETION_MARKER_RE = re.compile(
    r"###TERMINAL_MCP_COMPLETION\s+protocol=terminal-mcp-completion/v1\s+([^#]*?)###"
)
_UNCLOSED_COMPLETION_MARKER_RE = re.compile(
    # Codex can omit the closing fence and append UI text (timestamp and
    # composer prompt) after the marker. Bound this form at the final required
    # field so later pane content cannot become marker fields.
    r"###TERMINAL_MCP_COMPLETION\s+protocol=terminal-mcp-completion/v1\s+"
    r"([^#]*?\bsummary_sha256=[^\s#]+)(?=\s|$)"
)
_MARKER_FIELD_RE = re.compile(r"(\w+)=(\S+)")
COMPLETION_MARKER_REQUIRED_FIELDS = ("task_id", "status", "summary_sha256")


def parse_completion_marker(output: str) -> dict[str, str] | None:
    """Parse the LAST well-formed structured completion marker in `output`,
    if any. Returns its fields as a dict, or None if no marker is present
    or the marker found is missing a required field (never guessed/
    partially trusted -- an ambiguous marker is the same as no marker)."""
    matches = [(match.start(), match.group(1)) for match in COMPLETION_MARKER_RE.finditer(output)]
    matches.extend((match.start(), match.group(1))
                   for match in _UNCLOSED_COMPLETION_MARKER_RE.finditer(output))
    if not matches:
        return None
    fields = dict(_MARKER_FIELD_RE.findall(max(matches, key=lambda item: item[0])[1]))
    if not all(name in fields for name in COMPLETION_MARKER_REQUIRED_FIELDS):
        return None
    if fields.get("status") != "completion_candidate":
        return None
    return fields


def verify_completion_marker(marker: dict[str, str] | None, *, task_id: str, attempt: int,
                             nonce: str | None, nonce_consumed: bool) -> bool:
    """P0-7 phase 2: True only if `marker` (from parse_completion_marker)
    exactly matches the CURRENT, unconsumed attempt's task_id/attempt/
    nonce -- an external caller fetches that nonce via
    supervisor_get_completion_token and is responsible for having the
    agent echo it back. Never guesses: a missing marker, a mismatched
    task_id/attempt (a stale marker from an earlier watch/attempt), or an
    already-consumed nonce (replay of an old marker, e.g. pasted or
    scrolled back into view) all return False -- the caller falls back to
    the ordinary quiet-window promotion instead, never treating a
    non-match as an error."""
    if marker is None or nonce is None or nonce_consumed:
        return False
    return marker.get("task_id") == task_id and marker.get("attempt") == str(attempt) and marker.get("nonce") == nonce


# ---------------------------------------------------------------------------
# P0-7/P0-8 phase 3: trusted verifier hooks. Never executes anything --
# same principle as the completion marker above, generalized: an agent
# that already ran its own tests / checked git status / worked through a
# checklist can print a structured evidence marker reporting the result,
# and a watch can be configured (supervisor_watch's required_verifiers) to
# require one or more kinds of evidence, bound to the same nonce/attempt
# as the completion token, before COMPLETION_CANDIDATE is allowed to
# promote to VERIFIED_DONE at all -- see supervisor.py's
# _handle_completion_candidate / _verifiers_satisfied. A watch with no
# required_verifiers configured (the default) is completely unaffected --
# this is strictly additive, opt-in evidence on top of the existing
# completion-marker/quiet-window promotion, never a replacement for it.
# ---------------------------------------------------------------------------

KNOWN_VERIFIER_KINDS = ("tests", "git_status", "checklist")

EVIDENCE_MARKER_RE = re.compile(
    r"###TERMINAL_MCP_EVIDENCE\s+protocol=terminal-mcp-evidence/v1\s+([^#\n]*?)###"
)
EVIDENCE_MARKER_REQUIRED_FIELDS = ("kind", "task_id", "attempt", "nonce", "status")


def parse_evidence_markers(output: str) -> dict[str, dict[str, str]]:
    """Parse every well-formed evidence marker in `output`, keyed by
    `kind` -- for a given kind, the LAST well-formed marker of that kind
    wins (mirrors parse_completion_marker's "last one wins" rule, so an
    agent can print an early failing attempt and a later passing one and
    only the later one counts). A marker missing a required field, whose
    `status` is not exactly 'pass' or 'fail', or whose `kind` is not one
    of KNOWN_VERIFIER_KINDS, is skipped entirely -- never partially
    trusted or guessed at, the same as an absent marker."""
    result: dict[str, dict[str, str]] = {}
    for match in EVIDENCE_MARKER_RE.findall(output):
        fields = dict(_MARKER_FIELD_RE.findall(match))
        if not all(name in fields for name in EVIDENCE_MARKER_REQUIRED_FIELDS):
            continue
        if fields.get("status") not in ("pass", "fail"):
            continue
        if fields.get("kind") not in KNOWN_VERIFIER_KINDS:
            continue
        result[fields["kind"]] = fields
    return result


def verify_evidence_marker(marker: dict[str, str] | None, *, task_id: str, attempt: int,
                           nonce: str | None, nonce_consumed: bool) -> bool:
    """Same binding check as verify_completion_marker, applied to one
    evidence marker: True only if `marker` (one value from
    parse_evidence_markers) matches the CURRENT, unconsumed attempt's
    task_id/attempt/nonce. This says nothing about pass/fail -- a caller
    checks marker['status'] separately once this confirms the marker is
    genuinely for this attempt, not a stale or copied-in one."""
    if marker is None or nonce is None or nonce_consumed:
        return False
    return marker.get("task_id") == task_id and marker.get("attempt") == str(attempt) and marker.get("nonce") == nonce


def classify_supervisor_state(state: str, reason: str, output: str) -> tuple[str, str]:
    """Normalize a classify_status() result plus ERROR/completion evidence
    to the 7-state supervisor vocabulary. WAITING_INPUT is already high-
    confidence from classify_status and always wins outright — it is never
    overridden by an ERROR/completion marker elsewhere in the same recent
    window. Prose (DONE_PATTERNS) or a structured marker is only ever
    COMPLETION_CANDIDATE here -- this function has no notion of time or
    history, so it cannot itself verify anything; promotion to
    VERIFIED_DONE happens in supervisor.py's polling loop, which tracks a
    quiet window (and any configured nonce/verifier) across multiple calls
    to this classifier. Never inferred from ordinary silence either way —
    that maps to IDLE at the loop level instead (idle_threshold)."""
    if state == "WAITING_INPUT":
        return state, reason
    # A fresh UNKNOWN pane may contain a live traceback (for example, an
    # adapter could not classify a new CLI version). When its only evidence is
    # a very old shell activity timestamp, the same text is just history.
    age_match = re.search(r"activity age is (\d+)s", reason)
    error_may_be_live = state == "RUNNING" or (
        state == "UNKNOWN" and (age_match is None or int(age_match.group(1)) <= 60))
    if error_may_be_live:
        matched, why = _match_recent(ERROR_PATTERNS, output, window=ERROR_WINDOW,
                                     skip_prompt_lines=True)
        if matched:
            return "ERROR", why
    matched, why = _match_recent(DONE_PATTERNS, output)
    if matched:
        return "COMPLETION_CANDIDATE", why
    if parse_completion_marker(output) is not None:
        return "COMPLETION_CANDIDATE", "structured completion marker present (protocol=terminal-mcp-completion/v1)"
    if state in ("RUNNING", "IDLE", "UNKNOWN"):
        return state, reason
    return "UNKNOWN", reason
