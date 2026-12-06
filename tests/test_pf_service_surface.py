"""PF service surface (/pf/mcp): AUTHENTICATED_WRITE_SURFACE_ABSENT, minimal.

Unit tests for the config, the credential store, the verifier and the admin
CLI, then a real-HTTP E2E: uvicorn on 127.0.0.1:<random>, the SDK bearer
middleware with the REAL verifier (no auth injection, no monkeypatched
MCPServer), a real DirectTaskSupervisor with pf-fence-v1 ON behind the same
CompactTerminalTools `/mcp` uses, and a recording receiver.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import sqlite3
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from terminal_mcp import pf_service_surface as surface
from terminal_mcp import pf_service_token
from terminal_mcp.compact_tools import CompactTerminalTools
from terminal_mcp.direct_task import DirectTaskStore, DirectTaskSupervisor
from terminal_mcp.node_credentials import GRACE, NodeCredentialStore
from terminal_mcp.run_journal import RunJournalStore
from tests.test_pf_fence_v1 import AUTH, Clock, Receiver, _Terminal, fence

PRINCIPAL = "projectflow-supervisor-staging"
STATUS_ONLY = "projectflow-status-staging"
UNBOUND = "projectflow-unbound-staging"


# -- configuration ---------------------------------------------------------------------

def test_off_by_default():
    assert surface.enabled({}) is False
    assert surface.build_from_env(object(), environ={}) is None


@pytest.mark.parametrize("raw", ["x", "a=", "a=pf.admin", "a b=pf.status", "a=pf.status,a=pf.status",
                                 "a=pf.status+shell"])
def test_invalid_principal_bindings_refuse_to_start(raw):
    with pytest.raises(surface.SurfaceConfigError):
        surface.parse_principals(raw)


def test_principal_bindings_parse():
    assert surface.parse_principals(f"{PRINCIPAL}=pf.supervise+pf.status, {STATUS_ONLY}=pf.status") == {
        PRINCIPAL: frozenset({"pf.supervise", "pf.status"}), STATUS_ONLY: frozenset({"pf.status"})}
    assert surface.parse_principals("") == {}


def test_allowlist_defaults_to_loopback_and_never_everything():
    assert surface.parse_allowed_cidrs("") == surface.LOOPBACK_CIDRS
    assert len(surface.parse_allowed_cidrs("100.81.85.120/32")) == 3
    for bad in ("0.0.0.0/0", "::/0", "nonsense", "10.0.0.1/8"):
        with pytest.raises(surface.SurfaceConfigError):
            surface.parse_allowed_cidrs(bad)
    for bad in ("0.0.0.0", "::", "host", "fd7a:115c:a1e0::1"):
        with pytest.raises(surface.SurfaceConfigError):
            surface.parse_binds(bad)


# -- store, verifier, CLI ---------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    return surface.ServiceCredentialStore(tmp_path / "svc.db")


def mint(store, principal, tmp_path, name=None):
    out = tmp_path / (name or f"{principal}-{secrets.token_hex(4)}.secret")
    assert pf_service_token.main(["mint" if not [c for c in store.list_for(principal) if c.status == "ACTIVE"]
                                  else "rotate", principal, "--out", str(out), "--db", str(store.path)]) == 0
    return out.read_text()


def test_cli_secret_goes_only_to_a_new_0600_file(store, tmp_path, capsys):
    out = tmp_path / "tok"
    assert pf_service_token.main(["mint", PRINCIPAL, "--out", str(out), "--db", str(store.path)]) == 0
    token = out.read_text()
    printed = capsys.readouterr().out
    assert token and token not in printed and json.loads(printed)["token_id"]
    assert oct(os.stat(out).st_mode & 0o777) == "0o600"
    assert token.encode() not in store.path.read_bytes(), "only the hash is at rest"
    with pytest.raises(SystemExit):
        pf_service_token.main(["mint", PRINCIPAL, "--out", str(out), "--db", str(store.path)])  # no overwrite
    with pytest.raises(SystemExit):
        pf_service_token.main(["mint", PRINCIPAL, "--out", str(tmp_path / "t2"), "--db", str(store.path)])
    events = [r["event"] for r in store.audit_rows()]
    assert events == ["MINTED"]
    assert all(token not in json.dumps(r) for r in store.audit_rows())


def run(coro):
    return asyncio.run(coro)


def test_verifier_binds_the_principal_server_side(store, tmp_path):
    token = mint(store, PRINCIPAL, tmp_path)
    verifier = surface.PfServiceTokenVerifier(store, {PRINCIPAL: frozenset({"pf.supervise", "pf.status"})})
    access = run(verifier.verify_token(token))
    assert access.client_id == PRINCIPAL and set(access.scopes) == {"pf.supervise", "pf.status"}
    assert token not in access.token
    assert run(verifier.verify_token("")) is None
    assert run(verifier.verify_token("not-a-token")) is None
    unbound = mint(store, UNBOUND, tmp_path)
    assert run(verifier.verify_token(unbound)) is None
    assert [r["event"] for r in store.audit_rows()][-1] == "PRINCIPAL_UNBOUND"


def test_rotation_grace_then_revocation(store, tmp_path):
    verifier = surface.PfServiceTokenVerifier(store, {PRINCIPAL: frozenset({"pf.status"})})
    old = mint(store, PRINCIPAL, tmp_path)
    new = mint(store, PRINCIPAL, tmp_path)  # rotate: old -> GRACE
    assert {c.status for c in store.list_for(PRINCIPAL)} == {"ACTIVE", GRACE}
    assert run(verifier.verify_token(old)) is not None and run(verifier.verify_token(new)) is not None
    old_id = next(c.token_id for c in store.list_for(PRINCIPAL) if c.status == GRACE)
    assert pf_service_token.main(["revoke", PRINCIPAL, "--token-id", old_id, "--db", str(store.path)]) == 0
    assert run(verifier.verify_token(old)) is None, "revocation is immediate"
    assert run(verifier.verify_token(new)) is not None


def test_expired_grace_is_refused(store, tmp_path):
    verifier = surface.PfServiceTokenVerifier(store, {PRINCIPAL: frozenset({"pf.status"})})
    old = mint(store, PRINCIPAL, tmp_path)
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE node_credentials SET status='GRACE', expires_at='2000-01-01T00:00:00+00:00'")
    assert run(verifier.verify_token(old)) is None
    assert store.audit_rows()[-1]["detail"] == "EXPIRED"


def test_a_node_token_never_verifies_on_the_service_surface(store, tmp_path):
    nodes = NodeCredentialStore(tmp_path / "nodes.db")
    _, node_token = nodes.rotate("hp-linux")
    verifier = surface.PfServiceTokenVerifier(store, {"hp-linux": frozenset({"pf.supervise"})})
    assert run(verifier.verify_token(node_token)) is None


def test_the_surface_exposes_exactly_three_tools(store):
    verifier = surface.PfServiceTokenVerifier(store, {})
    server = surface.build_pf_mcp(object(), verifier, resource_url="http://127.0.0.1:1/pf/mcp")
    names = {t.name for t in run(server.list_tools())}
    assert names == {"supervise", "supervise_status", "supervise_capabilities"}


# -- real HTTP E2E -----------------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stack:
    """The surface on a real loopback socket; restartable over the same state."""

    def __init__(self, tmp_path, principals):
        import uvicorn  # noqa: F401
        self.tmp, self.principals = tmp_path, principals
        self.receiver, self.clock = Receiver(), Clock()
        self.store = surface.ServiceCredentialStore(tmp_path / "svc.db")
        self.port = _free_port()
        self.uv = None

    def start(self):
        import uvicorn
        tools = CompactTerminalTools(_Terminal(), object(), run_journal=RunJournalStore(self.tmp / "j.db"),
                                     sleep=lambda _s: None)
        tools.direct_tasks = DirectTaskSupervisor(
            DirectTaskStore(self.tmp / "direct.db"), send=lambda *a: pytest.fail("unpinned send"),
            pinned_send=self.receiver.pinned_send, require_instance=True, fence_enabled=True,
            fence_authorities={AUTH: frozenset({PRINCIPAL})}, status=self.receiver.status,
            tail=self.receiver.tail, clock=self.clock, settle_seconds=1)
        self.tools = tools
        app = surface.build_pf_app(tools, store=self.store, principals=self.principals,
                                   allowed_cidrs=surface.LOOPBACK_CIDRS, port=self.port)
        self.uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning",
                                                log_config=None, lifespan="on"))
        self.thread = threading.Thread(target=self.uv.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 15
        while not self.uv.started and time.time() < deadline:
            time.sleep(0.05)
        assert self.uv.started
        return self

    def stop(self):
        self.uv.should_exit = True
        self.thread.join(10)

    def call(self, token, tool, arguments=None, *, raw=False):
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                   "MCP-Protocol-Version": "2025-06-18"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments or {}}}
        response = httpx.post(f"http://127.0.0.1:{self.port}{surface.PATH}", headers=headers, json=body,
                              timeout=30)
        if raw:
            return response
        assert response.status_code == 200, (response.status_code, response.text[:300])
        result = response.json()["result"]
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])

    def rows(self):
        with sqlite3.connect(self.tmp / "direct.db") as conn:
            return conn.execute("SELECT task_id FROM direct_tasks").fetchall()


@pytest.fixture
def stack(tmp_path):
    s = Stack(tmp_path, {PRINCIPAL: frozenset({"pf.supervise", "pf.status"}),
                         STATUS_ONLY: frozenset({"pf.status"})}).start()
    s.token = mint(s.store, PRINCIPAL, tmp_path)
    yield s
    s.stop()


def supervise_args(key="pf:1:1:0", generation=2, holder="pf-host-a:1", target="session:n1/agent-a"):
    return {"target": target, "text": "echo go", "idempotency_key": key,
            "args": {"mode": "shell", "fence": fence(generation, holder)}}


def test_missing_wrong_revoked_and_unbound_tokens_get_401(stack, tmp_path):
    unbound = mint(stack.store, UNBOUND, tmp_path)
    revoked = mint(stack.store, STATUS_ONLY, tmp_path)
    pf_service_token.main(["revoke", STATUS_ONLY, "--db", str(stack.store.path)])
    for token in (None, "garbage", revoked, unbound, f"{stack.token}x"):
        response = stack.call(token, "supervise_capabilities", raw=True)
        assert response.status_code == 401, (token is None, response.status_code)
    assert stack.receiver.sends == [] and stack.rows() == []
    assert {"VERIFY_REFUSED", "PRINCIPAL_UNBOUND"} <= {r["event"] for r in stack.store.audit_rows()}


def test_status_scope_cannot_supervise(stack, tmp_path):
    status_token = mint(stack.store, STATUS_ONLY, tmp_path)
    caps = stack.call(status_token, "supervise_capabilities")
    assert caps["status"] == "OK" and "pf-fence-v1" in caps["capabilities"]
    denied = stack.call(status_token, "supervise", supervise_args())
    assert denied["error"] == "PF_SCOPE_DENIED" and denied["required_scope"] == "pf.supervise"
    assert stack.receiver.sends == [] and stack.rows() == []
    assert stack.store.audit_rows()[-1]["event"] == "SCOPE_DENIED"


def test_bound_principal_dispatches_through_the_same_supervisor(stack):
    out = stack.call(stack.token, "supervise", supervise_args())
    assert out.get("fence") == {"authority": AUTH, "accepted": 2}, out
    assert len(stack.receiver.sends) == 1
    status = stack.call(stack.token, "supervise_status", {"idempotency_key": "pf:1:1:0"})
    assert status["status"] != "FAILED" and status.get("task", status).get("task_id")


def test_principal_not_bound_to_the_fence_authority_is_refused(tmp_path):
    other = "projectflow-other-staging"
    s = Stack(tmp_path, {other: frozenset({"pf.supervise", "pf.status"})}).start()
    try:
        token = mint(s.store, other, tmp_path)
        out = s.call(token, "supervise", supervise_args())
        assert out["error"] == "FENCE_PRINCIPAL_NOT_AUTHORIZED", out
        assert s.receiver.sends == [] and s.rows() == []
    finally:
        s.stop()


def test_unlisted_arguments_are_refused(stack):
    args = supervise_args()
    args["args"]["shell"] = "rm -rf /"
    out = stack.call(stack.token, "supervise", args)
    assert out["error"] == "PF_ARGUMENT_NOT_ALLOWED" and out["arguments"] == ["shell"]
    assert stack.receiver.sends == []


def test_lost_ack_retry_and_restart_never_send_twice(stack):
    first = stack.call(stack.token, "supervise", supervise_args(key="pf:7:1:0"))  # reply "lost"
    assert len(stack.receiver.sends) == 1
    again = stack.call(stack.token, "supervise", supervise_args(key="pf:7:1:0"))
    assert again.get("deduplicated") is True, again
    stack.stop()
    stack.start()  # restart: same credential store, task store and receiver
    after = stack.call(stack.token, "supervise", supervise_args(key="pf:7:1:0"))
    assert after.get("deduplicated") is True, after
    assert len(stack.receiver.sends) == 1, "one send across retry and restart"
    assert first.get("task_id") or first.get("task")


def test_takeover_then_the_deposed_holder_is_stale(stack):
    assert stack.call(stack.token, "supervise", supervise_args(key="pf:1:1:0", generation=2,
                                                                holder="pf-a:1"))["fence"]["accepted"] == 2
    assert stack.call(stack.token, "supervise",
                      supervise_args(key="pf:2:1:0", generation=3, holder="pf-b:1",
                                     target="session:n1/agent-b"))["fence"]["accepted"] == 3
    sends = len(stack.receiver.sends)
    stale = stack.call(stack.token, "supervise", supervise_args(key="pf:3:1:0", generation=2,
                                                                 holder="pf-a:1", target="session:n1/agent-c"))
    assert stale["error"] == "FENCE_STALE"
    assert len(stack.receiver.sends) == sends, "the deposed holder sends nothing"
    assert not any(t == "session:n1/agent-c" for t, _, _ in stack.receiver.sends)


def test_source_outside_the_allowlist_is_refused(store):
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["client"])

    guard = surface.SourceAllowlistMiddleware(app, allowed_cidrs=surface.LOOPBACK_CIDRS)
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    run(guard({"type": "http", "client": ("100.81.85.120", 5000)}, receive, send))
    assert sent[0]["status"] == 403 and seen == []
    run(guard({"type": "http", "client": ("127.0.0.1", 5000)}, receive, send))
    assert seen == [("127.0.0.1", 5000)]


def test_server_http_starts_nothing_when_off(monkeypatch):
    from terminal_mcp import server_http
    monkeypatch.delenv(surface.ENV_ENABLED, raising=False)
    assert server_http._pf_surface(SimpleNamespace(compact_tools=object())) is None
    monkeypatch.setenv(surface.ENV_ENABLED, "1")
    monkeypatch.setenv(surface.ENV_ALLOWED_CIDRS, "0.0.0.0/0")
    assert server_http._pf_surface(SimpleNamespace(compact_tools=object())) is None, "bad config: surface off"


# -- Codex review of #174 at 551f077 --------------------------------------------------------

def test_p1_failed_secret_write_keeps_the_current_credential(store, tmp_path, monkeypatch):
    verifier = surface.PfServiceTokenVerifier(store, {PRINCIPAL: frozenset({"pf.status"})})
    current = mint(store, PRINCIPAL, tmp_path)

    def refuse(path, token):
        raise OSError("disk full")

    monkeypatch.setattr(pf_service_token, "_write_secret", refuse)
    for grace in ("0", "60"):
        assert pf_service_token.main(["rotate", PRINCIPAL, "--out", str(tmp_path / f"x{grace}"),
                                      "--grace-seconds", grace, "--db", str(store.path)]) == 1
    assert [c.status for c in store.list_for(PRINCIPAL)] == ["ACTIVE"]
    assert run(verifier.verify_token(current)) is not None, "no lock-out"
    monkeypatch.undo()
    assert mint(store, PRINCIPAL, tmp_path) and len(store.list_for(PRINCIPAL)) == 2  # rotate still works


def test_p1_pf_listener_failure_never_stops_mcp(monkeypatch):
    from terminal_mcp import network_bind, server_http
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]
    try:
        with pytest.raises(OSError):
            network_bind.build_listen_sockets(port, ())
        source = __import__("inspect").getsource(server_http._serve)
        assert "except OSError" in source and "_isolated_serve" in source

        class Boom:
            async def serve(self, sockets=None):
                raise RuntimeError("pf crashed")

        run(server_http._isolated_serve(Boom(), []))  # swallowed and logged, never raised
    finally:
        taken.close()


# -- Codex review of #174 at 7751026 --------------------------------------------------------

def test_p1_unwritable_credential_store_disables_only_the_pf_surface(tmp_path, monkeypatch):
    from terminal_mcp import server_http
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv(surface.ENV_ENABLED, "1")
    monkeypatch.setenv(surface.ENV_CREDENTIALS_DB, str(blocker / "svc.db"))
    assert server_http._pf_surface(SimpleNamespace(compact_tools=object())) is None


def test_p2_partial_secret_write_leaves_no_file(store, tmp_path, monkeypatch):
    out = tmp_path / "partial.secret"
    real_fdopen = os.fdopen

    class Full:
        def __init__(self, fd):
            self.inner = real_fdopen(fd, "w")

        def __enter__(self):
            return self

        def write(self, data):
            self.inner.write(data[:5])
            raise OSError("No space left on device")

        def __exit__(self, *exc):
            self.inner.close()
            return False

    monkeypatch.setattr(pf_service_token.os, "fdopen", lambda fd, mode: Full(fd))
    assert pf_service_token.main(["mint", PRINCIPAL, "--out", str(out), "--db", str(store.path)]) == 1
    assert not out.exists() and store.list_for(PRINCIPAL) == []
    monkeypatch.undo()
    assert pf_service_token.main(["mint", PRINCIPAL, "--out", str(out), "--db", str(store.path)]) == 0


def test_p2_an_existing_file_is_never_removed(store, tmp_path):
    out = tmp_path / "keep.secret"
    out.write_text("someone else's")
    with pytest.raises(SystemExit):
        pf_service_token.main(["mint", PRINCIPAL, "--out", str(out), "--db", str(store.path)])
    assert out.read_text() == "someone else's"


# -- Codex review of #174 at bb3d053 --------------------------------------------------------

@pytest.mark.parametrize("drop", ["fence", "empty_fence", "key"])
def test_p1_every_supervise_needs_a_fence_and_a_key(stack, drop):
    body = supervise_args(key=f"pf:9:{drop}:0")
    if drop == "fence":
        body["args"].pop("fence")
    elif drop == "empty_fence":
        body["args"]["fence"] = {}
    else:
        body.pop("idempotency_key")
    out = stack.call(stack.token, "supervise", body)
    assert out["error"] in ("PF_FENCE_REQUIRED", "PF_IDEMPOTENCY_KEY_REQUIRED"), out
    assert stack.rows() == [] and stack.receiver.sends == []


# -- Codex review of #174 at 69f2f35 --------------------------------------------------------

def test_p1_status_only_reads_never_advance_a_task(stack):
    """A two-step task whose next step is due: a pf.status read (by id or key)
    must not send it -- only the supervisor's own loop/tick may."""
    status_token = mint(stack.store, STATUS_ONLY, stack.tmp)
    body = {"target": "session:n1/agent-a", "idempotency_key": "pf:31:1:0",
            "args": {"mode": "shell", "steps": ["step one", "step two"], "fence": fence(2, "pf-host-a:1")}}
    started = stack.call(stack.token, "supervise", body)
    task_id = started["task"]["task_id"]
    assert [s[1] for s in stack.receiver.sends] == ["step one"]
    for _ in range(4):  # what advances it in test_control_same_generation_continuation_proceeds
        stack.clock.now += 60
        assert stack.call(status_token, "supervise_status", {"task_id": task_id})["status"] == "OK"
        assert stack.call(status_token, "supervise_status", {"idempotency_key": "pf:31:1:0"})["status"] == "OK"
    assert [s[1] for s in stack.receiver.sends] == ["step one"], "a status read sent a continuation"
    for _ in range(4):  # the supervisor itself still advances it
        stack.clock.now += 60
        stack.tools.direct_tasks.tick()
    assert [s[1] for s in stack.receiver.sends] == ["step one", "step two"]


# -- Codex review of #174 at 0e60ec4 --------------------------------------------------------

def test_p2_status_still_records_a_late_completion_without_any_send(stack):
    status_token = mint(stack.store, STATUS_ONLY, stack.tmp)
    started = stack.call(stack.token, "supervise", {"target": "session:n1/agent-a", "text": "work",
                                                    "idempotency_key": "pf:32:1:0",
                                                    "args": {"mode": "shell", "fence": fence(2, "pf-host-a:1")}})
    task_id = started["task"]["task_id"]
    with sqlite3.connect(stack.tmp / "direct.db") as conn:  # failed by a limit/outage
        conn.execute("UPDATE direct_tasks SET state = 'FAILED', accepted_at = ?, completed_at = ? "
                     "WHERE task_id = ?", (stack.clock.now, stack.clock.now, task_id))
    sends = len(stack.receiver.sends)
    stack.receiver.sends.append(("session:n1/agent-a", f"TMCP-DONE:{task_id}", "pane-output"))
    for args in ({"task_id": task_id}, {"idempotency_key": "pf:32:1:0"}):
        out = stack.call(status_token, "supervise_status", args)
        assert out["task"]["state"] == "DONE", out
    assert len(stack.receiver.sends) == sends + 1, "a status read wrote to the pane"
