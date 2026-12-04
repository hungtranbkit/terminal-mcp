"""Memanto pilot adapter: flag-gated, bounded, idempotent, fail-open."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from terminal_mcp import memanto_adapter as ma

TOOLS = {"terminal_memory_brief", "terminal_memory_checkpoint"}


class _Stub:
    """Tiny in-process gateway stub: records requests, configurable status."""

    def __init__(self):
        self.status = 200
        self.requests: list[tuple[str, dict, str]] = []
        self.seen_keys: dict[str, str] = {}
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append((self.path, body, self.headers.get("Authorization", "")))
                code = stub.status
                if code == 200 and self.path == "/v1/checkpoints":
                    k = body["idempotency_key"]
                    out = {"id": stub.seen_keys.setdefault(k, f"m_{len(stub.seen_keys)}"), "state": "active"}
                    code = 201
                elif code == 200:
                    out = {"status": "ok", "project": body["project"], "decisions": [], "checkpoints": [],
                           "related": [], "banner": "MEMORY IS NOT LIVE TRUTH"}
                else:
                    out = {"error": "boom"}
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def stub():
    s = _Stub()
    yield s
    s.close()


def _env(tmp_path, url):
    tok = tmp_path / "t.token"
    tok.write_text("mgw_secret_token_value")
    return {"TERMINAL_MCP_MEMANTO_ADAPTER": "1", "TERMINAL_MCP_MEMANTO_URL": url,
            "TERMINAL_MCP_MEMANTO_TOKEN_FILE": str(tok),
            "TERMINAL_MCP_MEMANTO_OUTBOX": str(tmp_path / "outbox.jsonl")}


def test_flag_off_or_half_configured_is_off(tmp_path):
    assert ma.build_from_env({}) is None
    assert ma.build_from_env({"TERMINAL_MCP_MEMANTO_ADAPTER": "1"}) is None
    env = _env(tmp_path, "http://127.0.0.1:9")
    env["TERMINAL_MCP_MEMANTO_TOKEN_FILE"] = str(tmp_path / "missing")
    assert ma.build_from_env(env) is None
    env = _env(tmp_path, "http://127.0.0.1:9")
    env["TERMINAL_MCP_MEMANTO_ADAPTER"] = "0"
    assert ma.build_from_env(env) is None


def test_build_mcp_registers_memory_tools_only_when_enabled(monkeypatch, tmp_path, stub):
    from terminal_mcp.mcp_app import build_mcp

    for k in ("TERMINAL_MCP_MEMANTO_ADAPTER", "TERMINAL_MCP_MEMANTO_URL", "TERMINAL_MCP_MEMANTO_TOKEN_FILE"):
        monkeypatch.delenv(k, raising=False)
    default_names = set(build_mcp()._tool_manager._tools)
    assert not (default_names & TOOLS)
    for k, v in _env(tmp_path, stub.url).items():
        monkeypatch.setenv(k, v)
    enabled_names = set(build_mcp()._tool_manager._tools)
    assert enabled_names - default_names == TOOLS


def test_brief_and_checkpoint_roundtrip_idempotent(tmp_path, stub):
    a = ma.build_from_env(_env(tmp_path, stub.url))
    assert "mgw_secret" not in repr(a)
    b = a.brief("proj", task="T1")
    assert b["status"] == "ok" and "latency_ms" in b
    kw = dict(project="proj", task="T1", summary="done; password=hunter2xyz", reason="handoff",
              agent="claude", branch="feat/x", commit="abc1234", handoff_to="codex",
              decisions=["d1"], next_steps=["n1"] * 50)
    r1, r2 = a.checkpoint(**kw), a.checkpoint(**kw)
    assert r1["status"] == r2["status"] == "ok" and r1["id"] == r2["id"]
    path, body, auth = stub.requests[-1]
    assert path == "/v1/checkpoints" and auth == "Bearer mgw_secret_token_value"
    assert "hunter2xyz" not in body["summary"]
    assert len(body["next_steps"]) == ma.MAX_LIST
    assert body["node"] and body["observed_at"]


def test_invalid_reason_rejected_locally(tmp_path, stub):
    a = ma.build_from_env(_env(tmp_path, stub.url))
    assert a.checkpoint(project="p", task="t", summary="s", reason="merge")["error"] == "INVALID_REASON"
    assert stub.requests == []


def test_denied_is_not_degraded(tmp_path, stub):
    stub.status = 403
    a = ma.build_from_env(_env(tmp_path, stub.url))
    assert a.brief("other")["status"] == "denied"


def test_server_error_spools_then_flushes(tmp_path, stub):
    stub.status = 500
    a = ma.build_from_env(_env(tmp_path, stub.url))
    r = a.checkpoint(project="p", task="t", summary="s", reason="interrupt")
    assert r["status"] == "spooled"
    assert oct((tmp_path / "outbox.jsonl").stat().st_mode & 0o777) == "0o600"
    assert a.brief("p")["status"] == "degraded"
    stub.status = 200
    assert a.flush_outbox() == {"replayed": 1, "remaining": 0}


def test_unreachable_is_bounded_fail_open(tmp_path):
    env = _env(tmp_path, "http://10.255.255.1:9")  # blackhole: forces timeout path
    env["TERMINAL_MCP_MEMANTO_TIMEOUT"] = "0.3"
    a = ma.build_from_env(env)
    t = time.monotonic()
    assert a.brief("p")["status"] == "degraded"
    assert a.checkpoint(project="p", task="t", summary="s")["status"] == "spooled"
    assert time.monotonic() - t < 3.0


def test_flush_is_bounded_when_gateway_still_down(tmp_path, stub):
    """QA (memanto-qa-20261204): terminal_memory_checkpoint flushes first; with N spooled
    items and a dead gateway that used to cost N x (timeout x 2) before the new checkpoint."""
    stub.status = 500
    a = ma.build_from_env(_env(tmp_path, stub.url))
    for i in range(8):
        assert a.checkpoint(project="p", task="t", summary=f"s{i}", reason="progress")["status"] == "spooled"
    before = len(stub.requests)
    assert a.flush_outbox() == {"replayed": 0, "remaining": 8}
    assert len(stub.requests) - before == 2  # first item only (1 try + 1 retry), then stop
    stub.status = 200
    assert a.flush_outbox(max_items=5) == {"replayed": 5, "remaining": 3}
    assert a.flush_outbox() == {"replayed": 3, "remaining": 0}
