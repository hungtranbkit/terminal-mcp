"""Web terminal: attach a real browser (xterm.js) directly to an existing
tmux session over a WebSocket, via a PTY-wrapped `tmux attach-session`.

This is deliberately a NEW, narrow data-plane primitive, not a rework of
TmuxClient (tmux.py): every existing tmux call in this project is a
request/response subprocess.run (fire a command, read its output, exit)
-- fine for control-plane operations (capture-pane, send-keys, list-
sessions), completely wrong shape for a live interactive terminal, whose
job is streaming a long-lived process's own stdin/stdout. What IS shared
with the rest of the project: the tmux *binary path* (config-driven,
passed in by the caller -- see TmuxClient.binary), the session-name
validation (permissions.valid_session_name, checked by the caller before
ever constructing a WebTerminalProcess), and the fact that the ONLY tmux
subcommand this module is capable of invoking is `attach-session` --
never anything caller/browser-supplied. There is no separate "spawn
arbitrary command" path anywhere in this file.

Security posture:
  - `session` must already be validated and confirmed to name a currently
    EXISTING tmux session by the caller (TerminalService.
    terminal_web_terminal_access) -- this module never creates a session
    and never guesses at one; a request for a session that doesn't exist
    must fail before a WebTerminalProcess is ever constructed.
  - The only flags this class can ever pass to `tmux attach-session` are
    `-r` (read-only client) and `-d` (detach other clients) -- both
    booleans decided entirely by the caller from server-side authorization
    state (TerminalService._read_authorized/_input_authorized), never from
    a raw browser-supplied string.
  - `readonly=True` is enforced TWICE, independently: tmux's own `-r` flag
    (tmux itself refuses to forward keystrokes from a read-only client to
    the pane) AND this class's own `write()` becoming a silent no-op. A
    bug in one layer does not remove the other.
  - Closing this process (browser tab closed, WebSocket dropped) is
    exactly equivalent to any other tmux client disconnecting: tmux
    detaches that one client. The pane/process/session this attach was
    watching is completely unaffected and keeps running -- this class
    never calls kill-session, never touches any client but its own.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import select
import struct
import subprocess
import time
from typing import Any, Callable

import anyio
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from .tmux import default_socket_name

_log = logging.getLogger(__name__)

# Bounds for client-requested resize -- generous enough for any real
# terminal (including a large desktop monitor), never so large that a
# hostile/buggy client can make this process allocate/ioctl something
# absurd. Purely a sanity clamp; tmux itself would reject an insane value
# anyway, this just avoids ever asking it to.
MAX_RESIZE_COLS = 500
MAX_RESIZE_ROWS = 200
READ_CHUNK_BYTES = 65536
# Bounds a single client->server input frame -- normal typed/pasted input
# is nowhere near this; this is only a backstop against a misbehaving or
# hostile client trying to push an unbounded write per message.
MAX_INPUT_FRAME_BYTES = 65536
PTY_READ_POLL_SECONDS = 1.0
PTY_WRITE_TIMEOUT_SECONDS = 2.0
PTY_WRITE_RETRY_MIN_SECONDS = 0.001
PTY_WRITE_RETRY_MAX_SECONDS = 0.01
# JSON can represent each byte as a six-character escape.
MAX_CONTROL_FRAME_CHARS = 6 * MAX_INPUT_FRAME_BYTES + 128


class _PtyInput:
    input_ack = True

    def write(self, data: bytes, *, check_cancelled: Callable[[], None] = lambda: None) -> int:
        """Return the exact number of bytes accepted by the local PTY."""
        if self.readonly or self._closed or len(data) > MAX_INPUT_FRAME_BYTES:
            return 0
        remaining = memoryview(data)
        deadline = time.monotonic() + PTY_WRITE_TIMEOUT_SECONDS
        retry_delay = PTY_WRITE_RETRY_MIN_SECONDS
        while remaining:
            check_cancelled()
            left = deadline - time.monotonic()
            if self._closed or left <= 0:
                break
            try:
                count = os.write(self.master_fd, remaining)
            except InterruptedError:
                continue
            except BlockingIOError:
                # Some PTYs free only a few hundred bytes per drain.
                # Back off while stalled, then poll quickly after progress.
                time.sleep(min(left, retry_delay))
                retry_delay = min(2 * retry_delay, PTY_WRITE_RETRY_MAX_SECONDS)
                continue
            except OSError:
                break
            if not count:
                break
            remaining = remaining[count:]
            retry_delay = PTY_WRITE_RETRY_MIN_SECONDS
        return len(data) - len(remaining)


class WebTerminalProcess(_PtyInput):
    """One PTY-backed `tmux attach-session -t <name>` client process."""

    def __init__(self, tmux_binary: str, session: str, *, readonly: bool, takeover: bool) -> None:
        # Lazy, POSIX-only imports (pty/fcntl/termios don't exist on
        # Windows at all -- a module-level `import fcntl` here used to
        # make node_agent.py itself unimportable on a real Windows node,
        # since it imports this module unconditionally for pump_websocket,
        # which IS shared cross-platform; only this tmux-attach class
        # (never instantiated on Windows -- see node_agent.py's own
        # tmux_binary-vs-WindowsTerminalViewer dispatch) actually needs
        # them. Caught live bootstrapping this project's first real
        # Windows node.
        import pty
        self.session = session
        self.readonly = readonly
        master_fd, slave_fd = pty.openpty()
        # Same server selection TmuxClient._argv makes, for the same
        # reason -- this module builds its own argv (it needs a PTY, so
        # it cannot go through TmuxClient._run), and attaching on the
        # DEFAULT socket while the session itself was created on an
        # isolated one would simply fail to find the session.
        socket_name = default_socket_name()
        args = [tmux_binary, *(("-L", socket_name) if socket_name else ()),
                "attach-session", "-t", session]
        if takeover:
            args.append("-d")
        if readonly:
            args.append("-r")
        try:
            os.set_blocking(master_fd, False)
            self._proc = subprocess.Popen(
                args, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                start_new_session=True, close_fds=True,
                # The peer is xterm.js, even when the HTTP service is headless.
                env={**os.environ, "TERM": "xterm-256color"},
            )
        except BaseException:
            os.close(master_fd)
            raise
        finally:
            # The child has its own dup of the slave fd now (or the Popen
            # call itself failed, in which case there is nothing left to
            # close it for) -- this process's own copy must be closed
            # either way, or the child's stdin/stdout would never see EOF
            # when this end of the pty is later closed.
            os.close(slave_fd)
        self.master_fd = master_fd
        self._closed = False

    def resize(self, cols: object, rows: object) -> None:
        import fcntl
        import termios
        if not isinstance(cols, int) or not isinstance(rows, int) or isinstance(cols, bool) or isinstance(rows, bool):
            return
        cols = max(1, min(MAX_RESIZE_COLS, cols))
        rows = max(1, min(MAX_RESIZE_ROWS, rows))
        with contextlib.suppress(OSError):
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def read(self, timeout: float = PTY_READ_POLL_SECONDS) -> bytes | None:
        """Blocking (bounded by `timeout`) read of whatever the pty has
        buffered right now. Returns b"" on EOF (the attach client process
        exited -- e.g. the session itself was killed out of band), None
        on a plain timeout (nothing to read yet; caller should loop and
        re-check liveness/cancellation)."""
        if self._closed:
            return b""
        try:
            ready, _, _ = select.select([self.master_fd], [], [], timeout)
        except OSError:
            return b""
        if not ready:
            return None
        try:
            return os.read(self.master_fd, READ_CHUNK_BYTES)
        except (BlockingIOError, InterruptedError):
            return None
        except OSError:
            return b""

    def alive(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def close(self) -> None:
        """Terminates ONLY this attach client process. tmux treats that
        exactly like any other client disconnecting (SIGHUP on its pty) --
        it detaches this one client. The session/pane/underlying program
        this was attached to is completely unaffected and keeps running;
        this never calls kill-session and never touches any other client
        that may also be attached."""
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._proc.terminate()
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=2)
        with contextlib.suppress(Exception):
            self._proc.kill()
        with contextlib.suppress(OSError):
            os.close(self.master_fd)


async def pump_websocket(websocket: WebSocket, proc: Any) -> None:
    """Bidirectional bridge between an already-`accept()`ed WebSocket and
    an already-spawned WebTerminalProcess -- or any OTHER object with the
    same shape (`read(timeout) -> bytes|None`, `write(bytes)`,
    `resize(cols, rows)`, `alive() -> bool`, `close()`) -- this function
    itself never constructs or type-checks `proc`, only calls those five
    methods, so a non-tmux backend's own equivalent (windows_webterm.py's
    `WindowsTerminalViewer`, used by node_agent.py's remote-node WS
    route) reuses this exact pump unmodified. `proc` is typed `Any`
    rather than `WebTerminalProcess` specifically for this reason -- the
    real contract is this docstring's method list, not the class name.
    Returns once either side has closed; the caller is responsible for
    `proc.close()` afterward (this function never assumes it owns the
    process's lifetime beyond the pump itself, so a caller can inspect/
    log state after this returns).

    Wire protocol, deliberately minimal:
      server -> client: BINARY frames are raw pty output bytes (exactly
        what a real terminal emulator would receive); TEXT frames are
        small JSON control messages (`{"type": "ready", ...}` once, right
        after accept -- sent by the caller, not this function --  and
        `{"type": "closed", ...}` right before this function closes the
        socket itself).
      client -> server: BINARY frames are raw keystroke bytes, written to
        the pty verbatim (a no-op if the process is read-only -- see
        WebTerminalProcess.write); TEXT frames are JSON control messages,
        including `{"type": "resize", "cols": N, "rows": N}`. POSIX input requests carry an id and UTF-8 text;
        input_ack reports bytes accepted by the PTY. Any
        other/malformed text frame is silently ignored rather than
        tearing down the connection -- a forward-compatible client
        sending a message type this server doesn't understand yet should
        never be treated as an error.
    """
    send_lock = anyio.Lock()

    async def _close(reason: str) -> None:
        async with send_lock:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_json({"type": "closed", "reason": reason})
                await websocket.close(code=1011 if reason == "input_incomplete" else 1000)

    async def _from_pty() -> None:
        while True:
            chunk = await anyio.to_thread.run_sync(proc.read, PTY_READ_POLL_SECONDS)
            if chunk is None:
                if not proc.alive():
                    break
                continue
            if chunk == b"":
                break
            if websocket.client_state != WebSocketState.CONNECTED:
                break
            try:
                async with send_lock:
                    await websocket.send_bytes(chunk)
            except Exception:
                break
        with contextlib.suppress(Exception):
            await _close("session_client_exited")
        # EOF must stop the receive task too: a connected browser may never
        # send another frame after its tmux attach client has exited.
        tg.cancel_scope.cancel()

    async def _write_input(data: bytes) -> int | None:
        if getattr(proc, "readonly", False) or len(data) > MAX_INPUT_FRAME_BYTES:
            return 0
        if getattr(proc, "input_ack", False):
            return await anyio.to_thread.run_sync(
                lambda: proc.write(data, check_cancelled=anyio.from_thread.check_cancelled)
            )
        await anyio.to_thread.run_sync(proc.write, data)
        return None

    incoming, frames = anyio.create_memory_object_stream[dict](0)

    async def _receive_frames() -> None:
        async with incoming:
            try:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    # One read ahead lets a disconnect cancel an in-flight
                    # write without adding an unbounded input queue.
                    await incoming.send(message)
            except WebSocketDisconnect:
                pass
            finally:
                tg.cancel_scope.cancel()

    async def _from_ws() -> None:
        async for message in frames:
            data = message.get("bytes")
            if data is not None:
                written = await _write_input(data)
                if written is not None and written != len(data) and not getattr(proc, "readonly", False):
                    await _close("input_incomplete")
                    return
                continue
            payload = _control_message(message.get("text"))
            if payload is None:
                continue
            if payload.get("type") == "resize":
                proc.resize(payload.get("cols"), payload.get("rows"))
            elif payload.get("type") == "input" and getattr(proc, "input_ack", False):
                request_id, value = payload.get("id"), payload.get("data")
                if type(request_id) is not int or not 0 < request_id <= 2**53 - 1 or not isinstance(value, str):
                    continue
                try:
                    data = value.encode("utf-8")
                except UnicodeEncodeError:
                    data = b""
                written = await _write_input(data) if data else 0
                complete = bool(data) and written == len(data)
                async with send_lock:
                    await websocket.send_json({"type": "input_ack", "id": request_id,
                                               "complete": complete, "forwarded": written})
                    if not complete and written:
                        await websocket.close(code=1011)
                        return

    async with frames, anyio.create_task_group() as tg:
        tg.start_soon(_from_pty)
        tg.start_soon(_receive_frames)
        try:
            await _from_ws()
        except WebSocketDisconnect:
            pass
        finally:
            tg.cancel_scope.cancel()


def _control_message(text: str | None) -> dict | None:
    if text is None or len(text) > MAX_CONTROL_FRAME_CHARS:
        return None
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


class SshWebTerminalProcess(_PtyInput):
    """PTY for a strict SSH attach to a fixed managed tmux session.

    The browser only owns the SSH attach process. Closing it disconnects
    this tmux client and leaves the remote tmux session and jobs running.
    """

    def __init__(self, argv: list[str], *, readonly: bool) -> None:
        import pty
        self.session = "managed-ssh-terminal"
        self.readonly = readonly
        master_fd, slave_fd = pty.openpty()
        try:
            os.set_blocking(master_fd, False)
            self._proc = subprocess.Popen(argv, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                                          start_new_session=True, close_fds=True,
                                          env={**os.environ, "TERM": "xterm-256color"})
        except BaseException:
            os.close(master_fd)
            raise
        finally:
            os.close(slave_fd)
        self.master_fd = master_fd
        self._closed = False

    def resize(self, cols: object, rows: object) -> None:
        import fcntl
        import termios
        if not isinstance(cols, int) or not isinstance(rows, int) or isinstance(cols, bool) or isinstance(rows, bool):
            return
        cols, rows = max(1, min(MAX_RESIZE_COLS, cols)), max(1, min(MAX_RESIZE_ROWS, rows))
        with contextlib.suppress(OSError):
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def read(self, timeout: float = PTY_READ_POLL_SECONDS) -> bytes | None:
        if self._closed:
            return b""
        try:
            ready, _, _ = select.select([self.master_fd], [], [], timeout)
            if not ready:
                return None
            return os.read(self.master_fd, READ_CHUNK_BYTES)
        except (BlockingIOError, InterruptedError):
            return None
        except OSError:
            return b""

    def alive(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._proc.terminate()
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=2)
        with contextlib.suppress(Exception):
            self._proc.kill()
        with contextlib.suppress(OSError):
            os.close(self.master_fd)
