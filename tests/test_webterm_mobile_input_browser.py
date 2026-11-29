"""Mobile native input contract against the real terminal page and xterm assets."""

import os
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
        socket.on_message(lambda message: received.append(message) if isinstance(message, bytes) else None)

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
        sockets[0].send('{"type":"ready","readonly":false}')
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
            for _ in range(40):
                if received:
                    break
                page.wait_for_timeout(50)
            assert received == ["hostname\rwhoami — tiếng Việt\r".encode()]
            playwright.expect(draft).to_have_value("")
            page.locator('[data-mobile-key="interrupt"]').click()
            for _ in range(40):
                if len(received) >= 2:
                    break
                page.wait_for_timeout(50)
            assert received[-1] == b"\x03"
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
