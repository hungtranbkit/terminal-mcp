"""Workspace trust preflight: designated roots only, validated paths only,
the agent's own per-path entry, never blanket trust, never an override."""

import json
import os
import subprocess
import tomllib
from types import SimpleNamespace

import pytest

from terminal_mcp import workspace_trust as W
from terminal_mcp.config import AppConfig, InputPolicyConfig, PermissionsConfig, SessionLifecycleConfig


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def world(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    repo = ws / "proj"
    repo.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "sub").mkdir()
    (repo / "sub" / "f").write_text("x")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    git("worktree", "add", "-q", str(ws / "proj-wt"), "-b", "wt", cwd=repo)
    other = ws / "other"
    other.mkdir()
    git("init", "-q", cwd=other)
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".claude.json").write_text(json.dumps({"numStartups": 7, "projects": {
        "/elsewhere": {"hasTrustDialogAccepted": True, "allowedTools": ["x"]}}}))
    os.chmod(home / ".claude.json", 0o600)
    (home / ".codex" / "config.toml").write_text('model = "m"\n\n[projects."/elsewhere"]\ntrust_level = "trusted"\n')
    for d in (ws, repo, ws / "proj-wt", other):
        os.chmod(d, 0o755)
    config = AppConfig(permissions=PermissionsConfig(True, True), allowed_session_patterns=("t-*",),
                       input_policy=InputPolicyConfig(allowed_session_patterns=("t-*",)),
                       session_lifecycle=SessionLifecycleConfig(enabled=True, allowed_cwd_roots=(str(ws),)))
    env = {W.FLAG_ENV: "1", W.ROOTS_ENV: str(repo)}
    return SimpleNamespace(ws=ws, repo=repo, other=other, home=home, config=config, env=env)


def run(world, agent, cwd, **kw):
    return W.preflight(agent, cwd, world.config, env=kw.pop("env", world.env), home=world.home, **kw)


def claude_projects(world):
    return json.loads((world.home / ".claude.json").read_text())["projects"]


def codex_projects(world):
    return tomllib.loads((world.home / ".codex" / "config.toml").read_text())["projects"]


def snapshot(world):
    return ((world.home / ".claude.json").read_bytes(), (world.home / ".codex" / "config.toml").read_bytes())


# -- READY on a designated project, idempotent, other settings preserved -------------

def test_new_session_claude_and_codex_get_their_own_entry(world):
    a = run(world, "claude", world.repo)
    b = run(world, "codex", world.repo)
    assert a["state"] == b["state"] == "READY" and a["code"] == b["code"] == "TRUST_APPLIED"
    assert claude_projects(world)[str(world.repo.resolve())]["hasTrustDialogAccepted"] is True
    assert codex_projects(world)[str(world.repo.resolve())]["trust_level"] == "trusted"
    data = json.loads((world.home / ".claude.json").read_text())
    assert data["numStartups"] == 7 and data["projects"]["/elsewhere"]["allowedTools"] == ["x"]
    assert tomllib.loads((world.home / ".codex" / "config.toml").read_text())["model"] == "m"
    assert oct(os.stat(world.home / ".claude.json").st_mode & 0o777) == "0o600"


def test_second_launch_and_resume_write_nothing(world):
    run(world, "claude", world.repo); run(world, "codex", world.repo)
    before = snapshot(world)
    mtimes = [os.stat(p).st_mtime_ns for p in (world.home / ".claude.json", world.home / ".codex" / "config.toml")]
    assert run(world, "claude", world.repo)["code"] == "ALREADY_TRUSTED"
    assert run(world, "codex", world.repo)["code"] == "ALREADY_TRUSTED"
    assert snapshot(world) == before
    assert mtimes == [os.stat(p).st_mtime_ns for p in (world.home / ".claude.json", world.home / ".codex" / "config.toml")]


def test_validated_descendants_and_worktrees(world):
    sub = run(world, "claude", world.repo / "sub")
    wt = run(world, "codex", world.ws / "proj-wt")
    wt_claude = run(world, "claude", world.ws / "proj-wt")
    assert sub["state"] == wt["state"] == wt_claude["state"] == "READY"
    assert str((world.repo / "sub").resolve()) in claude_projects(world)
    assert codex_projects(world)[str((world.ws / "proj-wt").resolve())]["trust_level"] == "trusted"
    assert wt["canonical_root"] == str(world.repo.resolve())


# -- never blanket trust -----------------------------------------------------------

def test_undesignated_repo_and_non_git_folder_are_untouched(world):
    before = snapshot(world)
    plain = world.ws / "plain"
    plain.mkdir()
    for cwd in (world.other, plain, world.ws):
        for agent in ("claude", "codex"):
            assert run(world, agent, cwd)["state"] == "NOT_DESIGNATED"
    assert snapshot(world) == before


def test_nested_repo_inside_a_designated_one_is_a_different_identity(world):
    nested = world.repo / "vendor"
    nested.mkdir()
    git("init", "-q", cwd=nested)
    before = snapshot(world)
    out = run(world, "claude", nested)
    assert out["state"] == "NOT_DESIGNATED" and out["code"] == "PROJECT_ROOT_NOT_TRUSTED"
    assert snapshot(world) == before


def test_symlink_escape_is_resolved_before_containment(world, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    git("init", "-q", cwd=outside)
    link = world.ws / "link-out"
    link.symlink_to(outside)
    env = {**world.env, W.ROOTS_ENV: os.pathsep.join([str(world.repo), str(outside)])}
    before = snapshot(world)
    out = run(world, "claude", link, env=env)
    assert out["state"] == "NOT_DESIGNATED" and out["code"] == "CWD_NOT_ALLOWED"
    assert snapshot(world) == before
    inside = world.ws / "link-in"
    inside.symlink_to(world.repo)
    ok = run(world, "claude", inside)
    assert ok["state"] == "READY" and ok["path"] == str(world.repo.resolve())   # canonical, not the link


@pytest.mark.parametrize("root", ["/", "/tmp", "HOME", "relative/path", "/does/not/exist"])
def test_broad_or_invalid_designations_are_ignored(world, monkeypatch, root):
    monkeypatch.setenv("HOME", str(world.home))
    value = str(world.home) if root == "HOME" else root
    assert W.designated_roots(world.config, {W.ROOTS_ENV: value}) == ()


def test_not_owned_by_this_user_is_not_trusted(world, monkeypatch):
    import terminal_mcp.agent_launch_policy as policy
    monkeypatch.setattr(policy, "_owned_by_current_user", lambda path: False)
    before = snapshot(world)
    assert run(world, "codex", world.repo)["code"] == "PROJECT_NOT_OWNED_BY_OPERATOR"
    assert snapshot(world) == before


def test_world_writable_project_is_blocked(world):
    os.chmod(world.repo, 0o777)
    try:
        before = snapshot(world)
        out = run(world, "claude", world.repo)
        assert out["state"] == "BLOCKED" and out["code"] == "WORLD_WRITABLE_PROJECT"
        assert snapshot(world) == before
    finally:
        os.chmod(world.repo, 0o755)


# -- agent-specific semantics and owner choices -------------------------------------

def test_codex_explicit_untrusted_is_never_overridden(world):
    path = world.home / ".codex" / "config.toml"
    path.write_text(path.read_text() + f'\n[projects."{world.repo.resolve()}"]\ntrust_level = "untrusted"\n')
    before = path.read_bytes()
    out = run(world, "codex", world.repo)
    assert out["state"] == "BLOCKED" and out["code"] == "OWNER_SET_TRUST_LEVEL"
    assert path.read_bytes() == before


def test_unparseable_agent_config_is_never_rewritten(world):
    path = world.home / ".codex" / "config.toml"
    path.write_text("this is = = not toml")
    before = path.read_bytes()
    assert run(world, "codex", world.repo)["code"] == "AGENT_CONFIG_UNREADABLE"
    assert path.read_bytes() == before


def test_symlinked_agent_config_is_refused(world, tmp_path):
    real = tmp_path / "real.json"
    real.write_text("{}")
    (world.home / ".claude.json").unlink()
    (world.home / ".claude.json").symlink_to(real)
    assert run(world, "claude", world.repo)["code"] == "AGENT_CONFIG_NOT_OWNED"
    assert real.read_text() == "{}"


def test_concurrent_cli_write_is_never_clobbered(world, monkeypatch):
    path = world.home / ".claude.json"
    real = W._atomic_replace
    calls = {"n": 0}

    def racing(p, text, before, *rest):
        calls["n"] += 1
        if calls["n"] == 1:                    # the CLI writes between our read and rename
            data = json.loads(p.read_text())
            data["numStartups"] = 8
            p.write_text(json.dumps(data))
            os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns + 10_000_000))
        return real(p, text, before, *rest)
    monkeypatch.setattr(W, "_atomic_replace", racing)
    out = run(world, "claude", world.repo)
    data = json.loads(path.read_text())
    assert out["code"] == "TRUST_APPLIED" and calls["n"] == 2
    assert data["numStartups"] == 8                       # the CLI's write survived
    assert data["projects"][str(world.repo.resolve())]["hasTrustDialogAccepted"] is True


def test_flag_off_and_non_agent_shells_do_nothing(world):
    before = snapshot(world)
    assert run(world, "claude", world.repo, env={W.ROOTS_ENV: str(world.repo)})["state"] == "OFF"
    assert run(world, "shell", world.repo)["state"] == "NOT_DESIGNATED"
    assert snapshot(world) == before


def test_preflight_without_apply_reports_and_writes_nothing(world):
    before = snapshot(world)
    out = run(world, "claude", world.repo, apply=False)
    assert out["state"] == "BLOCKED" and out["code"] == "TRUST_NOT_APPLIED"
    assert snapshot(world) == before


def test_runtime_trust_prompt_answering_stays_forbidden():
    from terminal_mcp import autonomy, delegation
    assert "trust_folder" in autonomy.FORBIDDEN_ACTIONS and "trust_folder" in delegation.FORBIDDEN_ACTIONS


# -- through the real launch path: new session, resume, worktree, node transfer -----

class Backend:
    def __init__(self):
        self.exists = False
        self.launches = []

    def get_session(self, name):
        if not self.exists:
            return None
        return SimpleNamespace(session_id="$1", pane_id="%1", created_epoch=1, pane_dead=False,
                               pane_current_command="claude")

    def new_session(self, name, cwd, command, **kwargs):
        self.exists = True
        self.launches.append((cwd, kwargs.get("extra_args")))
        return False, None

    def capture_lines(self, *args, **kwargs):
        return ["> "]

    def kill_session(self, name):
        self.exists = False


def create(world, monkeypatch, cwd, *, extra_args=(), home=None):
    from dataclasses import replace
    from terminal_mcp.lifecycle import SessionLifecycleService
    from tests.capacity_fixtures import supply_positive_local_capacity
    supply_positive_local_capacity(monkeypatch, cwd)
    monkeypatch.setenv("HOME", str(home or world.home))
    for key, value in world.env.items():
        monkeypatch.setenv(key, value)
    config = replace(world.config, session_lifecycle=replace(
        world.config.session_lifecycle, launch_commands=(("claude", "claude"),),
        create_ready_timeout_seconds=0.5))
    backend = Backend()
    svc = SessionLifecycleService(config, backend)
    monkeypatch.setattr(svc, "launch_command_for", lambda agent: "claude")
    return svc.create("t-trust", "claude", str(cwd), extra_args=extra_args), backend


def test_create_new_session_applies_trust_before_launch(world, monkeypatch):
    result, backend = create(world, monkeypatch, world.repo)
    assert result["workspace_trust"]["state"] == "READY" and backend.launches
    assert claude_projects(world)[str(world.repo.resolve())]["hasTrustDialogAccepted"] is True


def test_create_resume_is_idempotent(world, monkeypatch):
    create(world, monkeypatch, world.repo)
    before = snapshot(world)
    result, backend = create(world, monkeypatch, world.repo, extra_args=("--resume", "abc"))
    assert result["workspace_trust"]["code"] == "ALREADY_TRUSTED"
    assert backend.launches[0][1] == ("--resume", "abc") and snapshot(world) == before


def test_create_in_a_worktree(world, monkeypatch):
    result, _ = create(world, monkeypatch, world.ws / "proj-wt")
    assert result["workspace_trust"]["state"] == "READY"


def test_node_transfer_trusts_on_the_destination_node_only(world, monkeypatch, tmp_path):
    dest = tmp_path / "dest-home"
    dest.mkdir()
    (dest / ".claude.json").write_text("{}")
    os.chmod(dest / ".claude.json", 0o600)
    source_before = snapshot(world)
    result, _ = create(world, monkeypatch, world.repo, home=dest)
    assert result["workspace_trust"]["state"] == "READY"
    assert json.loads((dest / ".claude.json").read_text())["projects"][str(world.repo.resolve())]
    assert snapshot(world) == source_before


def test_create_outside_designation_keeps_the_ordinary_path(world, monkeypatch):
    before = snapshot(world)
    result, backend = create(world, monkeypatch, world.other)
    assert result["workspace_trust"]["state"] == "NOT_DESIGNATED" and backend.launches
    assert snapshot(world) == before


def test_validator_accepts_a_subdirectory_of_a_trusted_project(world):
    """Regression (found here): git prints --git-common-dir relative to the
    cwd (../.git from a subdirectory); it was resolved against the toplevel,
    so every subdirectory of a trusted project was refused."""
    from terminal_mcp.agent_launch_policy import validate_project_directory
    out = validate_project_directory(world.repo / "sub", allowed_roots=(str(world.ws),),
                                     trusted_project_roots=(str(world.repo),))
    assert out.canonical_repo_root == world.repo.resolve()



# -- independent review 11 regressions ----------------------------------------------

def test_r11_sibling_with_a_gitfile_pointing_at_the_designated_repo_is_refused(world):
    rogue = world.ws / "rogue"
    rogue.mkdir()
    (rogue / ".git").write_text(f"gitdir: {world.repo / '.git'}\n")
    before = snapshot(world)
    for agent in ("claude", "codex"):
        out = run(world, agent, rogue)
        assert out["state"] == "NOT_DESIGNATED" and out["code"] == "WORKTREE_NOT_REGISTERED", out
    assert snapshot(world) == before


def test_r11_forged_worktree_dir_without_registration_is_refused(world):
    rogue = world.ws / "rogue2"
    rogue.mkdir()
    fake = world.repo / ".git" / "worktrees" / "rogue2"
    fake.mkdir(parents=True)
    (fake / "commondir").write_text("../..\n")
    (fake / "HEAD").write_text("ref: refs/heads/main\n")
    (fake / "gitdir").write_text(str(world.ws / "elsewhere" / ".git") + "\n")   # back-link elsewhere
    (rogue / ".git").write_text(f"gitdir: {fake}\n")
    before = snapshot(world)
    assert run(world, "claude", rogue)["state"] == "NOT_DESIGNATED"
    assert snapshot(world) == before


def test_r11_directory_swapped_during_trust_is_rolled_back(world, monkeypatch, tmp_path):
    real = W._atomic_replace
    swapped = {"done": False}

    def swap_then_write(p, text, before, *rest):
        out = real(p, text, before, *rest)
        if not swapped["done"]:
            swapped["done"] = True
            os.rename(world.repo, tmp_path / "moved-away")
            other = world.repo
            other.mkdir()
            git("init", "-q", cwd=other)
        return out
    monkeypatch.setattr(W, "_atomic_replace", swap_then_write)
    out = run(world, "claude", world.repo)
    assert out["state"] == "BLOCKED" and out["code"] == "PROJECT_CHANGED_DURING_TRUST"
    entry = claude_projects(world).get(str(world.repo.resolve()), {})
    assert entry.get("hasTrustDialogAccepted") is not True


def test_r11_same_size_same_mtime_concurrent_edit_is_detected(world, monkeypatch):
    path = world.home / ".claude.json"
    real = W._atomic_replace
    calls = {"n": 0}

    def sneaky(p, text, before, *rest):
        calls["n"] += 1
        if calls["n"] == 1:
            raw = p.read_bytes()
            p.write_bytes(raw.replace(b'"numStartups": 7', b'"numStartups": 9'))
            os.utime(p, ns=(before.st_atime_ns, before.st_mtime_ns))     # same size, same mtime
        return real(p, text, before, *rest)
    monkeypatch.setattr(W, "_atomic_replace", sneaky)
    out = run(world, "claude", world.repo)
    assert out["code"] == "TRUST_APPLIED" and calls["n"] == 2
    assert json.loads(path.read_text())["numStartups"] == 9


def test_r11_unexpandable_designation_never_breaks_a_launch(world):
    env = {**world.env, W.ROOTS_ENV: os.pathsep.join(["~nonexistentuser-xyz/project", str(world.repo)])}
    assert run(world, "claude", world.repo, env=env)["state"] == "READY"
    from terminal_mcp.agent_launch_policy import LaunchPolicyError, validate_project_directory
    with pytest.raises(LaunchPolicyError) as e:
        validate_project_directory(world.repo, allowed_roots=(str(world.ws),),
                                   trusted_project_roots=("~nonexistentuser-xyz/p",))
    assert e.value.code == "TRUSTED_PROJECT_ROOTS_INVALID"


# -- independent review 12 regressions ----------------------------------------------

def test_r12_codex_rollback_survives_a_concurrent_append_and_proves_removal(world, monkeypatch, tmp_path):
    real = W._atomic_replace
    state = {"swapped": False}

    def swap_then_write(p, text, before, *rest):
        out = real(p, text, before, *rest)
        if not state["swapped"]:
            state["swapped"] = True
            with open(p, "a") as handle:
                handle.write("# concurrent edit\n")
            os.rename(world.repo, tmp_path / "moved-away")
            world.repo.mkdir()
            git("init", "-q", cwd=world.repo)
        return out
    monkeypatch.setattr(W, "_atomic_replace", swap_then_write)
    out = run(world, "codex", world.repo)
    assert out["code"] == "PROJECT_CHANGED_DURING_TRUST" and out["rolled_back"] is True
    assert str(world.repo.resolve()) not in codex_projects(world)
    assert "# concurrent edit" in (world.home / ".codex" / "config.toml").read_text()


def test_r12_relative_worktree_backlink_is_accepted(world):
    wt = world.ws / "proj-wt"
    gitdir = world.repo / ".git" / "worktrees" / "proj-wt" / "gitdir"
    rel = os.path.relpath(wt / ".git", gitdir.parent)
    gitdir.write_text(rel + "\n")
    assert run(world, "codex", wt)["state"] == "READY"


def test_r12_rollback_reports_false_when_it_cannot_prove_removal(world, monkeypatch):
    path = world.home / ".codex" / "config.toml"
    path.write_text(path.read_text() + f'\n[projects."{world.repo.resolve()}"]\ntrust_level = "trusted"   # by hand\n')
    assert W._rollback("codex", world.home, world.repo.resolve()) is False


def test_r13_rollback_never_moves_keys_into_another_project(world):
    path = world.home / ".codex" / "config.toml"
    target = world.repo.resolve()
    path.write_text(path.read_text() + f'\n[projects."{target}"]\ntrust_level = "trusted"\ncustom_setting = true\n')
    before = path.read_bytes()
    assert W._rollback("codex", world.home, target) is False
    assert path.read_bytes() == before
    import tomllib
    assert "custom_setting" not in tomllib.loads(path.read_text())["projects"]["/elsewhere"]


def test_r14_rollback_with_a_preexisting_empty_projects_table(world):
    path = world.home / ".codex" / "config.toml"
    path.write_text('model = "m"\n[projects]\n')
    target = world.repo.resolve()
    path.write_text(path.read_text() + f'\n[projects."{target}"]\ntrust_level = "trusted"\n')
    assert W._rollback("codex", world.home, target) is True
    import tomllib
    assert str(target) not in tomllib.loads(path.read_text()).get("projects", {})
