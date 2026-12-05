from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from .models import SessionIdentity, SessionInfo


class TmuxError(RuntimeError):
    pass


class TmuxInstanceChanged(TmuxError):
    pass


SEND_TEXT_ENTER_SETTLE_SECONDS = 0.08
"""Delay between the literal-text send-keys call and the Enter send-keys
call in `send_text`. `tmux send-keys` writes bytes to the pane's pty and
returns almost instantly -- it does not wait for the *receiving* program to
finish processing them. Two send-keys calls fired back-to-back with zero
gap can therefore land an Enter keystroke while an interactive TUI's own
async input handling (redraw batching, bracketed-paste detection, a
debounced line editor -- exactly what Codex/Claude-style CLIs use) is still
mid-cycle from the preceding text; some of those debounce/redraw windows
swallow an Enter that arrives too soon rather than queuing it, producing
"the text is fully typed but nothing executes until a human presses Enter
[again]". This fixed, small settle window gives the target process time to
finish consuming the text before Enter is sent as a genuinely separate,
later keystroke. See tests/fixtures/laggy_line_reader.py for a real,
disposable-tmux-pane reproduction of this exact race, and
TerminalService._send_text_and_verify (core.py) for the best-effort
post-send confirmation layered on top of this."""

# A ~1 KiB Codex draft can exceed the visible composer while literal
# send-keys is still rendered as ordinary typing. Explicit bracketed paste
# gives the TUI a complete-buffer boundary and its collapsed paste receipt.
PASTE_BUFFER_THRESHOLD = 1024

TMUX_SOCKET_ENV = "TERMINAL_MCP_TMUX_SOCKET"
"""Env var naming the tmux server socket (`tmux -L <name>`) this process
talks to. Same "env var first, sane default otherwise" shape every
default_*_path() in this project already uses, and for the same reason:
it lets a whole process be redirected at once, without threading a
parameter through every construction site (core.py's
`TerminalService(tmux=...)` is the only one in the product, but the
node-agent, webterm and the MCP server all build their client through
it). Unset -- always, in production -- means tmux's own default
server, i.e. behaviour identical to before this existed."""


def default_socket_name() -> str | None:
    value = os.environ.get(TMUX_SOCKET_ENV, "").strip()
    return value or None


class TmuxClient:
    #: `capture-pane -e` really does preserve the SGR runs tmux's own
    #: terminal emulation resolved for each cell -- which is what makes
    #: composer.read_composer able to tell a dim ghost suggestion from a
    #: real pending draft on this backend. See composer.py's docstring.
    ansi_capture_supported = True

    SESSION_FORMAT = "tmcp-v2:#{pid}:#{start_time}|" + "|".join(
        (
            "#{session_name}",
            "#{session_attached}",
            "#{session_windows}",
            "#{session_created}",
            "#{session_activity}",
            "#{pane_pid}",
            "#{pane_current_command}",
            "#{pane_dead}",
            "#{session_id}",  # tmux's own "$N" id -- P0-2 identity pinning
            "#{pane_id}",     # tmux's own "%N" id -- P0-2 identity pinning
            "#{pane_in_mode}",  # copy-mode/other tmux client mode -- P0 audit finding #14
            "#{pane_current_path}",  # kill-with-reopen-metadata's opportunistic cwd capture
        )
    )

    def __init__(self, binary: str = "tmux", socket_name: str | None = None) -> None:
        self.binary = binary
        self.socket_name = socket_name if socket_name is not None else default_socket_name()

    def _argv(self, args: list[str]) -> list[str]:
        """`tmux -L <socket>` selects a SERVER, not a session -- every
        tmux server is a fully separate namespace of sessions, so two
        clients on two sockets cannot see, list, or kill each other's
        sessions at all.

        This exists for exactly one reason (see tests/conftest.py's
        `pytest_configure`): the test suite creates real, disposable
        tmux sessions, and this host also runs a real, separate
        terminal-mcp service against the SAME default tmux server. That
        service's own reconcile pass sees whatever test session happens
        to be alive at that instant and writes a real row for it into
        the PRODUCTION session_registry.db -- a different process, with
        its own state dir, that no amount of in-test store redirection
        can reach. Pointing the TEST process at its own socket removes
        the shared namespace the leak travels through, rather than
        trying to clean up after it.

        Unset (the normal production case) means the default socket and
        a completely unchanged argv."""
        if self.socket_name:
            return [self.binary, "-L", self.socket_name, *args]
        return [self.binary, *args]

    def _run(self, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                self._argv(args),
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TmuxError(f"tmux invocation failed: {type(exc).__name__}") from exc
        if check and result.returncode != 0:
            detail = result.stderr.strip() or "tmux command failed"
            raise TmuxError(detail)
        return result

    def list_sessions(self) -> list[SessionInfo]:
        result = self._run(["list-sessions", "-F", self.SESSION_FORMAT], check=False)
        if result.returncode != 0:
            # "no server running" is tmux's wording once a server has
            # existed and exited (e.g. its last session was killed);
            # "error connecting to ... No such file or directory" is its
            # OTHER wording for the exact same "no server for this user
            # right now" state when NO server has EVER run here yet --
            # e.g. a genuinely fresh node the moment after `tmux` is
            # installed, before anything has ever created a session.
            # Found live onboarding M910: this second wording wasn't
            # matched, so the very first session-create attempt on a
            # brand new node always raised TMUX_ERROR here (get_session's
            # own duplicate-name check, called before new_session ever
            # runs) instead of the plain "no sessions yet" empty list
            # every later call correctly got once *any* tmux server had
            # existed on the host (even briefly) -- a real, permanent,
            # 100%-reproducible first-session bootstrap failure for any
            # freshly provisioned Linux node, not a flaky race.
            if ("no server running" in result.stderr or "failed to connect" in result.stderr
                    or "error connecting to" in result.stderr):
                return []
            raise TmuxError(result.stderr.strip() or "unable to list sessions")
        sessions: list[SessionInfo] = []
        for line in result.stdout.splitlines():
            if line.strip():
                sessions.append(parse_session_line(line))
        return sessions

    def get_session(self, name: str) -> SessionInfo | None:
        return next((item for item in self.list_sessions() if item.name == name), None)

    def capture_lines(self, session: str, lines: int, *, ansi: bool = False) -> list[str]:
        """Return at most `lines` of the most recent real content from the pane.

        tmux's `-S`/`-E` addressing is relative to the visible pane, not a
        literal "last N lines" window: with no `-E`, `-S -{lines}` always
        captures through the bottom of the *current visible pane* on top of
        the requested history offset, so raw output can hold far more than
        `lines` rows (and, when the pane is taller than the real output,
        blank padding rows below the last real line). `rstrip` drops that
        trailing blank padding; the final slice then deterministically bounds
        the result to the requested count so callers get exactly the N most
        recent real lines — or fewer, if the session hasn't produced that
        much output yet — regardless of pane geometry.

        `ansi=True` adds tmux's `-e`, which includes the SGR (colour/style)
        escape sequences tmux's own terminal emulation has already resolved
        for each cell — not raw, unprocessed program output, so this never
        introduces cursor-movement or other control sequences, only `ESC [
        ... m` runs. Defaults to False so every existing caller (terminal_tail,
        terminal_capture, terminal_status) is completely unaffected; only the
        dashboard's terminal-style renderer opts in.
        """
        lines = max(1, lines)
        args = ["capture-pane", "-p", "-J"]
        if ansi:
            args.append("-e")
        args += ["-S", f"-{lines}", "-t", session]
        result = self._run(args)
        captured = result.stdout.rstrip("\n").splitlines()
        return captured[-lines:]

    def _instance_write(self, identity: SessionIdentity, command: str) -> None:
        """Evaluate the fence and enqueue a synchronous write on the tmux server."""
        if (not re.fullmatch(r"\$[0-9]+", identity.session_id)
                or not re.fullmatch(r"%[0-9]+", identity.pane_id)
                or min(identity.created_epoch, identity.pane_pid,
                       identity.tmux_server_pid, identity.tmux_server_start) <= 0):
            raise TmuxInstanceChanged("No usable tmux process identity")
        checks = [
            "#{==:#{pid}," + str(identity.tmux_server_pid) + "}",
            "#{==:#{start_time}," + str(identity.tmux_server_start) + "}",
            "#{==:#{session_id}," + identity.session_id + "}",
            "#{==:#{pane_id}," + identity.pane_id + "}",
            "#{==:#{session_created}," + str(identity.created_epoch) + "}",
            "#{==:#{pane_pid}," + str(identity.pane_pid) + "}",
            "#{==:#{pane_dead},0}",
            "#{==:#{pane_in_mode},0}",
        ]
        condition = checks[0]
        for check in checks[1:]:
            condition = "#{&&:" + condition + "," + check + "}"
        result = self._run([
            "if-shell", "-F", "-t", identity.pane_id, condition,
            f"{command} ; display-message -p TMCP_INSTANCE_WRITE",
            "display-message -p TMCP_INSTANCE_CHANGED",
        ])
        response = result.stdout.strip()
        if response == "TMCP_INSTANCE_CHANGED":
            raise TmuxInstanceChanged("tmux process instance changed before input")
        if response != "TMCP_INSTANCE_WRITE":
            raise TmuxError("tmux did not confirm the fenced write outcome")

    def send_text_pinned(self, identity: SessionIdentity, text: str, *,
                         before_write: Callable[[], None] | None = None) -> None:
        """`before_write` (pf-fence-v2 F4) runs immediately before the fenced
        paste, after the buffer is loaded; it is NOT called when nothing is
        written (empty text), so a caller's first-write gate stays armed."""
        if not text:
            return
        # Text is data on stdin, never interpolated into a tmux command list.
        buffer_name = "terminal-mcp-pinned-" + uuid.uuid4().hex
        try:
            result = subprocess.run(
                self._argv(["load-buffer", "-b", buffer_name, "-"]),
                input=text, check=False, capture_output=True, text=True, timeout=10,
            )
            if result.returncode != 0:
                raise TmuxError(result.stderr.strip() or "tmux load-buffer failed")
            bracket = "-p " if len(text.encode("utf-8")) >= PASTE_BUFFER_THRESHOLD else ""
            if before_write is not None:
                before_write()
            self._instance_write(identity, f"paste-buffer {bracket}-r -b {buffer_name} -t {identity.pane_id}")
        finally:
            self._run(["delete-buffer", "-b", buffer_name], check=False)

    def send_keys_pinned(self, identity: SessionIdentity, keys: list[str], *,
                         before_write: Callable[[], None] | None = None) -> None:
        for key in keys:
            if key not in {"Enter", "Escape", "Tab"}:
                raise TmuxError("Unsupported pinned input key")
            if before_write is not None:
                before_write()
            self._instance_write(identity, f"send-keys -t {identity.pane_id} {key}")

    def send_text(self, session: str, text: str, press_enter: bool) -> None:
        if len(text.encode("utf-8")) >= PASTE_BUFFER_THRESHOLD:
            buffer_name = "terminal-mcp-paste-" + uuid.uuid4().hex
            try:
                result = subprocess.run(
                    self._argv(["load-buffer", "-b", buffer_name, "-"]),
                    input=text, check=False, capture_output=True, text=True, timeout=10,
                )
                if result.returncode != 0:
                    raise TmuxError(result.stderr.strip() or "tmux load-buffer failed")
                # -r preserves LF inside bracketed paste instead of tmux
                # silently rewriting it to CR. Enter is dispatched separately.
                self._run(["paste-buffer", "-p", "-r", "-b", buffer_name, "-t", session])
            finally:
                self._run(["delete-buffer", "-b", buffer_name], check=False)
        else:
            self._run(["send-keys", "-t", session, "-l", "--", text])
        if press_enter:
            # See SEND_TEXT_ENTER_SETTLE_SECONDS above -- this is the fix
            # for the intermittent "typed but not submitted" race, not an
            # incidental pause: never remove it without also removing the
            # reason it exists.
            time.sleep(SEND_TEXT_ENTER_SETTLE_SECONDS)
            self._run(["send-keys", "-t", session, "Enter"])

    def send_keys(self, session: str, keys: list[str]) -> None:
        for key in keys:
            self._run(["send-keys", "-t", session, key])

    def new_session(self, name: str, cwd: str, command: str | None = None, *,
                    show_on_desktop: bool = False,
                    extra_args: tuple[str, ...] = ()) -> tuple[bool, str | None]:
        """Create ONE new detached session -- `-d` (never attaches this
        process itself to it) and `-c cwd` (the session's starting working
        directory, already resolved/allowlist-checked by the caller --
        see lifecycle.py). `command`, when given, is the session's
        initial program (e.g. "claude"/"codex", from config.session_
        lifecycle.launch_commands -- never client-supplied text); omitted,
        the session starts the pane's normal default shell, exactly like
        a bare `tmux new -s NAME`.

        `show_on_desktop` is a Windows-only concept (windows_backend.py's
        own visible-console feature, task: "user nhìn tại máy Windows
        cũng thấy đúng terminal session") -- accepted here purely for
        SessionBackend Protocol shape parity, always a no-op: a real tmux
        session already has a native, always-available way to be viewed
        on a real terminal (`tmux attach -t <name>`, or this dashboard's
        own Open Terminal), so there is nothing extra for this flag to do
        on Linux.

        `extra_args` (conversation-continuity follow-up, 2026-09-07):
        additional literal argv tokens appended after `command` -- e.g.
        `("--session-id", uuid)`/`("--resume", uuid)` for a resume-
        capable agent_type (core.py decides when/whether to pass these;
        never client-supplied text). Ignored (and must be empty) when
        `command` is None -- there is nothing to pass flags to when the
        session is just a plain shell."""
        args = ["new-session", "-d", "-s", name, "-c", cwd]
        if command:
            args.append(command)
            args.extend(extra_args)
        self._run(args)
        reason = ("tmux sessions have no separate 'visible on desktop' concept -- "
                  "already viewable via `tmux attach -t " + name + "` from any real terminal"
                  ) if show_on_desktop else None
        return False, reason

    def detach_session(self, name: str) -> None:
        """Detach every client currently attached to `name` -- does not
        touch the session/pane/process itself in any way (no output or
        state is lost, nothing is killed). Callers (lifecycle.py) check
        session.attached first and skip calling this at all when nothing
        is attached, so idempotency for the "already detached" case is
        handled one layer up, not by relying on tmux's own exit code
        here."""
        self._run(["detach-client", "-s", name])

    def kill_session(self, name: str) -> None:
        """Terminate exactly ONE session and its process(es) -- `kill-
        session -t`, never `kill-server` (which would tear down every
        session on the host, including this project's own controlling
        one). Callers (lifecycle.py) check the session still exists
        first, so idempotency for the "already gone" case is handled one
        layer up."""
        self._run(["kill-session", "-t", name])

    def rename_session(self, old: str, new: str) -> None:
        """Real `tmux rename-session -t old new` -- the pane/process
        (PID, cwd, scrollback, everything the session actually IS)
        is completely untouched; only tmux's own name for the session
        changes, exactly like `mv` renaming a file without touching its
        contents. tmux itself refuses (`can't rename ... to ...: duplicate
        session`) if `new` already names another live session, so no
        separate existence check is duplicated here -- the real error
        just surfaces as a TmuxError, same as every other tmux failure."""
        self._run(["rename-session", "-t", old, new])

    def ensure_output_capture(self, session: str, log_path: str) -> None:
        """Session Knowledge Store's real capture mechanism for tmux
        (core.py wires this in, never called directly by a client) --
        continuously appends every byte the pane produces to `log_path`
        in real time, from tmux's own side, completely independent of the
        pane's OWN scrollback/history_size. This is the deliberate fix
        for a real, documented artifact (see docs/multi-node.md and this
        project's own memory notes): a Claude Code session's Ink TUI
        keeps tmux's history_size at 0, so polling `capture-pane` alone
        can silently miss content that scrolled past between two polls --
        pipe-pane has no such gap, it sees every byte as tmux itself
        receives it.

        Real bug caught live: `pipe-pane -o` does NOT mean "no-op if a
        pipe is already active" (despite tmux's own doc wording reading
        that way at a glance) -- verified empirically, it TOGGLES the
        pipe on every single invocation once one already exists. Calling
        this once per reconcile pass with `-o` (the natural, obviously-
        wrong-in-hindsight first attempt) silently turned capture back
        OFF on the very next pass, silently losing everything sent after
        that -- caught by this feature's own multi-poll integration test,
        not a hypothetical. Fixed by explicitly checking #{pane_pipe}
        first and only ever issuing `pipe-pane` (no `-o`) when it reports
        not already active -- an unconditional, idempotent-by-construction
        check-then-act, never a toggle."""
        already_piping = self._run(["display-message", "-p", "-t", session, "#{pane_pipe}"],
                                   check=False).stdout.strip()
        if already_piping == "1":
            return
        # `stdbuf -oL` forces line-buffered output regardless of whether
        # cat's stdout is a tty -- verified live (a plain `cat >> file`
        # already flushed promptly in practice here, but stdio's default
        # full-buffering for a non-tty output is real and would otherwise
        # be one coreutils-version/libc's behavior away from silently
        # delaying capture until several KB accumulate).
        self._run(["pipe-pane", "-t", session, f"stdbuf -oL cat >> {shlex.quote(log_path)}"])

    def stop_output_capture(self, session: str) -> None:
        """Cancels an active pipe-pane for `session` (a bare `pipe-pane
        -t <session>` with no command toggles it off if on, or is a
        harmless no-op if already off) -- never deletes the log file
        itself; the caller has already read everything it needs from it
        by the time this is called (session kill/reopen)."""
        self._run(["pipe-pane", "-t", session], check=False)

    def exit_copy_mode(self, session: str) -> None:
        """Cancel tmux's active pane mode without writing a key to the PTY.

        This deliberately uses tmux's ``-X cancel`` mode command rather
        than sending ``q``/Escape (which could reach the underlying process
        if the pane left copy-mode between observation and action).
        Authorization, identity pinning, serialization, and post-action
        verification live in TerminalService; this layer only exposes the
        one narrowly-scoped tmux primitive.
        """
        self._run(["send-keys", "-t", session, "-X", "cancel"])


def parse_session_line(line: str) -> SessionInfo:
    server_pid = server_start = 0
    if line.startswith("tmcp-v2:"):
        prefix, _, line = line.partition("|")
        _, pid, started = prefix.split(":", 2)
        if pid.isdecimal() and started.isdecimal():
            server_pid, server_start = int(pid), int(started)
    parts = line.split("|", 11)
    if len(parts) != 12:
        raise TmuxError("unexpected tmux session format")
    (name, attached, windows, created, activity, pane_pid, command, pane_dead,
     session_id, pane_id, pane_in_mode, pane_current_path) = parts
    try:
        return SessionInfo(
            name=name,
            attached=bool(int(attached)),
            windows=int(windows),
            created_epoch=int(created),
            activity_epoch=int(activity),
            pane_pid=int(pane_pid),
            pane_current_command=command,
            pane_dead=bool(int(pane_dead)),
            session_id=session_id,
            pane_id=pane_id,
            pane_in_mode=bool(int(pane_in_mode)),
            pane_current_path=pane_current_path,
            tmux_server_pid=server_pid, tmux_server_start=server_start,
        )
    except ValueError as exc:
        raise TmuxError("invalid numeric field from tmux") from exc


def iso_timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()
