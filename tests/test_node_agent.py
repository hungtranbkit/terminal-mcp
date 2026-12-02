"""node_agent.py: the terminal-node-agent HTTP surface (build_node_agent)
and its background heartbeat loop's failure resilience.

Uses Starlette's TestClient (in-process ASGI, no real socket/subprocess
needed) against a REAL TerminalService + real tmux sessions -- this
exercises the exact route handlers/auth/JSON marshalling a real remote
node would run, without the flakiness of picking a free port. A separate,
narrower live-subprocess smoke test was already run manually against a
real second process on a real port during development (see
docs/multi-node.md) -- this suite is the permanent, deterministic
regression coverage for the same surface.
"""
from __future__ import annotations

import subprocess

import anyio
import pytest
from starlette.testclient import TestClient

from terminal_mcp.config import (
    AppConfig,
    InputPolicyConfig,
    PermissionsConfig,
    SessionKnowledgeConfig,
    SessionLifecycleConfig,
)
from terminal_mcp.core import TerminalService
from terminal_mcp.node_agent import (
    AGENT_GENERATION,
    _heartbeat_loop,
    build_node_agent,
    watch_for_shutdown,
)
from tests.conftest import tmux_cmd

TOKEN = "test-node-token-abc123"


def _config(tmp_path) -> AppConfig:
    return AppConfig(
        permissions=PermissionsConfig(True, True),
        allowed_session_patterns=("agent-*",),
        max_capture_lines=200,
        default_tail_lines=50,
        input_policy=InputPolicyConfig(allowed_session_patterns=("agent-*",)),
        session_lifecycle=SessionLifecycleConfig(
            enabled=True, allowed_cwd_roots=(str(tmp_path),), protected_sessions=(),
            launch_commands=(("claude", "true"),),
        ),
        # Explicit opt-in, safe here because allowed_cwd_roots above is
        # already narrowly scoped to this test's own tmp_path (see
        # config.py's SessionKnowledgeConfig docstring for why this flag
        # exists at all -- a real incident during this feature's own
        # development, not hypothetical).
        session_knowledge=SessionKnowledgeConfig(enabled=True),
    )


@pytest.fixture
def agent_client(tmp_path):
    # grants (and audit/bindings/leases/killed_sessions) default to this
    # host's REAL ~/.local/state/terminal-mcp/*.db when not given
    # explicitly -- isolated here so test_grant_read_and_grant_input_
    # round_trip (and any future grant-mutating test in this file) can
    # never leak a test session name ("agent-grant") into real
    # production state (found live -- since cleaned up).
    from terminal_mcp.grants import SessionGrantStore
    terminal = TerminalService(_config(tmp_path), grants=SessionGrantStore(tmp_path / "grants.db"))
    app = build_node_agent(node_id="test-node", terminal=terminal, token=TOKEN, workspace_root=str(tmp_path))
    created: list[str] = []
    client = TestClient(app)
    client.terminal = terminal
    client.created = created
    yield client
    for name in created:
        subprocess.run([*tmux_cmd(), "kill-session", "-t", name], check=False, capture_output=True)


def _auth(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- auth ------------------------------------------------------------------

def test_health_needs_no_auth(agent_client):
    response = agent_client.get("/v1/health")
    assert response.status_code == 200
    assert response.json()["node_id"] == "test-node"


def test_guarded_send_route_forces_idle_check_and_forwards_receipt(agent_client, monkeypatch):
    calls = []
    monkeypatch.setattr(agent_client.terminal, "terminal_send_text",
                        lambda *a, **kw: calls.append((a, kw)) or {"sent": True})
    response = agent_client.post("/v1/sessions/agent-guarded/send-guarded", headers=_auth(), json={
        "text": "inert", "press_enter": True, "idempotency_key": "once", "require_idle": False,
    })
    assert response.status_code == 200
    assert response.json() == {"sent": True}
    assert calls[0][1]["require_idle"] is True
    assert calls[0][1]["idempotency_key"] == "once"


def test_remote_lifecycle_cleanup_requires_explicit_confirmation(agent_client):
    missing_confirmation = agent_client.post("/v1/session-lifecycle/reconcile", headers=_auth(), json={
        "dry_run": False, "confirm": False, "active_refs": {},
    })
    assert missing_confirmation.status_code == 400
    assert missing_confirmation.json()["error"] == "CONFIRMATION_REQUIRED"
    confirmed = agent_client.post("/v1/session-lifecycle/reconcile", headers=_auth(), json={
        "dry_run": False, "confirm": True, "active_refs": {},
    })
    assert confirmed.status_code == 200


def test_node_agent_runs_submission_sweeper_for_its_lifetime(tmp_path, monkeypatch):
    """The remote execution surface must recover durable Codex submissions
    just like the full local HTTP service does."""
    from terminal_mcp.grants import SessionGrantStore

    terminal = TerminalService(_config(tmp_path), grants=SessionGrantStore(tmp_path / "sweeper-grants.db"))
    calls: list[str] = []
    monkeypatch.setattr(terminal, "start_submission_sweeper", lambda: calls.append("start"))
    monkeypatch.setattr(terminal, "stop_submission_sweeper", lambda: calls.append("stop"))
    app = build_node_agent(node_id="test-node", terminal=terminal, token=TOKEN,
                           workspace_root=str(tmp_path))

    with TestClient(app):
        assert calls == ["start"]

    assert calls == ["start", "stop"]


def test_health_reports_this_process_own_generation_id(agent_client):
    # Phase 0 node-agent restart-safety audit (2026-09-06): a fresh id
    # per process, so a caller (deploy tooling, dashboard) can tell "this
    # is a new process instance" apart from the one running a moment
    # ago, even under the same node_id/host/port.
    body = agent_client.get("/v1/health").json()
    assert body["agent_generation"] == AGENT_GENERATION
    assert len(body["agent_generation"]) == 16  # secrets.token_hex(8)


# -- graceful self-shutdown (Phase 0 node-agent restart-safety audit) ------

def test_internal_shutdown_requires_auth(agent_client):
    response = agent_client.post("/v1/internal/shutdown")
    assert response.status_code == 401
    assert agent_client.app.state.shutdown_event.is_set() is False


def test_internal_shutdown_sets_the_shutdown_event(agent_client):
    assert agent_client.app.state.shutdown_event.is_set() is False
    response = agent_client.post("/v1/internal/shutdown", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["shutdown_requested"] is True
    assert body["agent_generation"] == AGENT_GENERATION
    assert agent_client.app.state.shutdown_event.is_set() is True


@pytest.mark.anyio
async def test_watch_for_shutdown_flips_server_should_exit_once_event_is_set(agent_client):
    class _FakeServer:
        should_exit = False

    server = _FakeServer()

    async def _watch() -> None:
        await watch_for_shutdown(agent_client.app, server, poll_interval_seconds=0.02)

    with anyio.move_on_after(2.0) as scope:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_watch)
            await anyio.sleep(0.05)
            assert server.should_exit is False  # not set yet -- watcher is genuinely polling, not a no-op
            agent_client.app.state.shutdown_event.set()
    assert not scope.cancelled_caught
    assert server.should_exit is True


def test_every_other_route_rejects_missing_token(agent_client):
    response = agent_client.get("/v1/sessions")
    assert response.status_code == 401
    assert response.json()["error"] == "UNAUTHORIZED"


def test_every_other_route_rejects_wrong_token(agent_client):
    response = agent_client.get("/v1/sessions", headers=_auth("wrong-token"))
    assert response.status_code == 401


def test_correct_token_is_accepted(agent_client):
    response = agent_client.get("/v1/sessions", headers=_auth())
    assert response.status_code == 200
    assert "sessions" in response.json()


def test_execution_health_requires_auth_and_exercises_backend(agent_client):
    assert agent_client.get("/v1/execution-health").status_code == 401
    response = agent_client.get("/v1/execution-health", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["execution_ok"] is True
    assert body["agent_process_alive"] is True
    assert body["agent_generation"] == AGENT_GENERATION
    assert isinstance(body["session_count"], int)


def test_metrics_route_returns_real_host_metrics(agent_client):
    response = agent_client.get("/v1/metrics", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert "cpu_percent" in body
    assert "ram_percent" in body


# -- full session CRUD round trip through real tmux -------------------------

def test_full_session_lifecycle_round_trip(agent_client):
    create = agent_client.post("/v1/sessions", headers=_auth(),
                               json={"name": "agent-rt", "agent_type": "shell", "cwd": None})
    assert create.status_code == 200
    assert "error" not in create.json()
    agent_client.created.append("agent-rt")

    status = agent_client.get("/v1/sessions/agent-rt/status", headers=_auth())
    assert status.status_code == 200
    assert status.json().get("error") is None

    send = agent_client.post("/v1/sessions/agent-rt/send", headers=_auth(),
                             json={"text": "echo node-agent-test", "press_enter": True})
    assert send.status_code == 200
    assert send.json().get("error") is None

    tail = agent_client.get("/v1/sessions/agent-rt/tail", headers=_auth(), params={"lines": 10})
    assert tail.status_code == 200

    listing = agent_client.get("/v1/sessions", headers=_auth())
    assert any(row["name"] == "agent-rt" for row in listing.json()["sessions"])

    kill = agent_client.post("/v1/sessions/agent-rt/kill", headers=_auth(),
                             json={"confirm_name": "agent-rt"})
    assert kill.status_code == 200
    assert kill.json().get("error") is None

    reopen = agent_client.post("/v1/sessions/agent-rt/reopen", headers=_auth(), json={})
    assert reopen.status_code == 200
    assert reopen.json().get("error") is None

    killed_list = agent_client.get("/v1/killed-sessions", headers=_auth())
    assert killed_list.status_code == 200


def test_registry_reopen_round_trip_after_an_unexpected_drop(agent_client):
    # Phase 0 node-agent restart-safety audit (2026-09-06): the honest,
    # MISSING-aware recovery path a node-agent restart actually needs --
    # distinct from /reopen above (killed_sessions-based, needs an
    # explicit prior Kill, which an unexpected drop never gets).
    create = agent_client.post("/v1/sessions", headers=_auth(),
                               json={"name": "agent-reg", "agent_type": "shell", "cwd": None})
    assert create.status_code == 200
    agent_client.created.append("agent-reg")
    # Reconcile pass: registers this session into session_registry as ACTIVE.
    listing = agent_client.get("/v1/sessions", headers=_auth())
    assert any(row["name"] == "agent-reg" for row in listing.json()["sessions"])

    # Simulate an UNEXPECTED drop (a node-agent restart, never an
    # explicit Kill) -- kill the real tmux session directly, bypassing
    # terminal_kill_session, so killed_sessions.py never learns about it.
    subprocess.run([*tmux_cmd(), "kill-session", "-t", "agent-reg"], check=False, capture_output=True)

    # Another reconcile pass: notices it vanished, marks MISSING.
    listing2 = agent_client.get("/v1/sessions", headers=_auth())
    assert not any(row["name"] == "agent-reg" for row in listing2.json()["sessions"])

    # The OLDER, killed_sessions-based reopen has nothing to work with --
    # this session was never explicitly Killed.
    old_reopen = agent_client.post("/v1/sessions/agent-reg/reopen", headers=_auth(), json={})
    assert "error" in old_reopen.json()

    # The registry-based reopen DOES have what it needs -- a real, honest
    # recreate (recreated_from_registry=True, never a claim the old
    # process/RAM survived).
    reg_reopen = agent_client.post("/v1/sessions/agent-reg/registry-reopen", headers=_auth(), json={})
    assert reg_reopen.status_code == 200
    body = reg_reopen.json()
    assert body.get("error") is None, body
    assert body["recreated_from_registry"] is True


def test_registry_reopen_requires_auth(agent_client):
    response = agent_client.post("/v1/sessions/agent-reg-noauth/registry-reopen", json={})
    assert response.status_code == 401


def test_grant_read_and_grant_input_round_trip(agent_client):
    # The node-agent-side half of the multi-node grant routing fix: the
    # controller's RemoteNodeClient calls THESE routes for a session that
    # lives on this node -- must apply to this node's own TerminalService.
    create = agent_client.post("/v1/sessions", headers=_auth(),
                               json={"name": "agent-grant", "agent_type": "shell", "cwd": None})
    assert create.status_code == 200
    agent_client.created.append("agent-grant")

    grant_read = agent_client.post("/v1/sessions/agent-grant/grant-read", headers=_auth(),
                                   json={"enabled": True, "granted_by": "op@example.com"})
    assert grant_read.status_code == 200
    body = grant_read.json()
    assert body.get("error") is None
    assert body["read_enabled"] is True
    assert agent_client.terminal.grants.get("agent-grant").read_enabled is True

    grant_input = agent_client.post("/v1/sessions/agent-grant/grant-input", headers=_auth(),
                                    json={"enabled": True})
    assert grant_input.status_code == 200
    assert grant_input.json()["input_enabled"] is True

    revoke = agent_client.post("/v1/sessions/agent-grant/grant-read", headers=_auth(),
                               json={"enabled": False})
    assert revoke.status_code == 200
    assert revoke.json()["read_enabled"] is False
    assert revoke.json()["input_enabled"] is False  # revoking read cascades, same as calling TerminalService directly


def test_grant_routes_require_auth(agent_client):
    response = agent_client.post("/v1/sessions/agent-grant/grant-read", json={"enabled": True})
    assert response.status_code == 401
    response2 = agent_client.post("/v1/sessions/agent-grant/grant-input", json={"enabled": True})
    assert response2.status_code == 401


def test_permissions_routes_are_registered_and_round_trip(agent_client):
    create = agent_client.post("/v1/sessions", headers=_auth(),
                               json={"name": "agent-perms", "agent_type": "shell", "cwd": None})
    assert create.status_code == 200
    agent_client.created.append("agent-perms")

    initial = agent_client.get("/v1/sessions/agent-perms/permissions", headers=_auth())
    assert initial.status_code == 200
    assert initial.json()["session"] == "agent-perms"

    changed = agent_client.post(
        "/v1/sessions/agent-perms/permissions", headers=_auth(),
        json={"read": True, "input": True, "actor": "route-test"},
    )
    assert changed.status_code == 200
    assert changed.json()["requested"] == {"read": True, "input": True}
    assert changed.json()["stale_identity_pin"] is False


def test_permissions_routes_require_auth(agent_client):
    assert agent_client.get("/v1/sessions/agent-perms/permissions").status_code == 401
    assert agent_client.post("/v1/sessions/agent-perms/permissions", json={"read": True}).status_code == 401


# -- Session Knowledge Store routes (session_knowledge.py) -------------------

def test_knowledge_routes_require_auth(agent_client):
    assert agent_client.get("/v1/knowledge/search", params={"query": "x"}).status_code == 401
    assert agent_client.get("/v1/knowledge/timeline/agent-know").status_code == 401
    assert agent_client.get("/v1/knowledge/recover/agent-know").status_code == 401
    assert agent_client.post("/v1/knowledge/checkpoint/agent-know", json={"summary": "x"}).status_code == 401


def test_knowledge_search_timeline_recover_round_trip(agent_client):
    create = agent_client.post("/v1/sessions", headers=_auth(),
                               json={"name": "agent-know", "agent_type": "shell", "cwd": None})
    assert create.status_code == 200
    agent_client.created.append("agent-know")

    send = agent_client.post("/v1/sessions/agent-know/send", headers=_auth(),
                             json={"text": "echo node-agent-knowledge-marker", "press_enter": True})
    assert send.status_code == 200

    def _captured() -> bool:
        agent_client.get("/v1/sessions", headers=_auth())  # triggers the reconcile/capture pass
        timeline = agent_client.get("/v1/knowledge/timeline/agent-know", headers=_auth())
        return "node-agent-knowledge-marker" in "\n".join(c["text"] for c in timeline.json().get("chunks", []))

    import time
    deadline = time.monotonic() + 5.0
    found = False
    while time.monotonic() < deadline:
        if _captured():
            found = True
            break
        time.sleep(0.2)
    assert found

    search = agent_client.get("/v1/knowledge/search", headers=_auth(), params={"query": "node-agent-knowledge-marker"})
    assert search.status_code == 200
    assert any("node-agent-knowledge-marker" in r["text"] for r in search.json()["results"])

    checkpoint = agent_client.post("/v1/knowledge/checkpoint/agent-know", headers=_auth(),
                                   json={"summary": "manual checkpoint via node-agent route"})
    assert checkpoint.status_code == 200
    assert "error" not in checkpoint.json()

    recover = agent_client.get("/v1/knowledge/recover/agent-know", headers=_auth())
    assert recover.status_code == 200
    body = recover.json()
    assert body["recovered_process"] is False
    assert body["checkpoint"]["summary"] == "manual checkpoint via node-agent route"


def test_status_of_unknown_session_is_a_normal_200_not_a_transport_error(agent_client):
    # node_agent.py never uses a non-200 status for application-level
    # results (see node_client.py's own RemoteNodeClient docstring for why
    # this distinction matters) -- a nonexistent session comes back as a
    # normal 200 with exists:false, exactly like calling TerminalService
    # directly would, never an HTTP-level error.
    response = agent_client.get("/v1/sessions/agent-does-not-exist/status", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["exists"] is False
    assert "error" not in body


def test_delete_route_uses_http_delete_method(agent_client):
    agent_client.post("/v1/sessions", headers=_auth(), json={"name": "agent-del", "agent_type": "shell"})
    agent_client.created.append("agent-del")
    response = agent_client.request("DELETE", "/v1/sessions/agent-del", headers=_auth(),
                                    json={"confirm": True, "requested_by": "test"})
    assert response.status_code == 200


# -- heartbeat loop resilience -----------------------------------------------

@pytest.mark.anyio
async def test_heartbeat_loop_survives_unreachable_controller():
    # Points at a port nothing is listening on -- the loop must catch the
    # connection failure and simply return after one iteration instead of
    # raising, so a real controller outage can never crash the agent
    # process or the tmux sessions it's serving underneath it.
    terminal = TerminalService(_config_for_loop_test())
    with anyio.move_on_after(2.0) as scope:
        await _heartbeat_loop(
            node_id="test-node", terminal=terminal, controller_url="http://127.0.0.1:1",
            token=TOKEN, workspace_root="/", interval_seconds=100.0,  # long sleep -- we only need ONE failed attempt
        )
    # move_on_after cancels _heartbeat_loop's internal `await anyio.sleep`
    # after the first failed push -- reaching here at all (no exception
    # propagated out of the `with` block) IS the assertion.
    assert scope.cancelled_caught


@pytest.mark.anyio
async def test_heartbeat_post_uses_explicit_controller_user_agent(monkeypatch, caplog):
    import urllib.error

    import terminal_mcp.node_agent as node_agent

    requests = []

    def fail_after_capture(request, timeout):
        requests.append(request)
        raise urllib.error.URLError("fixture network failure")

    monkeypatch.setattr(node_agent.urllib.request, "urlopen", fail_after_capture)
    token = "heartbeat-secret-token"
    with anyio.move_on_after(0.1):
        await node_agent._heartbeat_loop(
            node_id="test-node", terminal=TerminalService(_config_for_loop_test()),
            controller_url="http://controller.invalid", token=token,
            workspace_root="/", interval_seconds=100.0,
        )

    assert len(requests) == 1
    assert requests[0].get_header("User-agent") == "TerminalMCP-node-agent/0.14"
    assert token not in caplog.text


def _config_for_loop_test() -> AppConfig:
    return AppConfig(
        permissions=PermissionsConfig(True, True), allowed_session_patterns=("agent-*",),
        max_capture_lines=200, default_tail_lines=50,
        input_policy=InputPolicyConfig(allowed_session_patterns=("agent-*",)),
        session_lifecycle=SessionLifecycleConfig(enabled=True, allowed_cwd_roots=("/tmp",), protected_sessions=()),
    )


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_repo_evidence_endpoint_answers_for_a_real_repo_on_this_node(agent_client, tmp_path):
    """Regression, found 2026-09-14.

    This endpoint called `resolve_cwd(cwd, config)`, but `config` is not
    defined anywhere in `build_node_agent`'s scope -- the module imports
    `load_config` (the function), and the only `config` binding is a local
    inside `main()`. So EVERY request to /v1/repo-evidence raised NameError
    and answered 500, from the commit that added it.

    It failed closed (the Coordinator's collector reports any non-200 as
    RepoEvidenceUnavailable -- "we could not look"), so no dispatch decision
    was ever made on bad evidence; the capability was simply never working,
    and silently. Nothing exercised the ROUTE end-to-end -- the collector
    and client protocol are well covered, but with a stub client -- which is
    why a NameError survived with a green suite. This test is that exercise.
    """
    repo = tmp_path / "evidence-repo"
    repo.mkdir()
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
           "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@x",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@x"}
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, env=env)
    (repo / "tracked.txt").write_text("committed\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "c"], cwd=repo, check=True, env=env)

    response = agent_client.get("/v1/repo-evidence", params={"cwd": str(repo)}, headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["branch"] == "main"
    assert len(body["head"]) == 40
    assert body["clean"] is True
    # No upstream configured is NOT a failure -- it must be reported, not guessed.
    assert body["has_upstream"] is False
    assert (body["ahead"], body["behind"]) == (0, 0)

    (repo / "dirty.txt").write_text("uncommitted\n")
    dirty = agent_client.get("/v1/repo-evidence", params={"cwd": str(repo)}, headers=_auth()).json()
    assert dirty["clean"] is False
    assert any("dirty.txt" in line for line in dirty["status_lines"])


def test_repo_evidence_endpoint_enforces_the_cwd_allowlist(agent_client):
    response = agent_client.get("/v1/repo-evidence", params={"cwd": "/etc"}, headers=_auth())
    assert response.status_code == 403
    assert response.json()["error"] == "PATH_NOT_ALLOWED"


def test_repo_evidence_endpoint_requires_a_cwd(agent_client):
    response = agent_client.get("/v1/repo-evidence", headers=_auth())
    assert response.status_code == 400
    assert response.json()["error"] == "CWD_REQUIRED"


def test_the_agent_cli_hands_its_own_node_id_to_the_session_registry(tmp_path, monkeypatch):
    """The wiring that closes the legacy-ownership loop.

    `--node-id` is the ONLY place an agent learns what it is called; the
    class-level fallback reads TERMINAL_MCP_LOCAL_NODE_ID, a controller
    convention an agent process usually never sees. Constructing
    TerminalService without passing the id through is what filed every session
    under the `local` placeholder and re-seeded the rows the controller's
    migration had just retired.
    """
    from terminal_mcp import node_agent

    seen: dict[str, object] = {}

    class _Stop(RuntimeError):
        pass

    def _recorder(config, **kwargs):
        seen.update(kwargs)
        raise _Stop  # main() has nothing left to prove; do not start a server

    monkeypatch.setattr(node_agent, "TerminalService", _recorder)
    token_file = tmp_path / "token"
    token_file.write_text("t" * 40)

    with pytest.raises(_Stop):
        node_agent.main(["--node-id", "hp-linux", "--controller-url", "http://c:8766",
                         "--token-file", str(token_file)])

    assert seen.get("registry_node_id") == "hp-linux", \
        "the agent must record sessions under the id it registers and heartbeats as"


def test_ssh_management_route_requires_bearer_auth_and_uses_fixed_action(monkeypatch, agent_client):
    from terminal_mcp import node_ssh_agent

    calls = []
    monkeypatch.setattr(node_ssh_agent, "manage_ssh", lambda action, public_key=None: calls.append((action, public_key)) or {"status": "ready"})

    denied = agent_client.post("/v1/ssh/manage", json={"action": "status"})
    assert denied.status_code == 401
    assert calls == []

    response = agent_client.post("/v1/ssh/manage", headers=_auth(), json={"action": "status"})
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "node_id": "test-node"}
    assert calls == [("status", None)]


def test_ssh_management_route_rejects_arbitrary_target_fields(agent_client):
    response = agent_client.post("/v1/ssh/manage", headers=_auth(),
                                 json={"action": "setup", "public_key": "key", "username": "root",
                                       "host": "169.254.169.254", "command": "id"})
    assert response.status_code == 200
    assert response.json()["error"] == "invalid_request"


def test_pinned_send_requires_auth_and_rejects_wrong_instance(agent_client):
    path = "/v1/sessions/agent-pinned/send-pinned"
    response = agent_client.post(path, json={"expected_instance": "a" * 64})
    assert response.status_code == 401
    assert agent_client.post(path, headers=_auth(), json={}).status_code == 400
    response = agent_client.post("/v1/sessions", headers=_auth(),
                                 json={"name": "agent-pinned", "agent_type": "shell"})
    assert response.status_code == 200
    agent_client.created.append("agent-pinned")
    state = agent_client.get("/v1/sessions/agent-pinned/status", headers=_auth()).json()
    actual = state["session_instance"]
    assert len(actual) == 64
    reply = agent_client.post(path, headers=_auth(), json={
        "expected_instance": "a" * 64, "text": "printf P0_PIN_GUARD", "press_enter": True,
    }).json()
    assert reply["error"] == "SESSION_INSTANCE_CHANGED"
    assert reply["sent"] is False and reply["enter_sent"] is False
    captured = agent_client.get("/v1/sessions/agent-pinned/tail", headers=_auth()).json()
    assert "P0_PIN_GUARD" not in captured.get("output", "")
    reply = agent_client.post(path, headers=_auth(), json={
        "expected_instance": actual, "text": "printf P0_PIN_OK", "press_enter": True,
    }).json()
    assert reply["sent"] is True and reply["enter_sent"] is True
    captured = agent_client.get("/v1/sessions/agent-pinned/tail", headers=_auth()).json()
    assert "P0_PIN_OK" in captured.get("output", "")


def test_pinned_send_fences_respawn_after_python_preflight(agent_client, monkeypatch):
    client = agent_client
    name = "agent-respawn-fence"
    assert client.post("/v1/sessions", headers=_auth(),
                       json={"name": name, "agent_type": "shell"}).status_code == 200
    client.created.append(name)
    tmux = client.terminal.tmux
    before = tmux.get_session(name)
    status = client.get(f"/v1/sessions/{name}/status", headers=_auth()).json()
    capture = tmux.capture_lines
    replaced = False

    def respawn_after_capture(*args, **kwargs):
        nonlocal replaced
        lines = capture(*args, **kwargs)
        if not replaced:
            replaced = True
            tmux._run(["respawn-pane", "-k", "-t", before.pane_id])
            after = tmux.get_session(name)
            assert after.pane_id == before.pane_id and after.pane_pid != before.pane_pid
        return lines

    monkeypatch.setattr(tmux, "capture_lines", respawn_after_capture)
    reply = client.post(f"/v1/sessions/{name}/send-pinned", headers=_auth(), json={
        "expected_instance": status["session_instance"], "text": "printf RESPAWN_FENCE_VIOLATION",
        "press_enter": True,
    }).json()
    assert replaced
    assert reply["error"] == "SESSION_INSTANCE_CHANGED"
    assert reply["sent"] is False and reply["enter_sent"] is False
    assert "RESPAWN_FENCE_VIOLATION" not in "\n".join(capture(name, 20))


def test_missing_pinned_ack_is_durable_uncertain_and_not_replayed(agent_client, monkeypatch):
    client = agent_client
    name = "agent-pinned-unknown"
    assert client.post("/v1/sessions", headers=_auth(),
                       json={"name": name, "agent_type": "shell"}).status_code == 200
    client.created.append(name)
    path = f"/v1/sessions/{name}"
    status = client.get(path + "/status", headers=_auth()).json()
    tmux = client.terminal.tmux
    run = tmux._run
    fenced_calls = 0

    def drop_ack(args, **kwargs):
        nonlocal fenced_calls
        result = run(args, **kwargs)
        if args[0] == "if-shell":
            fenced_calls += 1
            assert result.stdout.strip() == "TMCP_INSTANCE_WRITE"
            result.stdout = ""
        return result

    monkeypatch.setattr(tmux, "_run", drop_ack)
    payload = {"expected_instance": status["session_instance"], "text": "printf ACK_UNKNOWN",
               "press_enter": True, "idempotency_key": "same-attempt"}
    first = client.post(path + "/send-pinned", headers=_auth(), json=payload).json()
    retry = client.post(path + "/send-pinned", headers=_auth(), json=payload).json()
    assert first == retry
    assert first["error"] == "PINNED_INPUT_OUTCOME_UNKNOWN"
    assert first.get("sent") is not False
    assert fenced_calls == 1


def test_pinned_enter_fences_respawn_after_text_injection(agent_client, monkeypatch):
    client = agent_client
    name = "agent-pinned-enter"
    assert client.post("/v1/sessions", headers=_auth(),
                       json={"name": name, "agent_type": "shell"}).status_code == 200
    client.created.append(name)
    path = f"/v1/sessions/{name}"
    tmux = client.terminal.tmux
    before = tmux.get_session(name)
    status = client.get(path + "/status", headers=_auth()).json()
    run = tmux._run
    replaced = False

    def replace_before_enter(args, **kwargs):
        nonlocal replaced
        if args[0] == "if-shell" and "send-keys" in args[-2]:
            run(["respawn-pane", "-k", "-t", before.pane_id])
            after = tmux.get_session(name)
            assert after.pane_id == before.pane_id and after.pane_pid != before.pane_pid
            replaced = True
        return run(args, **kwargs)

    monkeypatch.setattr(tmux, "_run", replace_before_enter)
    reply = client.post(path + "/send-pinned", headers=_auth(), json={
        "expected_instance": status["session_instance"], "text": "printf SHOULD_NOT_RUN",
        "press_enter": True, "idempotency_key": "pinned-activation",
    }).json()
    assert replaced
    assert reply["error"] == "SESSION_INSTANCE_CHANGED"
    assert reply["delivery_state"] == "DELIVERY_UNKNOWN"
    assert "SHOULD_NOT_RUN" not in "\n".join(tmux.capture_lines(name, 20))
