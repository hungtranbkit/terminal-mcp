"""Mobile native input contract against the real terminal page and xterm assets."""

import json
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from terminal_mcp.dashboard import WEBTERM_HTML, _nav_page


@pytest.mark.browser_smoke
@pytest.mark.parametrize("width", [320, 390, 1280])
def test_native_input_requires_ready_and_explicit_send(width):
    playwright = pytest.importorskip("playwright.sync_api")
    assets = Path(__file__).resolve().parents[1] / "terminal_mcp" / "vendor" / "xterm"
    received = []
    requests = []
    sockets = []

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/dashboard/terminal":
            route.fulfill(content_type="text/html", body=_nav_page(WEBTERM_HTML, "terminal"))
        elif path.startswith("/dashboard/assets/"):
            route.fulfill(path=assets / Path(path).name)
        elif path.endswith("/ssh"):
            route.fulfill(json={"verified": True, "status": "verified"})
        else:
            route.fulfill(json={})

    def open_socket(socket):
        sockets.append(socket)
        def record(message):
            if isinstance(message, bytes):
                received.append(message)
            else:
                payload = json.loads(message)
                if payload["type"] == "input":
                    requests.append(payload)
        socket.on_message(record)

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless=True
        )
        context = browser.new_context(viewport={"width": width, "height": 844})
        context.route("**/*", serve)
        context.route_web_socket("**/dashboard/ws/terminal*", open_socket)
        context.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
            configurable: true, value: {readText: async () => 'hostname\\nwhoami — tiếng Việt'}
        });""")
        page = context.new_page()
        page.goto("http://localhost/dashboard/terminal?transport=ssh&node_id=worker")
        for _ in range(40):
            if sockets:
                break
            page.wait_for_timeout(50)
        assert len(sockets) == 1
        draft = page.locator("#mobileDraft")
        send = page.locator("#mobileSend")
        playwright.expect(draft).to_be_disabled()
        playwright.expect(send).to_be_disabled()
        sockets[0].send('{"type":"ready","readonly":false,"input_ack":true}')
        playwright.expect(page.locator("#connPill")).to_contain_text("LIVE")
        playwright.expect(draft).to_be_enabled()
        if width == 1280:
            playwright.expect(page.locator("#mobileInput")).not_to_be_visible()
            page.locator(".xterm-helper-textarea").focus()
            page.keyboard.type("pwd")
            for _ in range(40):
                if b"".join(received) == b"pwd":
                    break
                page.wait_for_timeout(50)
            assert b"".join(received) == b"pwd"
        else:
            playwright.expect(draft).to_be_visible()
            assert draft.bounding_box()["width"] <= width
            page.locator("#mobilePaste").click()
            playwright.expect(draft).to_have_value("hostname\nwhoami — tiếng Việt")
            assert received == []
            send.click()
            playwright.expect(send).to_be_disabled()
            playwright.expect(draft).to_have_value("hostname\nwhoami — tiếng Việt")
            assert len(requests) == 1
            request = requests[0]
            data = "hostname\rwhoami — tiếng Việt\r"
            assert request["data"] == data
            sockets[0].send(json.dumps({"type": "input_ack", "id": request["id"] + 1,
                                        "complete": True, "forwarded": len(data.encode())}))
            playwright.expect(draft).to_have_value("hostname\nwhoami — tiếng Việt")
            playwright.expect(send).to_be_disabled()
            sockets[0].send(json.dumps({"type": "input_ack", "id": request["id"],
                                        "complete": True, "forwarded": len(data.encode())}))
            playwright.expect(draft).to_have_value("")
            page.locator('[data-mobile-key="interrupt"]').click()
            for _ in range(40):
                if received:
                    break
                page.wait_for_timeout(50)
            assert received == [b"\x03"]
        sockets[0].send('{"type":"ready","readonly":true}')
        playwright.expect(draft).to_be_disabled()
        playwright.expect(send).to_be_disabled()
        before = received[:]
        page.evaluate("document.getElementById('mobileSend').click()")
        page.wait_for_timeout(100)
        assert received == before
        sockets[0].close(code=4403)
        playwright.expect(draft).to_be_disabled()
        playwright.expect(page.locator("#connPill")).to_contain_text("từ chối")
        browser.close()


@pytest.fixture
def disposable_terminal_server():
    pty = pytest.importorskip("pty")
    import tty

    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import FileResponse, HTMLResponse, JSONResponse
    from starlette.routing import Route, WebSocketRoute

    from terminal_mcp.webterm import SshWebTerminalProcess, pump_websocket

    assets = Path(__file__).resolve().parents[1] / "terminal_mcp" / "vendor" / "xterm"
    terminals = []

    async def terminal(ws):
        master, slave = pty.openpty()
        tty.setraw(slave)
        os.set_blocking(master, False)
        os.set_blocking(slave, False)
        proc = SshWebTerminalProcess.__new__(SshWebTerminalProcess)
        proc.master_fd = master
        proc.readonly = ws.query_params.get("node_id") == "readonly"
        proc._closed = False
        proc.alive = lambda: True
        terminals.append(slave)
        try:
            await ws.accept()
            await ws.send_json({"type": "ready", "readonly": proc.readonly, "input_ack": True})
            await pump_websocket(ws, proc)
        finally:
            os.close(master)

    async def page(_request):
        return HTMLResponse(_nav_page(WEBTERM_HTML, "terminal"))

    async def asset(request):
        return FileResponse(assets / request.path_params["asset"])

    async def verified(_request):
        return JSONResponse({"verified": True})

    app = Starlette(routes=[
        Route("/dashboard/terminal", page),
        Route("/dashboard/assets/{asset}", asset),
        Route("/dashboard/api/nodes/{node}/ssh", verified),
        WebSocketRoute("/dashboard/ws/terminal", terminal),
    ])
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="websockets",
                                               timeout_graceful_shutdown=3))
        runner = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        runner.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and runner.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{listener.getsockname()[1]}", terminals
        finally:
            server.should_exit = True
            runner.join(timeout=6)
            assert not runner.is_alive()
            for slave in terminals:
                os.close(slave)


@pytest.mark.browser_smoke
def test_mobile_draft_delivery_and_uncertain_reconnect(disposable_terminal_server):
    playwright = pytest.importorskip("playwright.sync_api")
    base, terminals = disposable_terminal_server
    # Exactly 64 KiB on the wire, including a multibyte character and the
    # final Enter. The fixture intentionally leaves the PTY unread at first.
    draft_text = "ụụ" * 10922 + "abc"
    expected = (draft_text + "\r").encode()
    assert len(expected) == 65536
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), headless=True
        )
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
            configurable: true, value: {readText: async () => %s}
        });""" % json.dumps(draft_text))
        page.goto(base + "/dashboard/terminal?transport=ssh&node_id=worker")
        draft = page.locator("#mobileDraft")
        send = page.locator("#mobileSend")
        status = page.locator("#mobileStatus")
        playwright.expect(send).to_be_enabled()
        page.locator("#mobilePaste").click()
        playwright.expect(draft).to_have_value(draft_text)
        with pytest.raises(BlockingIOError):
            os.read(terminals[0], 65536)

        draft.fill(draft_text + "x")
        send.click()
        playwright.expect(status).to_contain_text("64 KiB")
        playwright.expect(draft).to_have_value(draft_text + "x")
        with pytest.raises(BlockingIOError):
            os.read(terminals[0], 65536)

        draft.fill(draft_text)
        send.click()
        playwright.expect(status).to_contain_text("Đang chờ")
        playwright.expect(draft).to_have_value(draft_text)
        received = bytearray()
        deadline = time.monotonic() + 3
        while len(received) < len(expected) and time.monotonic() < deadline:
            try:
                received.extend(os.read(terminals[0], 65536))
            except BlockingIOError:
                time.sleep(0.005)
        assert received == expected
        playwright.expect(draft).to_have_value("")
        playwright.expect(status).to_contain_text("Chưa xác nhận lệnh đã chạy")

        draft.fill(draft_text)
        send.click()
        playwright.expect(status).to_contain_text("Một phần lệnh có thể")
        playwright.expect(send).to_be_enabled()
        assert len(terminals) == 2
        playwright.expect(draft).to_have_value(draft_text)
        with pytest.raises(BlockingIOError):
            os.read(terminals[1], 65536)
        dialogs = []
        def decline_retry(dialog):
            dialogs.append(dialog.message)
            dialog.dismiss()
        page.once("dialog", decline_retry)
        send.click()
        assert len(dialogs) == 1
        playwright.expect(draft).to_have_value(draft_text)
        with pytest.raises(BlockingIOError):
            os.read(terminals[1], 65536)
        browser.close()
