from __future__ import annotations

from types import SimpleNamespace
import os
from pathlib import Path
import pytest

from terminal_mcp.node_client import NodeClientError
from terminal_mcp.node_client import RemoteNodeClient
from terminal_mcp.node_ssh import NodeSSHService

_REAL_ROUTE_DIAGNOSTIC = NodeSSHService._registered_route_diagnostic


@pytest.fixture(autouse=True)
def _default_registered_route_is_reachable(monkeypatch):
    """Existing unit tests exercise SSH behavior, not the controller network."""
    monkeypatch.setattr(NodeSSHService, "_registered_route_diagnostic",
                        lambda self, host, port: None)


class Registry:
    def get(self, node_id):
        return SimpleNamespace(endpoint="http://10.1.2.3:8790")


class Controller:
    registry = Registry()
    def __init__(self, client): self.client = client
    def client_for(self, node_id): return self.client


class Client:
    def __init__(self, result): self.result = result
    def ssh_manage(self, action, public_key=None): return self.result


def test_old_agent_endpoint_is_reported_unsupported_not_success_or_offline(tmp_path):
    client = Client({})
    def unsupported(action, public_key=None):
        raise NodeClientError("POST /v1/ssh/manage -> HTTP 404", http_status=404)
    client.ssh_manage = unsupported
    service = NodeSSHService(Controller(client), tmp_path / "keys")
    result = service.status("hp-linux")
    assert result["status"] == "unsupported"
    assert result["error"] == "unsupported"


def test_online_heartbeat_without_node_client_is_not_authorization(tmp_path):
    service = NodeSSHService(Controller(None), tmp_path / "keys")
    result = service.status("hp-linux")
    assert result["status"] == "offline"
    assert result["configured"] is False


def test_status_surfaces_registered_route_collision(monkeypatch, tmp_path):
    client = Client({"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                     "username": "alice", "hostname": "node-a", "port": 22})
    service = NodeSSHService(Controller(client), tmp_path / "keys")
    monkeypatch.setattr(service, "_registered_route_diagnostic", lambda *_args: {
        "status": "route_collision", "error": "route_collision",
        "route_banner": "SSH-2.0-Tailscale",
        "detail": "registered SSH route terminates at Tailscale SSH, not the node OpenSSH server",
    })

    result = service.status("hp-linux")

    assert result["status"] == "route_collision"
    assert result["route_banner"] == "SSH-2.0-Tailscale"
    assert result["agent_preflight"] == "ready"


@pytest.mark.parametrize(("banner", "expected"), [
    (b"SSH-2.0-Tailscale\r\n", "route_collision"),
    (b"HTTP/1.1 200 OK\r\n", "route_banner_mismatch"),
    (b"", "route_unreachable"),
    (b"SSH-2.0-OpenSSH_9.6p1 Ubuntu\r\n", None),
])
def test_registered_route_banner_diagnostics(monkeypatch, tmp_path, banner, expected):
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def settimeout(self, _timeout): pass
        def recv(self, _size): return banner

    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    monkeypatch.setattr("socket.create_connection", lambda *_args, **_kwargs: Connection())

    result = _REAL_ROUTE_DIAGNOSTIC(service, "10.1.2.3", 22)

    assert (result or {}).get("status") == expected


def test_registered_route_connection_failure_is_bounded_and_actionable(monkeypatch, tmp_path):
    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    monkeypatch.setattr("socket.create_connection",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError()))

    result = _REAL_ROUTE_DIAGNOSTIC(service, "10.1.2.3", 22)

    assert result["status"] == "route_unreachable"
    assert "did not return an SSH banner" in result["detail"]


def test_profile_store_directory_is_private_and_never_contains_key_material(tmp_path):
    service = NodeSSHService(Controller(Client({"status": "needs_admin"})), tmp_path / "keys")
    result = service.setup("hp-linux")
    assert result["status"] == "needs_admin"
    assert not list((tmp_path / "keys").glob("**/id_ed25519"))


def test_verify_uses_isolated_strict_identity_and_checks_nonce_user_and_node(monkeypatch, tmp_path):
    import json
    import subprocess
    import re

    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    key, known_hosts, profile_path = service._paths("hp-linux")
    key.write_text("private")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 dGVzdA==\n")
    profile_path.write_text(json.dumps({"status": "verified", "verified": True, "address": "10.1.2.3",
                                        "username": "alice", "port": 22, "expected_hostname": "node-a"}))
    seen = {}
    def run(argv, **kwargs):
        seen["argv"] = argv
        remote = argv[-1]
        nonce = re.search(r"'([0-9a-f]{32})'", remote).group(1)
        return subprocess.CompletedProcess(argv, 0, stdout=f"{nonce}\nalice\nnode-a\n", stderr="")
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run", run)

    result = service.verify("hp-linux")

    assert result["status"] == "verified"
    argv = seen["argv"]
    assert "-F" in argv and os.devnull in argv
    assert "IdentityAgent=none" in argv and "IdentitiesOnly=yes" in argv
    assert "BatchMode=yes" in argv and "StrictHostKeyChecking=yes" in argv
    assert "GlobalKnownHostsFile=/dev/null" in argv


def test_verify_rejects_host_identity_that_does_not_match_authenticated_node(monkeypatch, tmp_path):
    import json
    import subprocess
    import re

    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    key, known_hosts, profile_path = service._paths("hp-linux")
    key.write_text("private")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 dGVzdA==\n")
    profile_path.write_text(json.dumps({"status": "verified", "verified": True, "address": "10.1.2.3",
                                        "username": "alice", "port": 22, "expected_hostname": "node-a"}))
    def run(argv, **kwargs):
        nonce = re.search(r"'([0-9a-f]{32})'", argv[-1]).group(1)
        return subprocess.CompletedProcess(argv, 0, stdout=f"{nonce}\nalice\nother-node\n", stderr="")
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run", run)
    assert service.verify("hp-linux")["status"] == "identity_mismatch"


def test_exec_uses_structured_argv_and_strict_pinned_options(monkeypatch, tmp_path):
    import json
    import subprocess

    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    key, known_hosts, profile_path = service._paths("hp-linux")
    key.write_text("private")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 dGVzdA==\n")
    profile_path.write_text(json.dumps({"status": "verified", "verified": True, "address": "10.1.2.3",
                                        "username": "alice", "port": 22}))
    captured = {}
    def run(argv, **kwargs):
        if argv[-1].startswith("printf"):
            import re
            nonce = re.search(r"'([0-9a-f]{32})'", argv[-1]).group(1)
            return subprocess.CompletedProcess(argv, 0, stdout=f"{nonce}\nalice\nnode-a\n", stderr="")
        captured.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run", run)

    result = service.exec("hp-linux", ["printf", "%s", "hello world"], timeout=999)

    assert result["status"] == "completed" and result["exit_code"] == 0
    assert captured["argv"][-1] == "exec printf %s 'hello world'"
    assert captured["kwargs"]["timeout"] == 30.0
    assert "IdentityAgent=none" in captured["argv"]
    assert "StrictHostKeyChecking=yes" in captured["argv"]
    assert f"UserKnownHostsFile={known_hosts}" in captured["argv"]


def test_exec_refuses_unverified_profile_and_invalid_command_arguments(tmp_path):
    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    _key, _known_hosts, profile_path = service._paths("hp-linux")
    profile_path.write_text('{"status":"configured","verified":false}')
    assert service.exec("hp-linux", ["id"])["error"] == "ssh_profile_not_verified"
    assert service.exec("hp-linux", ["id", "\narg"])["status"] == "not_configured"
    assert service.exec("hp-linux", ["id", chr(0)])["error"] == "invalid_argv"


def test_setup_never_mutates_node_when_authenticated_host_key_disagrees_with_pin(monkeypatch, tmp_path):
    from terminal_mcp.node_ssh import NodeSSHService

    class RecordingClient:
        def __init__(self): self.calls = []
        def ssh_manage(self, action, public_key=None):
            self.calls.append(action)
            return {"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host", "username": "alice",
                    "hostname": "node-a", "port": 22}

    client = RecordingClient()
    service = NodeSSHService(Controller(client), tmp_path / "keys")
    _key, known_hosts, _profile = service._paths("hp-linux")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 b3RoZXI= old-pin\n")
    monkeypatch.setattr(service, "_ensure_key", lambda _path: "ssh-ed25519 dGVzdA== terminal-mcp:hp-linux-dell-linux:20261109")

    result = service.setup("hp-linux")

    assert result["status"] == "host_key_mismatch"
    assert client.calls == ["status"]


def test_setup_fails_fast_when_registered_route_is_tailscale_ssh_proxy(monkeypatch, tmp_path):
    """A node's local OpenSSH key must not be paired with a proxy SSH route."""
    class RecordingClient:
        def __init__(self): self.calls = []
        def ssh_manage(self, action, public_key=None):
            self.calls.append(action)
            return {"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                    "username": "alice", "hostname": "node-a", "port": 22}

    client = RecordingClient()
    service = NodeSSHService(Controller(client), tmp_path / "keys")
    monkeypatch.setattr(service, "_registered_route_diagnostic", lambda *_args: {
        "status": "route_collision", "error": "route_collision",
        "route_banner": "SSH-2.0-Tailscale",
        "detail": "registered SSH route terminates at Tailscale SSH, not the node OpenSSH server",
    }, raising=False)

    result = service.setup("hp-linux")

    assert result == {
        "node_id": "hp-linux", "status": "route_collision", "error": "route_collision",
        "route_banner": "SSH-2.0-Tailscale",
        "detail": "registered SSH route terminates at Tailscale SSH, not the node OpenSSH server",
    }
    assert client.calls == ["status"]
    assert not list((tmp_path / "keys").glob("**/id_ed25519"))


def test_registered_openssh_banner_allows_setup_to_continue(monkeypatch, tmp_path):
    class SetupClient:
        def ssh_manage(self, action, public_key=None):
            if action == "status":
                return {"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                        "username": "alice", "hostname": "node-a", "port": 22}
            return {"status": "configured", "changed": True, "username": "alice",
                    "hostname": "node-a", "port": 22}

    service = NodeSSHService(Controller(SetupClient()), tmp_path / "keys")
    monkeypatch.setattr(service, "_registered_route_diagnostic", lambda *_args: None,
                        raising=False)
    monkeypatch.setattr(service, "_ensure_key", lambda _path:
                        "ssh-ed25519 AAAA terminal-mcp:hp-linux-hp-linux:20261125")

    result = service.setup("hp-linux")

    assert result["status"] == "configured"


def test_verify_reports_route_collision_before_starting_ssh(monkeypatch, tmp_path):
    import json

    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    key, known_hosts, profile = service._paths("hp-linux")
    key.write_text("private")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 dGVzdA==\n")
    profile.write_text(json.dumps({"status": "configured", "verified": False,
                                   "address": "10.1.2.3", "username": "alice", "port": 22}))
    monkeypatch.setattr(service, "_registered_route_diagnostic", lambda *_args: {
        "status": "route_collision", "error": "route_collision",
        "route_banner": "SSH-2.0-Tailscale",
        "detail": "registered SSH route terminates at Tailscale SSH, not the node OpenSSH server",
    }, raising=False)
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("SSH must not run")))

    result = service.verify("hp-linux")

    assert result["status"] == "route_collision"
    assert result["verified"] is False
    assert result["route_banner"] == "SSH-2.0-Tailscale"


def test_repeated_setup_preserves_verified_profile_when_identity_and_pin_are_unchanged(monkeypatch, tmp_path):
    import json

    host_key = "ssh-ed25519 dGVzdA== host"

    class SetupClient:
        username = "alice"

        def ssh_manage(self, action, public_key=None):
            if action == "status":
                return {"status": "ready", "host_public_key": host_key, "username": self.username,
                        "hostname": "node-a", "port": 22}
            if action == "setup":
                return {"status": "configured", "changed": False, "username": self.username,
                        "hostname": "node-a", "port": 22}
            raise AssertionError(action)

    client = SetupClient()
    controller = Controller(client)
    controller.local_node_id = "hp-linux"
    service = NodeSSHService(controller, tmp_path / "keys")
    _key, known_hosts, profile_path = service._paths("hp-linux")
    known_hosts.write_text(f"10.1.2.3 {host_key}\n")
    fingerprint = service._fingerprint(host_key)
    profile_path.write_text(json.dumps({
        "node_id": "hp-linux", "address": "10.1.2.3", "username": "alice", "port": 22,
        "expected_hostname": "node-a", "host_key_fingerprint": fingerprint,
        "status": "verified", "verified": True, "verified_at": "2026-11-09T12:00:00+00:00",
        "verified_hostname": "node-a",
    }))
    monkeypatch.setattr(service, "_ensure_key", lambda _path:
                        "ssh-ed25519 AAAA terminal-mcp:hp-linux-hp-linux:20261109")

    result = service.setup("hp-linux")
    saved = json.loads(profile_path.read_text())

    assert result["status"] == "verified"
    assert result["verified"] is True
    assert saved["status"] == "verified"
    assert saved["verified"] is True
    assert saved["verified_at"] == "2026-11-09T12:00:00+00:00"

    client.username = "another-user"
    changed = service.setup("hp-linux")
    changed_profile = json.loads(profile_path.read_text())
    assert changed["status"] == "configured"
    assert changed["verified"] is False
    assert changed_profile["username"] == "another-user"
    assert changed_profile["verified"] is False


def test_connect_argv_uses_fixed_persistent_tmux_and_strict_hostkey(tmp_path):
    import json

    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    key, known_hosts, profile = service._paths("hp-linux")
    key.write_text("private")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 dGVzdA==\n")
    profile.write_text(json.dumps({"status": "verified", "verified": True, "address": "10.1.2.3",
                                   "username": "alice", "port": 22}))
    argv = service.connect_argv("hp-linux")
    assert argv[-2:] == ["alice@10.1.2.3", "tmux new-session -A -s tmcp-managed-terminal"]
    assert "StrictHostKeyChecking=yes" in argv
    assert "IdentityAgent=none" in argv
    assert "GlobalKnownHostsFile=/dev/null" in argv


def test_controller_keypair_is_private_and_tagged_for_the_registered_target(tmp_path):
    import re

    controller = Controller(Client({"status": "ready"}))
    controller.local_node_id = "hp-linux"
    service = NodeSSHService(controller, tmp_path / "keys")
    key_path, _known_hosts, profile_path = service._paths("dell-linux")
    public = service._ensure_key(key_path)
    assert key_path.stat().st_mode & 0o777 == 0o600
    assert Path(str(key_path) + ".pub").stat().st_mode & 0o777 == 0o600
    assert re.fullmatch(r"terminal-mcp:hp-linux-dell-linux:\d{8}", public.split()[-1])
    assert not profile_path.exists()
    assert "PRIVATE KEY" in key_path.read_text()


def test_controller_managed_key_comment_is_stable_across_days(monkeypatch, tmp_path):
    from datetime import datetime as real_datetime

    controller = Controller(Client({"status": "ready"}))
    controller.local_node_id = "hp-linux"
    service = NodeSSHService(controller, tmp_path / "keys")
    key_path, _known_hosts, _profile_path = service._paths("dell-linux")
    first = service._ensure_key(key_path)

    class NextDay:
        @staticmethod
        def now(_tz):
            return real_datetime(2026, 11, 10, tzinfo=_tz)

    monkeypatch.setattr("terminal_mcp.node_ssh.datetime", NextDay)
    second = service._ensure_key(key_path)

    assert second == first
    assert Path(str(key_path) + ".pub").read_text().strip() == first


def test_controller_key_store_refuses_orphaned_public_key_instead_of_overwriting(tmp_path):
    service = NodeSSHService(Controller(Client({"status": "ready"})), tmp_path / "keys")
    key_path, _known_hosts, _profile = service._paths("dell-linux")
    Path(str(key_path) + ".pub").write_text("existing-public-key\n")
    try:
        service._ensure_key(key_path)
    except ValueError as exc:
        assert "refusing to replace" in str(exc)
    else:
        raise AssertionError("orphaned public key must be protected")
    assert Path(str(key_path) + ".pub").read_text() == "existing-public-key\n"
    assert not key_path.exists()


def test_remote_node_client_serializes_only_fixed_ssh_operation(monkeypatch):
    client = RemoteNodeClient("http://node.test:8790", "private-token")
    calls = []
    monkeypatch.setattr(client, "_request", lambda method, path, **kwargs: calls.append((method, path, kwargs)) or {"status": "ready"})
    assert client.ssh_manage("setup", "ssh-ed25519 AAAA terminal-mcp:hp-dell:20261109") == {"status": "ready"}
    assert calls == [("POST", "/v1/ssh/manage", {"body": {
        "action": "setup", "public_key": "ssh-ed25519 AAAA terminal-mcp:hp-dell:20261109"},
        "timeout_seconds": 5})]
    try:
        client.ssh_manage("exec", "id")
    except NodeClientError as exc:
        assert "unsupported SSH management action" in str(exc)
    else:
        raise AssertionError("node agent client must not expose an arbitrary shell operation")


# --- 2026-12-02 dell-linux P0: a route error recorded while Tailscale SSH owned :22 stayed
# sticky after the route returned to OpenSSH, so the Web Terminal kept refusing with
# "Đường kết nối đang trỏ tới dịch vụ SSH khác." until someone pressed "Kiểm tra" by hand.
def _stale_route_profile(service, node_id="hp-linux", stored="route_collision"):
    import json
    key, known_hosts, profile = service._paths(node_id)
    key.write_text("private")
    known_hosts.write_text("10.1.2.3 ssh-ed25519 dGVzdA==\n")
    profile.write_text(json.dumps({
        "status": stored, "error": stored, "verified": False, "address": "10.1.2.3",
        "username": "alice", "port": 22, "expected_hostname": "node-a",
        "host_key_fingerprint": NodeSSHService._fingerprint("ssh-ed25519 dGVzdA== x"),
        "verified_at": "2026-11-26T04:57:08+00:00"}))
    return profile


@pytest.mark.parametrize("stored", ["route_collision", "route_banner_mismatch", "route_unreachable"])
def test_status_reverifies_strictly_once_registered_route_is_clean_again(monkeypatch, tmp_path, stored):
    import json, re, subprocess
    service = NodeSSHService(Controller(Client({"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                                                "username": "alice", "port": 22})), tmp_path / "keys")
    profile_path = _stale_route_profile(service, stored=stored)
    seen = []
    def run(argv, **kwargs):
        seen.append(argv)
        nonce = re.search(r"'([0-9a-f]{32})'", argv[-1]).group(1)
        return subprocess.CompletedProcess(argv, 0, stdout=f"{nonce}\nalice\nnode-a\n", stderr="")
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run", run)

    result = service.status("hp-linux")

    assert len(seen) == 1, "exactly one strict re-verification"
    assert "StrictHostKeyChecking=yes" in seen[0] and "BatchMode=yes" in seen[0]
    assert result["status"] == "verified" and result["verified"] is True
    assert result["connect_available"] is True and result["error"] is None
    stored_profile = json.loads(profile_path.read_text())
    assert stored_profile["status"] == "verified" and stored_profile["verified_at"] != "2026-11-26T04:57:08+00:00"


def test_stale_route_status_does_not_reverify_when_agent_host_key_differs_from_pin(monkeypatch, tmp_path):
    service = NodeSSHService(Controller(Client({"status": "ready", "host_public_key": "ssh-ed25519 b3RoZXI= other",
                                                "username": "alice", "port": 22})), tmp_path / "keys")
    _stale_route_profile(service)
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("SSH must not run")))

    result = service.status("hp-linux")

    assert result["status"] == "host_key_mismatch"
    assert result["verified"] is False and result["connect_available"] is False


def test_stale_route_reverification_failure_stays_closed(monkeypatch, tmp_path):
    import subprocess
    service = NodeSSHService(Controller(Client({"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                                                "username": "alice", "port": 22})), tmp_path / "keys")
    _stale_route_profile(service)
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run", lambda argv, **_k: subprocess.CompletedProcess(
        argv, 255, stdout="", stderr="Host key verification failed.\n"))

    result = service.status("hp-linux")

    assert result["status"] == "host_key_mismatch"
    assert result["verified"] is False and result["connect_available"] is False


def test_status_still_reports_route_collision_while_route_is_still_wrong(monkeypatch, tmp_path):
    service = NodeSSHService(Controller(Client({"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                                                "username": "alice", "port": 22})), tmp_path / "keys")
    _stale_route_profile(service)
    monkeypatch.setattr(service, "_registered_route_diagnostic", lambda *_a: {
        "status": "route_collision", "error": "route_collision", "route_banner": "SSH-2.0-Tailscale"})
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("SSH must not run")))

    result = service.status("hp-linux")

    assert result["status"] == "route_collision" and result["connect_available"] is False


def test_status_never_reverifies_profiles_without_a_prior_route_error(monkeypatch, tmp_path):
    import json
    service = NodeSSHService(Controller(Client({"status": "ready", "host_public_key": "ssh-ed25519 dGVzdA== host",
                                                "username": "alice", "port": 22})), tmp_path / "keys")
    profile_path = _stale_route_profile(service)
    data = json.loads(profile_path.read_text()); data.update(status="auth_failed", error="auth_failed")
    profile_path.write_text(json.dumps(data))
    monkeypatch.setattr("terminal_mcp.node_ssh.subprocess.run",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("SSH must not run")))

    assert service.status("hp-linux")["status"] == "auth_failed"
