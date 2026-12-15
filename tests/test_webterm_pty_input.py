"""Exercise real POSIX PTY input without starting SSH, tmux, or a shell."""

import errno
import os
import select
import threading
import time

import anyio
import pytest

from terminal_mcp import webterm


@pytest.fixture(params=[webterm.SshWebTerminalProcess, webterm.WebTerminalProcess])
def raw_pty(request):
    pty = pytest.importorskip("pty")
    import tty

    master, slave = pty.openpty()
    try:
        tty.setraw(slave)
        os.set_blocking(master, False)
        os.set_blocking(slave, False)
        proc = request.param.__new__(request.param)
        proc.master_fd = master
        proc.readonly = proc._closed = False
        yield proc, slave
    finally:
        os.close(slave)
        os.close(master)


def read_available(fd):
    chunks = []
    while select.select([fd], [], [], 0)[0]:
        chunks.append(os.read(fd, 65536))
    return b"".join(chunks)


def test_real_pty_completes_short_writes_after_interrupt_and_backpressure(raw_pty, monkeypatch):
    proc, slave = raw_pty
    payload = ("ụụ" * 10922 + "abc\r").encode()
    assert len(payload) == webterm.MAX_INPUT_FRAME_BYTES
    write = os.write
    attempts = []
    received = bytearray()
    done = threading.Event()

    def interrupted_write(fd, data):
        if fd != proc.master_fd:
            return write(fd, data)
        attempts.append(len(data))
        if len(attempts) == 1:
            raise InterruptedError(errno.EINTR, "test interruption")
        return write(fd, data[:4096])

    def slow_reader():
        time.sleep(0.08)
        while not done.wait(0.005):
            received.extend(read_available(slave))

    monkeypatch.setattr(webterm.os, "write", interrupted_write)
    reader = threading.Thread(target=slow_reader)
    reader.start()
    try:
        assert proc.write(payload) == len(payload)
    finally:
        done.set()
        reader.join(timeout=2)
    assert not reader.is_alive()
    received.extend(read_available(slave))
    assert received == payload
    assert attempts[0] == attempts[1] == len(payload)
    assert len(attempts) > 16


def test_pty_reports_only_bytes_written_on_error(raw_pty, monkeypatch):
    proc, slave = raw_pty
    write = os.write

    def fail_after_prefix(fd, data):
        if fd != proc.master_fd:
            return write(fd, data)
        if bytes(data) == b"prefix\r":
            return write(fd, data[:6])
        raise OSError(errno.EIO, "test I/O error")

    monkeypatch.setattr(webterm.os, "write", fail_after_prefix)
    assert proc.write(b"prefix\r") == 6
    assert read_available(slave) == b"prefix"


def test_pty_rejects_oversize_readonly_and_closed(raw_pty):
    proc, slave = raw_pty
    assert proc.write(b"x" * (webterm.MAX_INPUT_FRAME_BYTES + 1)) == 0
    proc.readonly = True
    assert proc.write(b"x\r") == 0
    proc.readonly = False
    proc._closed = True
    assert proc.write(b"x\r") == 0
    assert read_available(slave) == b""


def test_pty_stalled_reader_has_deadline(raw_pty, monkeypatch):
    proc, slave = raw_pty
    monkeypatch.setattr(webterm, "PTY_WRITE_TIMEOUT_SECONDS", 0.15)
    data = b"x" * 65535 + b"\r"
    start = time.monotonic()
    count = proc.write(data)
    assert time.monotonic() - start < 1
    assert 0 < count < len(data)
    assert read_available(slave) == data[:count]


def test_pty_worker_stops_on_cancellation(raw_pty):
    proc, slave = raw_pty
    payload = b"x" * 65535 + b"\r"

    async def cancel_writer():
        start = anyio.current_time()
        with anyio.move_on_after(0.1) as scope:
            await anyio.to_thread.run_sync(
                lambda: proc.write(payload, check_cancelled=anyio.from_thread.check_cancelled)
            )
        assert scope.cancelled_caught
        assert anyio.current_time() - start < 1

    anyio.run(cancel_writer)
    received = read_available(slave)
    assert received and received == payload[:len(received)] and b"\r" not in received
    time.sleep(0.03)
    assert read_available(slave) == b""


@pytest.mark.parametrize("readonly", [False, True])
def test_pty_pump_acknowledges_bytes_and_keeps_resize_order(raw_pty, readonly):
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute
    from starlette.testclient import TestClient

    proc, slave = raw_pty
    proc.readonly = readonly
    proc.alive = lambda: True
    read = proc.read
    proc.read = lambda timeout: read(0.02)
    before_resize = []

    def resize(cols, rows):
        before_resize.append((cols, rows, read_available(slave)))

    proc.resize = resize

    async def terminal(ws):
        await ws.accept()
        await webterm.pump_websocket(ws, proc)

    with TestClient(Starlette(routes=[WebSocketRoute("/ws", terminal)])) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_bytes(b"desktop")
            ws.send_json({"type": "resize", "cols": 80, "rows": 24})
            ws.send_json({"type": "input", "id": 1, "data": "ụụ\r"})
            assert ws.receive_json() == {
                "type": "input_ack", "id": 1, "complete": not readonly,
                "forwarded": 0 if readonly else 7,
            }
            ws.send_json({"type": "input", "id": 2, "data": "ụ" * 21846})
            assert ws.receive_json() == {
                "type": "input_ack", "id": 2, "complete": False, "forwarded": 0,
            }
    assert before_resize == [(80, 24, b"" if readonly else b"desktop")]
    assert read_available(slave) == (b"" if readonly else "ụụ\r".encode())
