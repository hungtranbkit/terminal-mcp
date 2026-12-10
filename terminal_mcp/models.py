from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class SessionInfo:
    name: str
    attached: bool
    windows: int
    created_epoch: int
    activity_epoch: int
    pane_pid: int
    pane_current_command: str
    pane_dead: bool
    # tmux's own stable identifiers (e.g. "$3", "%7") -- unlike `name`,
    # never reused by a *different* session/pane while the tmux server
    # keeps running, even if a session with the same name is later killed
    # and recreated. See SessionIdentity (core.py) / P0-2 identity pinning.
    session_id: str = ""
    pane_id: str = ""
    # tmux's own "#{pane_in_mode}" -- true while the pane is in copy-mode
    # (a human scrolled it, or an errant key sequence entered it) or any
    # other tmux client mode. In this state tmux itself intercepts
    # keystrokes for its own scrollback/search/selection UI -- they never
    # reach the underlying program's pty at all, regardless of what
    # pane_current_command reports (the foreground process is unaffected
    # and unaware). See _input_guard (core.py) / P0 audit finding #14.
    pane_in_mode: bool = False
    # tmux's own "#{pane_current_path}" -- the pane's current working
    # directory, resolved fresh from tmux each call (never inferred/
    # guessed). Used by the Kill-session-with-reopen-metadata flow
    # (core.py's terminal_kill_session) to opportunistically capture a
    # real, observed cwd at kill time -- still re-validated against
    # config.session_lifecycle.allowed_cwd_roots before ever being
    # trusted for a Reopen, exactly like any other working_directory
    # input (see lifecycle.py's resolve_cwd).
    pane_current_path: str = ""
    tmux_server_pid: int = 0
    tmux_server_start: int = 0
    # Reader-thread health (task: "P0 WINDOWS SESSION STATE-LOSS / STALE
    # STREAM", item 7's own "stream_source, reader_alive... surface
    # STREAM_STALLED instead of pretending healthy"). Only meaningful
    # for backends with a real background reader thread to supervise
    # (currently WindowsSessionBackend) -- None on tmux (no equivalent
    # concept: tmux is its own separate server process, not a thread
    # this project's own process could ever observe dying) rather than
    # a fabricated True/False that would imply a check that never ran.
    reader_alive: bool | None = None
    reader_restarts: int = 0
    # P0 CONTROL-PLANE HOTFIX (task: "P0 AUDIT/RECOVERY -- window/window2
    # transcript collision"): the --resume/conversation identifier the
    # session's own foreground agent process was launched with, when
    # detectable (e.g. Claude Code's `claude --resume <uuid>`). None when
    # the foreground process isn't a recognized agent CLI, when it was
    # launched WITHOUT --resume (a fresh conversation -- not a conflict
    # signal), or when the resolver simply can't determine it (best-
    # effort, same philosophy as pane_current_command). Currently
    # populated on the Windows backend only (see
    # windows_backend._win32_foreground_command_line) -- the real
    # incident this exists to catch (a manual recovery mistake reusing
    # one Claude Code transcript id across TWO logical sessions,
    # `window` and `window2` on dell-5530) happened there; tmux.py leaves
    # this None (known gap, not yet implemented for Linux/macOS). Lets a
    # fleet-wide doctor check (doctor.py's `conversations` command)
    # detect two different sessions sharing one underlying agent
    # conversation -- a real cross-session-input-collision risk, not
    # just a cosmetic one.
    resume_conversation_id: str | None = None


@dataclass(frozen=True)
class SessionIdentity:
    """Canonical identity a binding/watch pins itself to at creation time,
    and re-resolves + compares against immediately before every send. A
    mismatch (session name recycled onto a different tmux session, or the
    pane replaced within the same session) means the target that was
    originally bound/watched no longer exists -- sending to whatever now
    answers to that session name would be sending to the wrong place."""
    name: str
    session_id: str
    pane_id: str
    created_epoch: int
    pane_pid: int = 0
    tmux_server_pid: int = 0
    tmux_server_start: int = 0

    @property
    def lease_key(self) -> str:
        # tmux IDs reset when its server restarts. Include process identity
        # so a lease for a dead incarnation cannot block its replacement.
        return f"{self.session_id}:{self.pane_id}:{self.created_epoch}:{self.pane_pid}"

    def instance_token(self, node_id: str) -> str:
        return hashlib.sha256(f"{node_id}\0{self.tmux_server_pid}:{self.tmux_server_start}:{self.lease_key}".encode()).hexdigest()

    @classmethod
    def from_session_info(cls, info: SessionInfo) -> "SessionIdentity":
        return cls(name=info.name, session_id=info.session_id, pane_id=info.pane_id,
                  created_epoch=info.created_epoch, pane_pid=info.pane_pid,
                  tmux_server_pid=info.tmux_server_pid, tmux_server_start=info.tmux_server_start)

    def matches(self, other: "SessionIdentity") -> bool:
        # session_id is tmux's own never-reused-while-alive identifier --
        # the authoritative check. pane_id is compared too (a session can
        # keep its session_id while its active pane is killed/replaced);
        # created_epoch is a third, redundant corroboration in case a
        # tmux build/version ever leaves session_id or pane_id blank.
        # tmux session/pane IDs can restart from $0/%0 when the server exits
        # after its last session is killed. `session_created` has only
        # second resolution, so rapid recreation can repeat those three
        # values. The pane process ID distinguishes that new incarnation.
        return (self.session_id == other.session_id and self.pane_id == other.pane_id
                and self.created_epoch == other.created_epoch
                and (not self.pane_pid or not other.pane_pid or self.pane_pid == other.pane_pid))
