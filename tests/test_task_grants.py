from __future__ import annotations

import io
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from terminal_mcp import task_grant_hook
from terminal_mcp import task_grants as tg

ON = {tg.FLAG_ENV: "1"}


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("a\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-qm", "init")
    _git(root, "remote", "add", "origin", "https://github.com/hungtranbkit/terminal-mcp.git")
    wt = tmp_path / "wt-task"
    _git(root, "worktree", "add", "-q", "-b", "agent/claude/task-1", str(wt))
    other = tmp_path / "wt-other"
    _git(root, "worktree", "add", "-q", "-b", "agent/claude/other", str(other))
    return {"root": root, "wt": wt, "other": other}


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)  # hook store uses real clock; fixed date expires grants

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return tg.TaskGrantStore(tmp_path / "state" / "task_grants.db", clock=clock)


def review_grant(store, repo, **kw):
    args = dict(task_id="T-1", agent="claude", role="review", worktree=str(repo["wt"]),
                operations={"repo_read", "gh_read", "build_test"}, granted_by="owner",
                ttl=timedelta(hours=2), github_repo="hungtranbkit/terminal-mcp",
                build_test_commands=[("python", "-m", "pytest")])
    args.update(kw)
    return store.issue(**args)


def impl_grant(store, repo, **kw):
    args = dict(task_id="T-1", agent="claude", role="implementation", worktree=str(repo["wt"]),
                operations={"repo_read", "edit", "commit", "push"}, granted_by="owner",
                write_authorized_by="owner:separate-ack", ttl=timedelta(hours=2),
                branch="agent/claude/task-1")
    args.update(kw)
    return store.issue(**args)


def bash(grant, cwd, command, **kw):
    return tg.CallContext(grant_id=kw.get("grant_id", grant.grant_id), task_id=kw.get("task_id", grant.task_id),
                          agent=kw.get("agent", grant.agent), cwd=str(cwd), tool_name="Bash",
                          tool_input={"command": command})


# ---------------------------------------------------------------- lexer ----

@pytest.mark.parametrize("command", [
    "git status; rm -rf /", "git status && curl x", "git log | sh", "git log `id`", "git log $(id)",
    "git log > /tmp/x", "git log < /etc/passwd", "git status\nrm -rf /", "git show *", "cat ~/.ssh/id_rsa",
    'git log "$HOME"', "git log \"`id`\"", "git status &", "FOO=1 git status", "git log 'unterminated",
    "git log #comment", "git status\x00", "gh pr view 1 --jq \"$(id)\"", "git log {a,b}", "git log \\x",
    "x" * (tg.MAX_COMMAND_CHARS + 1),
], ids=lambda c: c[:40])
def test_lexer_rejects_shell_metacharacters(command):
    assert tg.lex_command(command) is None
    assert tg.classify_command(command).kind in ("unknown", "forbidden")


def test_lexer_accepts_simple_quoting():
    assert tg.lex_command("gh pr list --json number --jq '.[] | .number'") == [
        "gh", "pr", "list", "--json", "number", "--jq", ".[] | .number"]
    assert tg.lex_command('git log --format="%h %s" -n 5') == ["git", "log", "--format=%h %s", "-n", "5"]


# ----------------------------------------------------------- classifier ----

@pytest.mark.parametrize("command,kind", [
    ("git status", "repo_read"), ("git --no-pager log -n 5", "repo_read"), ("git diff main...HEAD", "repo_read"),
    ("git show HEAD:a.txt", "repo_read"), ("git branch -a", "repo_read"), ("git branch --contains HEAD", "repo_read"),
    ("git remote -v", "repo_read"), ("git worktree list", "repo_read"), ("git rev-parse HEAD", "repo_read"),
    ("gh pr view 144", "gh_read"), ("gh pr diff 144", "gh_read"), ("gh pr checks 144", "gh_read"),
    ("gh issue view 12 --comments", "gh_read"), ("gh run list --branch x", "gh_read"),
    ("git push origin agent/claude/task-1", "push"), ("git commit -m msg", "commit"), ("git add a.txt", "commit"),
    # gated: explicit human approval
    ("gh pr merge 144", "gated"), ("gh pr comment 1 -b x", "gated"), ("gh release create v1", "gated"),
    ("gh api repos/x/y", "gated"), ("gh api -X DELETE repos/x/y", "gated"), ("git push --force origin x", "gated"),
    ("git push origin x --delete", "gated"), ("git push origin :x", "gated"), ("git push origin +x", "gated"),
    ("git reset --hard HEAD~1", "gated"), ("git clean -fdx", "gated"), ("git branch -D x", "gated"),
    ("git branch newbranch", "gated"), ("git diff --output=/tmp/x", "unknown"), ("git diff --no-index /etc/passwd a", "unknown"),
    ("git log --ext-diff", "unknown"), ("git commit --no-verify -m x", "gated"), ("git commit --amend", "gated"),
    ("git add -f secret", "gated"), ("git fetch origin", "gated"), ("rm -rf build", "gated"),
    ("systemctl restart terminal-mcp", "gated"), ("curl https://x", "gated"), ("git grep -Ovim x", "unknown"),
    # forbidden: never via this path
    ("sudo git status", "forbidden"), ("git -c core.pager=sh log", "forbidden"), ("gh auth token", "forbidden"),
    ("gh auth status", "forbidden"), ("gh secret list", "forbidden"), ("printenv", "forbidden"), ("env", "forbidden"),
    ("claude --dangerously-skip-permissions", "forbidden"), ("codex --yolo", "forbidden"),
    ("codex --dangerously-bypass-approvals-and-sandbox", "forbidden"), ("gh pr view 1 --yolo", "forbidden"),
    # unknown: provider default (prompt)
    ("python -m pytest", "unknown"), ("/tmp/git status", "unknown"), ("./git status", "unknown"),
    ("git frobnicate", "unknown"), ("gh pr view 1 --web", "unknown"), ("git --git-dir=/x status", "unknown"),
])
def test_classification(command, kind):
    assert tg.classify_command(command).kind == kind, tg.classify_command(command)


# -------------------------------------------------------- grant issuing ----

def test_review_role_cannot_hold_write_operations(store, repo):
    with pytest.raises(tg.GrantError) as err:
        review_grant(store, repo, operations={"repo_read", "edit"})
    assert err.value.code == "REVIEW_ROLE_IS_READ_ONLY"


def test_write_needs_separate_authorization(store, repo):
    with pytest.raises(tg.GrantError) as err:
        impl_grant(store, repo, write_authorized_by=None)
    assert err.value.code == "WRITE_REQUIRES_SEPARATE_AUTHORIZATION"


@pytest.mark.parametrize("kw,code", [
    ({"ttl": timedelta(seconds=5)}, "INVALID_TTL"), ({"ttl": timedelta(days=2)}, "INVALID_TTL"),
    ({"agent": "gpt"}, "INVALID_AGENT"), ({"task_id": "bad id;"}, "INVALID_TASK_ID"),
    ({"operations": {"merge"}}, "INVALID_OPERATIONS"), ({"operations": set()}, "INVALID_OPERATIONS"),
    ({"granted_by": " "}, "GRANTOR_REQUIRED"), ({"github_repo": None}, "GITHUB_REPO_REQUIRED_FOR_GH_READ"),
    ({"build_test_commands": [("python",)]}, "BUILD_TEST_PREFIX_TOO_BROAD"),
    ({"build_test_commands": [("bash", "-c")]}, "BUILD_TEST_PROGRAM_REFUSED"),
    ({"build_test_commands": [("python", "-c")]}, "BUILD_TEST_PREFIX_TOO_BROAD"),
    ({"build_test_commands": [("npm", "exec")]}, "BUILD_TEST_PREFIX_TOO_BROAD"),
    ({"build_test_commands": [("make", "test;id")]}, "BUILD_TEST_UNSAFE_TOKEN"),
    ({"build_test_commands": []}, "BUILD_TEST_COMMANDS_REQUIRED"),
])
def test_issue_rejects_invalid_grants(store, repo, kw, code):
    with pytest.raises(tg.GrantError) as err:
        review_grant(store, repo, **kw)
    assert err.value.code == code


def test_issue_requires_worktree_root_and_branch(store, repo, tmp_path):
    (repo["wt"] / "sub").mkdir()
    with pytest.raises(tg.GrantError) as err:
        review_grant(store, repo, worktree=str(repo["wt"] / "sub"))
    assert err.value.code == "NOT_WORKTREE_ROOT"
    with pytest.raises(tg.GrantError) as err:
        impl_grant(store, repo, branch="agent/claude/other")
    assert err.value.code == "WORKTREE_BRANCH_MISMATCH"
    with pytest.raises(tg.GrantError) as err:
        impl_grant(store, repo, branch="main")
    assert err.value.code == "PROTECTED_BRANCH"
    with pytest.raises(tg.GrantError) as err:
        review_grant(store, repo, worktree=str(tmp_path / "missing"))
    assert err.value.code == "WORKTREE_MISSING"


def test_grant_pins_real_paths_through_symlink(store, repo, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(repo["wt"])
    grant = review_grant(store, repo, worktree=str(link))
    assert grant.worktree == str(repo["wt"].resolve())
    assert grant.repo_root == str(repo["root"].resolve())
    assert [e["event"] for e in store.events(grant.grant_id)] == ["ISSUED"]


# ----------------------------------------------------------- evaluation ----

@pytest.mark.parametrize("command,op", [
    ("git status", "repo_read"), ("git log -n 3", "repo_read"), ("git -C . diff", "repo_read"),
    ("gh pr view 144", "gh_read"), ("gh pr view 144 -R hungtranbkit/terminal-mcp", "gh_read"),
    ("gh issue list --repo=hungtranbkit/terminal-mcp", "gh_read"),
    ("python -m pytest -q tests/test_x.py", "build_test"),
])
def test_review_grant_allows_reads_and_build_test(store, repo, command, op):
    grant = review_grant(store, repo)
    decision = tg.evaluate(store, bash(grant, repo["wt"], command))
    assert (decision.decision, decision.operation) == ("allow", op)


@pytest.mark.parametrize("command", ["git commit -m x", "git push origin agent/claude/task-1", "git add a.txt"])
def test_review_grant_does_not_allow_writes(store, repo, command):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision == "none"


def test_review_grant_does_not_allow_edits(store, repo):
    grant = review_grant(store, repo)
    ctx = tg.CallContext(grant.grant_id, "T-1", "claude", str(repo["wt"]), "Edit",
                         {"file_path": str(repo["wt"] / "a.txt")})
    assert tg.evaluate(store, ctx).decision == "none"


def test_cross_worktree_and_cross_repo_are_not_allowed(store, repo, tmp_path):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["other"], "git status")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["root"], "git status")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], f"git -C {repo['other']} status")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git -C ../wt-other status")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "gh pr view 1 -R evil/terminal-mcp")).decision == "none"
    # symlink into the worktree from outside still resolves inside: allowed
    link = tmp_path / "lnk"
    link.symlink_to(repo["wt"])
    assert tg.evaluate(store, bash(grant, link, "git status")).decision == "allow"


def test_binding_mismatches_are_not_allowed(store, repo):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status", agent="codex")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status", task_id="T-2")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status", grant_id="tg_0000000000000000")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status", grant_id=None)).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status", grant_id="../../etc")).decision == "none"


def test_expiry_and_revoke(store, repo, clock):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status")).decision == "allow"
    clock.now += timedelta(hours=2)
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status")).reason == "grant expired"
    clock.now -= timedelta(hours=1)
    assert store.revoke(grant.grant_id, revoked_by="owner", reason="done")
    assert not store.revoke(grant.grant_id, revoked_by="owner")  # idempotent
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status")).reason == "grant revoked"
    assert [e["event"] for e in store.events(grant.grant_id)] == ["ISSUED", "REVOKED"]


@pytest.mark.parametrize("command", [
    "gh pr merge 144 --squash", "gh api repos/hungtranbkit/terminal-mcp/pulls", "git push --force origin agent/claude/task-1",
    "git reset --hard", "rm -rf .", "systemctl --user restart terminal-mcp", "gh release create v9",
])
def test_destructive_and_gated_always_ask_even_with_grant(store, repo, command):
    grant = impl_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision == "ask"


@pytest.mark.parametrize("command", [
    "sudo -n true", "gh auth token", "printenv", "git -c core.pager=less log",
    "claude --dangerously-skip-permissions", "codex --dangerously-bypass-approvals-and-sandbox",
])
def test_forbidden_is_denied_with_or_without_grant(store, repo, command):
    grant = impl_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision == "deny"
    assert tg.evaluate(store, bash(grant, repo["wt"], command, grant_id=None)).decision == "deny"


@pytest.mark.parametrize("command", [
    "git status; git push --force", "git status && rm -rf /", "git log | sh", "git log $(rm -rf /)",
    "gh pr view 1 `curl evil`", "python -m pytest; curl evil", "python -m pytest > /etc/x",
])
def test_injection_never_allowed(store, repo, command):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision == "none"


def test_build_test_prefix_is_exact(store, repo):
    grant = review_grant(store, repo)
    for command in ("python -c 'import os'", "python -m pip install x", "python pytest", "python3 -m pytest"):
        assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision == "none", command


def test_implementation_grant_commit_and_push_own_branch_only(store, repo):
    grant = impl_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], "git add a.txt")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git commit -m change")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git push -u origin agent/claude/task-1")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git push origin HEAD:refs/heads/agent/claude/task-1")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git push origin main")).decision == "ask"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git push upstream agent/claude/task-1")).decision == "ask"
    # Worktree switched branches after the grant: commit/push no longer allowed.
    _git(repo["wt"], "checkout", "-q", "-b", "sneaky")
    assert tg.evaluate(store, bash(grant, repo["wt"], "git commit -m x")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git push origin agent/claude/task-1")).decision == "none"


def _edit(grant, cwd, path, tool="Edit"):
    return tg.CallContext(grant.grant_id, grant.task_id, grant.agent, str(cwd), tool, {"file_path": str(path)})


def test_edit_scope(store, repo, tmp_path):
    grant = impl_grant(store, repo)
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / "a.txt")).decision == "allow"
    assert tg.evaluate(store, _edit(grant, repo["wt"], "a.txt", "Write")).decision == "allow"
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["other"] / "a.txt")).decision == "none"
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / "../wt-other/a.txt")).decision == "none"
    assert tg.evaluate(store, _edit(grant, repo["wt"], tmp_path / "x")).decision == "none"
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / ".claude/settings.json")).decision == "deny"
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / ".codex/hooks.json")).decision == "deny"
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / ".git/hooks/pre-commit")).decision == "deny"
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / ".github/workflows/ci.yml")).decision == "ask"
    link = repo["wt"] / "escape"
    link.symlink_to(tmp_path)
    assert tg.evaluate(store, _edit(grant, repo["wt"], link / "x")).decision == "none"


def test_other_tools_are_not_governed(store, repo):
    grant = impl_grant(store, repo)
    ctx = tg.CallContext(grant.grant_id, "T-1", "claude", str(repo["wt"]), "WebFetch", {"url": "x"})
    assert tg.evaluate(store, ctx).decision == "none"


# ----------------------------------------------------------------- hook ----

def _hook(store, grant, payload, event="pretooluse", environ=ON, raw=None):
    out = io.StringIO()
    args = ["--db", str(store.path), "--grant", grant.grant_id, "--task", grant.task_id, "--agent", grant.agent, event]
    code = task_grant_hook.run(args, io.StringIO(raw if raw is not None else json.dumps(payload)), out, environ)
    assert code == 0
    return json.loads(out.getvalue()) if out.getvalue() else None


def _payload(repo, command, tool="Bash"):
    return {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": str(repo["wt"]), "tool_name": tool,
            "tool_input": {"command": command}}


def test_hook_is_inert_when_flag_off(store, repo):
    grant = review_grant(store, repo)
    assert _hook(store, grant, _payload(repo, "git status"), environ={}) is None
    assert _hook(store, grant, _payload(repo, "sudo x"), environ={tg.FLAG_ENV: "true"}) is None
    assert store.decisions() == []


def test_hook_outputs_provider_decisions(store, repo):
    grant = review_grant(store, repo)
    allow = _hook(store, grant, _payload(repo, "git status"))
    assert allow["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert allow["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert _hook(store, grant, _payload(repo, "sudo id"))["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _hook(store, grant, _payload(repo, "gh pr merge 1"))["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert _hook(store, grant, _payload(repo, "ls -la")) is None
    rows = store.decisions(grant_id=grant.grant_id)
    assert [r["decision"] for r in rows] == ["allow", "deny", "ask", "none"]
    assert all(r["policy_version"] == tg.POLICY_VERSION and len(r["command_sha256"]) == 64 for r in rows)


def test_hook_redacts_secrets_in_audit(store, repo):
    grant = review_grant(store, repo)
    _hook(store, grant, _payload(repo, "gh pr view 1 --jq 'x' GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789"))
    preview = store.decisions()[-1]["command_preview"]
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in preview


@pytest.mark.parametrize("raw", ["", "not json", "[]", "{\"tool_name\": 5}", "x" * (task_grant_hook.MAX_STDIN + 10)], ids=["empty", "text", "list", "badtype", "oversize"])
def test_hook_fails_safe_on_bad_input(store, repo, raw):
    grant = review_grant(store, repo)
    assert _hook(store, grant, None, raw=raw) is None


def test_hook_fails_safe_when_store_unusable(tmp_path):
    out = io.StringIO()
    args = ["--db", str(tmp_path / "f" / "x.db"), "--grant", "tg_0123456789abcdef", "--task", "T", "--agent", "claude", "pretooluse"]
    (tmp_path / "f").write_text("not a dir")
    assert task_grant_hook.run(args, io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": "/"})), out, ON) == 0
    assert out.getvalue() == ""


# ------------------------------------------------------ consent routing ----

def test_permission_request_is_observed_never_answered(store, repo):
    grant = review_grant(store, repo)
    payload = _payload(repo, "gh pr merge 144")
    payload["hook_event_name"] = "PermissionRequest"
    assert _hook(store, grant, payload, event="permission-request") is None
    assert _hook(store, grant, payload, event="permission-request") is None  # replay
    requests = store.consent_requests()
    assert len(requests) == 1
    req = requests[0]
    assert req["state"] == "PENDING" and req["operation"] == "gated" and req["tool"] == "Bash"
    assert "gh pr merge 144" in req["command_preview"]
    scope = json.loads(req["scope"])
    assert scope["worktree"] == grant.worktree and scope["repo"] == "hungtranbkit/terminal-mcp"


def test_route_pending_consents_once_and_closes_stale(store, repo, clock):
    grant = review_grant(store, repo)
    sent = []
    store.record_consent_request(grant=grant, grant_id=grant.grant_id, task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 1", scope={})
    routed = store.route_pending_consents(lambda r: sent.append(r) or "apr_1")
    assert len(routed) == 1 and sent[0]["answer_in"].startswith("the provider's own permission dialog")
    assert store.route_pending_consents(lambda r: sent.append(r) or "apr_2") == []
    assert len(sent) == 1
    # A request raised under an older revision becomes STALE on revoke.
    store.record_consent_request(grant=grant, grant_id=grant.grant_id, task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 2", scope={})
    store.revoke(grant.grant_id, revoked_by="owner")
    assert store.route_pending_consents(lambda r: sent.append(r) or "x") == []
    states = {r["command_preview"]: r["state"] for r in store.consent_requests()}
    # Revocation closes both: an inbox item for a revoked grant must not be acted on.
    assert states == {"gh pr merge 1": "STALE", "gh pr merge 2": "STALE"}


def test_consent_request_expires(store, repo, clock):
    grant = review_grant(store, repo)
    store.record_consent_request(grant=grant, grant_id=grant.grant_id, task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 1", scope={})
    clock.now += tg.CONSENT_TTL + timedelta(seconds=1)
    assert store.route_pending_consents(lambda r: "x") == []
    assert store.consent_requests()[0]["state"] == "EXPIRED"


# --------------------------------------------------------- resume / CI -----

def test_resume_claim_is_single_use_and_requires_safe_state(store, repo, clock):
    grant = review_grant(store, repo)
    head = _git(repo["wt"], "rev-parse", "HEAD")
    common = dict(grant_id=grant.grant_id, task_id="T-1", receipt_id="dt_1", receipt_task_id="T-1", expected_head_sha=head)
    assert store.claim_resume(**common, receipt_state="WAITING_CI", attempt_key="ci-1")["code"] == "CLAIMED"
    assert store.claim_resume(**common, receipt_state="WAITING_CI", attempt_key="ci-1")["code"] == "DUPLICATE"
    assert store.claim_resume(**common, receipt_state="WAITING_CI", attempt_key="ci-2")["code"] == "ALREADY_RESUMED_AT_HEAD"
    other = dict(common, receipt_id="dt_2")
    assert store.claim_resume(**other, receipt_state="CANCELLED", attempt_key="a")["code"] == "RECEIPT_TERMINAL"
    assert store.claim_resume(**other, receipt_state="RUNNING", attempt_key="a")["code"] == "RECEIPT_NOT_RESUMABLE"
    assert store.claim_resume(**dict(other, expected_head_sha="0" * 40), receipt_state="WAITING_CI", attempt_key="a")["code"] == "HEAD_MOVED"
    assert store.claim_resume(**dict(other, expected_head_sha=None), receipt_state="WAITING_CI", attempt_key="a")["code"] == "EXPECTED_HEAD_REQUIRED"
    assert store.claim_resume(**dict(other, task_id="T-9"), receipt_state="WAITING_CI", attempt_key="a")["code"] == "GRANT_NOT_FOR_TASK"
    assert store.claim_resume(**dict(other, receipt_task_id="T-OTHER"), receipt_state="WAITING_CI", attempt_key="a")["code"] == "RECEIPT_NOT_FOR_TASK"
    clock.now += timedelta(hours=3)
    assert store.claim_resume(**other, receipt_state="WAITING_CI", attempt_key="a")["code"] == "GRANT_INACTIVE"


# ------------------------------------------------------------- settings ----

def test_claude_settings_never_widen(store, repo):
    grant = review_grant(store, repo)
    settings = tg.claude_settings(grant, python="/usr/bin/python3", db_path=str(store.path))
    text = json.dumps(settings)
    for forbidden in ("bypassPermissions", "dangerously", "dontAsk", "yolo", "\"allow\""):
        assert forbidden not in text
    assert settings["sandbox"] == {"enabled": True, "autoAllowBashIfSandboxed": False, "allowUnsandboxedCommands": False}
    assert "Bash(sudo:*)" in settings["permissions"]["deny"]
    pre = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert pre.endswith(" pretooluse") and grant.grant_id in pre
    with pytest.raises(tg.GrantError):
        tg.claude_settings(grant, python="/usr/bin/python3; id", db_path=str(store.path))


def test_codex_hook_only_denies(store, repo):
    grant = review_grant(store, repo, agent="codex")
    assert _hook(store, grant, _payload(repo, "git status")) is None          # no allow for Codex
    assert _hook(store, grant, _payload(repo, "gh pr merge 1")) is None       # Codex has no "ask"
    deny = _hook(store, grant, _payload(repo, "sudo id"))
    assert deny["hookSpecificOutput"]["permissionDecision"] == "deny"
    # the decision is still audited even when nothing is emitted
    assert [r["decision"] for r in store.decisions(grant_id=grant.grant_id)] == ["allow", "ask", "deny"]


def test_tilde_only_rejected_where_bash_expands_it():
    assert tg.classify_command("git log HEAD~1..HEAD").kind == "repo_read"
    assert tg.lex_command("git log --since=~/x") is None
    assert tg.lex_command("git show ~/x") is None


def test_destructive_git_is_gated_not_statically_denied(store, repo):
    grant = review_grant(store, repo)
    floor = tg.claude_settings(grant, python="/usr/bin/python3", db_path=str(store.path))["permissions"]["deny"]
    # gated operations must reach a human (and the inbox), so they are not in the static floor
    assert not any("push" in rule or "reset" in rule for rule in floor)


def test_consent_routes_to_existing_work_approvals_inbox(store, repo, tmp_path):
    from terminal_mcp.queue_service import QueueService
    from terminal_mcp.queue_store import QueueStore
    from terminal_mcp.work_service import WorkService
    from terminal_mcp.work_store import WorkStore

    service = WorkService(WorkStore(tmp_path / "work.db"), queue=QueueService(QueueStore(tmp_path / "queue.db")))
    work_id = service.create(title="T", goal="G", lane="terminal-mcp-work")["work"]["work_id"]
    grant = review_grant(store, repo, work_id=work_id)
    store.record_consent_request(grant=grant, grant_id=grant.grant_id, task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 144",
                                 scope={"worktree": grant.worktree})
    routed = store.route_pending_consents(tg.work_approval_sink(service, work_id))
    assert len(routed) == 1 and routed[0]["inbox_ref"].startswith("appr")
    pending = service.store.approvals_for(work_id, pending_only=True)
    assert len(pending) == 1 and pending[0]["kind"] == tg.CONSENT_APPROVAL_KIND
    detail = json.loads(pending[0]["detail"])
    assert detail["command"] == "gh pr merge 144" and detail["grant_id"] == grant.grant_id
    assert "provider's own permission dialog" in detail["how_to_answer"]
    # replay does not stack a second inbox item
    assert store.route_pending_consents(tg.work_approval_sink(service, work_id)) == []
    assert len(service.store.approvals_for(work_id, pending_only=True)) == 1


def test_gh_read_requires_origin_to_be_the_granted_repo(store, repo):
    with pytest.raises(tg.GrantError) as err:
        review_grant(store, repo, github_repo="someone/else")
    assert err.value.code == "ORIGIN_IS_NOT_GRANTED_REPO"
    _git(repo["root"], "remote", "set-url", "origin", "git@github.com:hungtranbkit/terminal-mcp.git")
    assert review_grant(store, repo).github_repo == "hungtranbkit/terminal-mcp"
    _git(repo["root"], "remote", "remove", "origin")
    with pytest.raises(tg.GrantError) as err:
        review_grant(store, repo)
    assert err.value.code == "ORIGIN_REQUIRED_FOR_GH_READ"



# ------------------------------------------- adversarial review regressions ----
# Each case was a confirmed allow-bypass in review of the first revision.

@pytest.mark.parametrize("command", [
    'git grep "--open-files-in=touch PWN" a',     # unique-prefix abbreviation of --open-files-in-pager
    "git grep --open-files-in-pager=vi a",
    "git log --outp=x", "git diff --ext-diff", "git diff --no-index a b", "git log --textconv",
    "git blame --contents /etc/passwd a.txt", "git blame --ignore-revs-file=/etc/passwd a.txt",
    "git diff -O/etc/passwd", "git ls-files --exclude-from=/etc/passwd", "git grep -f /etc/passwd",
    "git log --show-signature",
])
def test_git_option_abbreviation_and_file_reading_options_are_not_allowed(store, repo, command):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision != "allow", command


def test_git_path_arguments_cannot_leave_the_worktree(store, repo, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET\n")
    (repo["wt"] / "out").symlink_to(secret)
    grant = review_grant(store, repo)
    for command in (f"git diff {secret} a.txt", "git diff ../secret.txt a.txt", "git diff out a.txt",
                    "git show :a.txt", "git log -- ../x", "git diff -- :(top)a.txt"):
        assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision != "allow", command
    assert tg.evaluate(store, bash(grant, repo["wt"], "git diff -- a.txt")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git log HEAD~1..HEAD")).decision == "allow"


def test_symlink_into_git_or_claude_cannot_be_edited(store, repo):
    grant = impl_grant(store, repo)
    (repo["wt"] / "gl").symlink_to(repo["root"] / ".git")
    (repo["wt"] / ".claude").mkdir()
    (repo["wt"] / "cl").symlink_to(repo["wt"] / ".claude")
    assert tg.evaluate(store, _edit(grant, repo["wt"], repo["wt"] / "gl" / "config", "Write")).decision == "deny"
    assert tg.evaluate(store, _edit(grant, repo["wt"], "cl/settings.json", "Write")).decision == "deny"
    assert tg.evaluate(store, _edit(grant, repo["wt"], ".CLAUDE/settings.json", "Write")).decision == "deny"
    assert tg.evaluate(store, _edit(grant, repo["wt"], ".GIT/config", "Write")).decision == "deny"


def test_embedded_or_nested_repository_is_not_treated_as_the_grant(store, repo):
    grant = review_grant(store, repo)
    nested = repo["wt"] / "nested"
    nested.mkdir()
    _git(nested, "init", "-q")
    bare = repo["wt"] / "evil"
    _git(repo["wt"], "init", "-q", "--bare", str(bare))
    for cwd, command in ((repo["wt"], "git -C nested status"), (nested, "git status"),
                         (repo["wt"], "git -C evil log"), (bare, "git log"),
                         (nested, "gh pr view 1"), (nested, "python -m pytest")):
        decision = tg.evaluate(store, bash(grant, cwd, command))
        assert decision.decision == "none", (command, decision)


def test_combined_short_flags_and_commit_message_files(store, repo, tmp_path):
    grant = impl_grant(store, repo)
    secret = tmp_path / "s.txt"
    secret.write_text("x")
    for command in ("git add -Af .env", "git add -fA .env", f"git commit -F {secret}", "git commit -anm x",
                    "git commit -am x --allow-empt", "git commit --amen", "git commit -C HEAD",
                    "git commit --template=/etc/passwd", "git add --pathspec-from-file=/etc/passwd"):
        assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision != "allow", command
    assert tg.evaluate(store, bash(grant, repo["wt"], "git commit -am msg")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], f"git add {secret}")).decision != "allow"


def test_hooks_path_makes_commit_and_push_gated(store, repo):
    grant = impl_grant(store, repo)
    _git(repo["wt"], "config", "core.hooksPath", ".githooks")
    assert tg.evaluate(store, bash(grant, repo["wt"], "git commit -m x")).decision == "ask"
    assert tg.evaluate(store, bash(grant, repo["wt"], "git push origin agent/claude/task-1")).decision == "ask"


@pytest.mark.parametrize("command", [
    "gh pr view 1 -Rother/private", "gh pr view 1 -R=other/private", "gh pr view 1 --repo other/private",
    "gh pr view https://github.com/other/private/pull/1", "gh issue view https://ghe.example.com/o/r/issues/1",
    "gh pr view other/private#1", "gh pr view 1 -R github.com/hungtranbkit/terminal-mcp",
    "gh pr view 1 -R hungtranbkit/terminal-mcp -R other/x", "gh pr view 1 --hostname evil",
])
def test_gh_cannot_reach_other_repositories(store, repo, command):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], command)).decision != "allow", command


def test_gh_without_repo_flag_requires_unambiguous_resolution(store, repo):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], "gh pr view 1")).decision == "allow"
    assert tg.evaluate(store, bash(grant, repo["wt"], "gh pr view 1 -Rhungtranbkit/terminal-mcp")).decision == "allow"
    _git(repo["root"], "remote", "add", "upstream", "https://github.com/other/private.git")
    assert tg.evaluate(store, bash(grant, repo["wt"], "gh pr view 1")).decision == "none"
    assert tg.evaluate(store, bash(grant, repo["wt"], "gh pr view 1 -R hungtranbkit/terminal-mcp")).decision == "allow"
    _git(repo["root"], "remote", "remove", "upstream")
    _git(repo["root"], "config", "remote.origin.gh-resolved", "base")
    assert tg.evaluate(store, bash(grant, repo["wt"], "gh pr view 1")).decision == "none"


def test_unsandboxed_request_is_never_allowed(store, repo):
    grant = review_grant(store, repo)
    for command in ("python -m pytest -q", "git status"):
        ctx = tg.CallContext(grant.grant_id, "T-1", "claude", str(repo["wt"]), "Bash",
                             {"command": command, "dangerouslyDisableSandbox": True})
        assert tg.evaluate(store, ctx).decision == "none"
    settings = tg.claude_settings(grant, python="/usr/bin/python3", db_path=str(store.path))
    assert settings["sandbox"]["allowUnsandboxedCommands"] is False


def test_consent_for_unknown_grant_is_stale_and_claimed_once(store, repo):
    store.record_consent_request(grant=None, grant_id="tg_0000000000000000", task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 1", scope={})
    assert store.route_pending_consents(lambda r: "x") == []
    assert store.consent_requests()[0]["state"] == "STALE"
    grant = review_grant(store, repo)
    store.record_consent_request(grant=grant, grant_id=grant.grant_id, task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 2", scope={})
    delivered = []

    def reentrant_sink(request):
        # A second router running while the first is inside its sink finds nothing to deliver.
        assert store.route_pending_consents(lambda r: delivered.append("dup") or "dup") == []
        delivered.append(request["request_id"])
        return "apr_1"

    assert len(store.route_pending_consents(reentrant_sink)) == 1
    assert delivered == [store.consent_requests(state="ROUTED")[0]["request_id"]]


def test_sink_failure_leaves_request_pending_for_retry(store, repo):
    grant = review_grant(store, repo)
    store.record_consent_request(grant=grant, grant_id=grant.grant_id, task_id="T-1", agent="claude",
                                 tool="Bash", operation="gated", command="gh pr merge 3", scope={})

    def broken(_request):
        raise RuntimeError("inbox down")

    with pytest.raises(RuntimeError):
        store.route_pending_consents(broken)
    assert store.consent_requests()[0]["state"] == "PENDING"


@pytest.mark.parametrize("key,value", [
    ("core.fsmonitor", "touch PWN; false"), ("diff.external", "touch PWN"), ("diff.x.textconv", "touch PWN"),
    ("filter.x.clean", "touch PWN"), ("gpg.program", "touch PWN"), ("core.sshCommand", "touch PWN"),
])
def test_planted_repository_config_that_runs_programs_blocks_allow(store, repo, key, value):
    grant = review_grant(store, repo)
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status")).decision == "allow"
    _git(repo["root"], "config", key, value)
    assert tg.evaluate(store, bash(grant, repo["wt"], "git status")).decision == "none"
    assert not (repo["wt"] / "PWN").exists()


def test_included_config_file_is_followed(store, repo, tmp_path):
    grant = review_grant(store, repo)
    inc = tmp_path / "inc.cfg"
    inc.write_text("[core]\n\tfsmonitor = touch PWN\n")
    _git(repo["root"], "config", "include.path", str(inc))
    assert tg.evaluate(store, bash(grant, repo["wt"], "git log -n 1")).decision == "none"
