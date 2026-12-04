"""Task-scoped, least-privilege runtime grants for agent sessions (flag OFF).

AUTONOMY_FIRST, runtime half. An owner issues a grant bound to ONE task, ONE
repository, ONE worktree, ONE agent, a fixed set of operations and an
expiry. A provider hook (see ``task_grant_hook``) asks ``evaluate`` about
each tool call the agent makes:

* ``allow``  -- the call is inside the grant: read-only git and gh PR/issue
  reads in the granted worktree, the grant's exact build/test commands,
  and, only for separately authorized implementation grants, edits inside
  the worktree and commit/push to the grant's own branch.
* ``ask``    -- a gated operation (merge, deploy, release, ``gh api``,
  destructive git, push outside the grant ...). The provider shows its
  normal prompt to a human; nothing here answers it.
* ``deny``   -- never allowed through this path: privilege escalation,
  bypass flags, secret reads, self-widening (editing agent settings/hooks).
* ``none``   -- no opinion; the provider's own policy decides (normally a
  prompt). Used for everything unknown and whenever the grant is not valid.

The evaluator NEVER widens provider permissions: provider deny rules still
win over a hook ``allow`` and the provider sandbox is never disabled. It is
fail-safe: any error yields ``none``, which falls back to the provider's own
prompt, i.e. to a human.

Distinction kept throughout: an *internal task approval* (this grant) is the
owner's decision about scope. *Provider consent* is the provider's own
approval dialog. When the provider still requires consent, the request is
recorded here with its exact operation/scope and routed to the admin inbox
(``work_approvals``); the human answers in the provider's supported UI.

Disabled unless ``TERMINAL_MCP_TASK_GRANTS=1``.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .redaction import redact_text
from .schema import Migration, apply_migrations

POLICY_VERSION = "task-grants-v1"
FLAG_ENV = "TERMINAL_MCP_TASK_GRANTS"
DB_ENV = "TERMINAL_MCP_TASK_GRANTS_DB"

ALLOW, ASK, DENY, NONE = "allow", "ask", "deny", "none"

# Operations an owner can grant.
OP_REPO_READ = "repo_read"      # read-only git in the worktree
OP_GH_READ = "gh_read"          # gh pr/issue/run reads for the grant's repo
OP_BUILD_TEST = "build_test"    # the grant's exact build/test commands, sandboxed
OP_EDIT = "edit"                # file edits inside the worktree
OP_COMMIT = "commit"            # git add/commit on the grant branch
OP_PUSH = "push"                # git push of the grant branch to origin, no force
READ_ONLY_OPERATIONS = frozenset({OP_REPO_READ, OP_GH_READ, OP_BUILD_TEST})
WRITE_OPERATIONS = frozenset({OP_EDIT, OP_COMMIT, OP_PUSH})
ALL_OPERATIONS = READ_ONLY_OPERATIONS | WRITE_OPERATIONS

ROLE_REVIEW = "review"
ROLE_IMPLEMENTATION = "implementation"
ROLES = frozenset({ROLE_REVIEW, ROLE_IMPLEMENTATION})
AGENTS = frozenset({"claude", "codex"})

MIN_TTL = timedelta(minutes=1)
MAX_TTL = timedelta(hours=24)
MAX_COMMAND_CHARS = 2000

_GRANT_ID_RE = re.compile(r"^tg_[0-9a-f]{16}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
_BRANCH_RE = re.compile(r"^(?!.*\.\.)(?!/)(?!.*//)[A-Za-z0-9][A-Za-z0-9._/-]{0,199}(?<![./])$")
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9_./:=@,+%-]*$")


class GrantError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def enabled(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(FLAG_ENV, "").strip() == "1"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def default_store_path() -> Path:
    override = os.environ.get(DB_ENV)
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "task_grants.db"


# --------------------------------------------------------------------------
# Command lexing. Only a deliberately small, quote-aware subset of POSIX
# shell syntax is accepted. Anything that could chain, substitute, redirect,
# glob or expand is rejected outright, so the parsed argv is exactly what the
# shell will execute.
# --------------------------------------------------------------------------

_UNQUOTED_FORBIDDEN = set(";&|<>()`$\\!*?[]{}#\n\r\t\x00")
_DQUOTE_FORBIDDEN = set("$`\\!\n\r\x00")


def lex_command(command: str) -> list[str] | None:
    """Split ``command`` into argv, or return None if it contains any shell
    construct beyond plain words with simple single/double quoting."""
    if not isinstance(command, str) or not command.strip() or len(command) > MAX_COMMAND_CHARS:
        return None
    if any(ord(ch) < 0x20 and ch != " " for ch in command):
        return None
    argv: list[str] = []
    current: list[str] = []
    in_token = False
    quote: str | None = None
    for ch in command:
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                if ch in "\n\r\x00":
                    return None
                current.append(ch)
            continue
        if quote == '"':
            if ch == '"':
                quote = None
            elif ch in _DQUOTE_FORBIDDEN:
                return None
            else:
                current.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            in_token = True
            continue
        if ch == " ":
            if in_token:
                argv.append("".join(current))
                current, in_token = [], False
            continue
        if ch in _UNQUOTED_FORBIDDEN:
            return None
        if ch == "~" and (not current or current[-1] in "=:"):
            # Tilde expansion happens only at word start or after = / : .
            return None
        current.append(ch)
        in_token = True
    if quote is not None:
        return None
    if in_token:
        argv.append("".join(current))
    if not argv or "=" in argv[0]:
        # Leading VAR=value assignments change the environment of what runs.
        return None
    return argv


# --------------------------------------------------------------------------
# Classification: what operation does a command need, independent of any
# grant. ``kind`` is one of: the OP_* names above, "gated", "forbidden",
# "unknown".
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Classification:
    kind: str
    reason: str
    argv: tuple[str, ...] = ()
    git_dir: str | None = None          # value of git -C, if any
    push_ref: str | None = None
    gh_repo: str | None = None          # value of gh -R/--repo, if any


BYPASS_FLAGS = frozenset({
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
    "--yolo", "--approve-for-me",
})
PRIVILEGE_COMMANDS = frozenset({"sudo", "su", "doas", "pkexec", "runuser", "chroot", "nsenter"})
SECRET_COMMANDS = frozenset({"printenv", "env", "set", "export", "declare"})
GATED_COMMANDS = frozenset({
    "rm", "rmdir", "dd", "mkfs", "shred", "chmod", "chown", "kill", "pkill", "killall",
    "systemctl", "service", "reboot", "shutdown", "docker", "podman", "kubectl", "helm",
    "terraform", "ansible", "ansible-playbook", "ssh", "scp", "rsync", "curl", "wget",
    "crontab", "iptables", "ufw", "mount", "umount",
})

_GIT_READ_SUBCOMMANDS = frozenset({
    "status", "log", "show", "diff", "rev-parse", "ls-files", "blame", "describe",
    "shortlog", "merge-base", "cat-file", "ls-tree", "grep", "rev-list", "name-rev",
    "show-ref", "for-each-ref", "check-ignore", "count-objects",
})
# Flags that make an otherwise read-only git command write files, read outside
# the repository, or execute configured programs.
_GIT_DENIED_FLAG_PREFIXES = (
    "--output", "--ext-diff", "--no-index", "--exec", "--upload-pack", "--receive-pack",
    "--open-files-in-pager", "--paginate", "--config-env", "--git-dir", "--work-tree",
    "--namespace", "--super-prefix", "--exec-path",
)
_GIT_BRANCH_LIST_FLAGS = frozenset({
    "-a", "-r", "-v", "-vv", "--all", "--remotes", "--list", "-l", "--show-current",
    "--no-color", "--verbose",
})
_GIT_BRANCH_FILTER_FLAGS = frozenset({"--contains", "--no-contains", "--merged", "--no-merged", "--points-at"})
_GIT_DESTRUCTIVE = {
    "reset": "--hard", "clean": None, "checkout": None, "restore": None, "rebase": None,
    "filter-branch": None, "filter-repo": None, "gc": None, "prune": None, "update-ref": None,
    "reflog": None, "stash": None, "switch": None, "merge": None, "cherry-pick": None,
    "revert": None, "am": None, "apply": None, "rm": None, "mv": None, "tag": None,
    "branch": None, "remote": None, "config": None, "worktree": None, "submodule": None,
    "fetch": None, "pull": None, "clone": None, "init": None, "notes": None, "replace": None,
    "credential": None, "send-email": None, "daemon": None, "archive": None, "bundle": None,
}

_GH_READ = {
    "pr": frozenset({"view", "list", "diff", "checks", "status"}),
    "issue": frozenset({"view", "list", "status"}),
    "run": frozenset({"view", "list"}),
}
_GH_DENIED_FLAGS = frozenset({"--web", "-w", "--browser"})
_GH_SECRET = {("auth", "token"), ("auth", "status"), ("auth", "login"), ("auth", "refresh"),
              ("auth", "setup-git"), ("secret", None), ("variable", None), ("ssh-key", None),
              ("gpg-key", None), ("config", None), ("extension", None), ("alias", None)}


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0]


def _classify_git(argv: list[str]) -> Classification:
    i = 1
    git_dir: str | None = None
    while i < len(argv) and argv[i].startswith("-"):
        token = argv[i]
        if token == "--no-pager":
            i += 1
            continue
        if token == "-C" and i + 1 < len(argv):
            if git_dir is not None:
                return Classification("unknown", "git: repeated -C", tuple(argv))
            git_dir = argv[i + 1]
            i += 2
            continue
        # -c key=value can set core.pager, core.sshCommand, alias.* ... = code execution.
        return Classification("forbidden" if token.startswith("-c") else "unknown",
                              f"git: global option {token!r} not allowed", tuple(argv))
    if i >= len(argv):
        return Classification("unknown", "git: no subcommand", tuple(argv))
    sub, rest = argv[i], argv[i + 1:]
    for token in rest:
        if token in BYPASS_FLAGS:
            return Classification("forbidden", f"bypass flag {token}", tuple(argv), git_dir)
        if any(_flag_name(token) == prefix or token.startswith(prefix + "=") for prefix in _GIT_DENIED_FLAG_PREFIXES):
            return Classification("gated", f"git {sub}: flag {_flag_name(token)} can write, execute or escape the repo", tuple(argv), git_dir)
    if sub in _GIT_READ_SUBCOMMANDS:
        if sub == "grep" and any(t == "-O" or t.startswith("-O") for t in rest):
            return Classification("gated", "git grep -O opens a pager program", tuple(argv), git_dir)
        if sub == "cat-file" and any(t in ("--batch-command",) for t in rest):
            return Classification("unknown", "git cat-file batch mode", tuple(argv), git_dir)
        return Classification(OP_REPO_READ, f"git {sub} is read-only", tuple(argv), git_dir)
    if sub == "branch":
        expect_value = False
        for token in rest:
            if expect_value:
                expect_value = False
                continue
            name = _flag_name(token)
            if name in _GIT_BRANCH_FILTER_FLAGS:
                expect_value = "=" not in token
                continue
            if token in _GIT_BRANCH_LIST_FLAGS or name == "--format" or name == "--sort":
                continue
            return Classification("gated", f"git branch {token!r} can create/delete/move branches", tuple(argv), git_dir)
        return Classification(OP_REPO_READ, "git branch listing", tuple(argv), git_dir)
    if sub == "remote" and (rest in ([], ["-v"], ["--verbose"]) or (len(rest) == 2 and rest[0] == "get-url")):
        return Classification(OP_REPO_READ, "git remote listing", tuple(argv), git_dir)
    if sub == "worktree" and rest[:1] == ["list"] and all(t in ("list", "--porcelain", "-v") for t in rest):
        return Classification(OP_REPO_READ, "git worktree list", tuple(argv), git_dir)
    if sub == "stash" and rest[:1] == ["list"] and len(rest) == 1:
        return Classification(OP_REPO_READ, "git stash list", tuple(argv), git_dir)
    if sub == "add":
        if any(_flag_name(t) in ("-f", "--force", "--chmod") for t in rest):
            return Classification("gated", "git add --force/--chmod", tuple(argv), git_dir)
        return Classification(OP_COMMIT, "git add", tuple(argv), git_dir)
    if sub == "commit":
        for token in rest:
            if _flag_name(token) in ("--no-verify", "-n", "--amend", "--allow-empty", "--no-gpg-sign", "--fixup", "--squash"):
                return Classification("gated", f"git commit {token} rewrites history or skips checks", tuple(argv), git_dir)
        return Classification(OP_COMMIT, "git commit", tuple(argv), git_dir)
    if sub == "push":
        positional = [t for t in rest if not t.startswith("-")]
        flags = [t for t in rest if t.startswith("-")]
        if any(f not in ("-u", "--set-upstream") for f in flags):
            return Classification("gated", "git push with flags other than -u (force, delete, mirror, tags ...)", tuple(argv), git_dir)
        if len(positional) != 2 or positional[0] != "origin":
            return Classification("gated", "git push must name exactly origin and one branch", tuple(argv), git_dir)
        ref = positional[1]
        if ref.startswith("HEAD:refs/heads/"):
            ref = ref[len("HEAD:refs/heads/"):]
        elif ref.startswith("HEAD:"):
            ref = ref[len("HEAD:"):]
        if ":" in ref or ref.startswith("+") or not _BRANCH_RE.match(ref):
            return Classification("gated", "git push refspec is not a plain branch", tuple(argv), git_dir)
        return Classification(OP_PUSH, "git push of one branch", tuple(argv), git_dir, push_ref=ref)
    if sub in _GIT_DESTRUCTIVE:
        return Classification("gated", f"git {sub} mutates repository state or network", tuple(argv), git_dir)
    return Classification("unknown", f"git {sub} is not on the read-only allowlist", tuple(argv), git_dir)


def _classify_gh(argv: list[str]) -> Classification:
    if len(argv) < 2:
        return Classification("unknown", "gh: no subcommand", tuple(argv))
    group = argv[1]
    verb = argv[2] if len(argv) > 2 else None
    for key in ((group, verb), (group, None)):
        if key in _GH_SECRET:
            return Classification("forbidden", f"gh {group} {verb or ''} reads or changes credentials".strip(), tuple(argv))
    if group == "api":
        return Classification("gated", "gh api allows arbitrary verbs and endpoints", tuple(argv))
    if group in _GH_READ and verb in _GH_READ[group]:
        repo: str | None = None
        rest = argv[3:]
        i = 0
        while i < len(rest):
            token = rest[i]
            name = _flag_name(token)
            if token in BYPASS_FLAGS:
                return Classification("forbidden", f"bypass flag {token}", tuple(argv))
            if name in _GH_DENIED_FLAGS:
                return Classification("unknown", f"gh {group} {verb} {name} opens a browser", tuple(argv))
            if name in ("-R", "--repo"):
                value = token.split("=", 1)[1] if "=" in token else (rest[i + 1] if i + 1 < len(rest) else "")
                if not value:
                    return Classification("unknown", "gh --repo without value", tuple(argv))
                if repo is not None and repo != value:
                    return Classification("unknown", "gh: conflicting --repo values", tuple(argv))
                repo = value
                i += 1 if "=" in token else 2
                continue
            i += 1
        return Classification(OP_GH_READ, f"gh {group} {verb} is read-only", tuple(argv), gh_repo=repo)
    if group in ("pr", "issue", "release", "repo", "workflow", "run", "label", "project", "gist", "cache", "ruleset"):
        return Classification("gated", f"gh {group} {verb or ''} is not a read".strip(), tuple(argv))
    return Classification("unknown", f"gh {group} is not on the read allowlist", tuple(argv))


def classify_command(command: str) -> Classification:
    argv = lex_command(command)
    if argv is None:
        return Classification("unknown", "command uses shell syntax outside the safe subset (chaining, substitution, redirection, globbing, expansion)")
    program = argv[0]
    base = os.path.basename(program)
    if base != program and program not in ("/usr/bin/git", "/usr/bin/gh"):
        # Only bare program names (resolved by PATH) or the system git/gh.
        return Classification("unknown", "program must be a bare name", tuple(argv))
    for token in argv:
        if token in BYPASS_FLAGS:
            return Classification("forbidden", f"bypass flag {token}", tuple(argv))
    if base in PRIVILEGE_COMMANDS:
        return Classification("forbidden", f"{base} escalates privilege", tuple(argv))
    if base in SECRET_COMMANDS:
        return Classification("forbidden", f"{base} exposes the environment (possible secrets)", tuple(argv))
    if base == "git":
        return _classify_git(argv)
    if base == "gh":
        return _classify_gh(argv)
    if base in GATED_COMMANDS:
        return Classification("gated", f"{base} is destructive, privileged or uses the network", tuple(argv))
    return Classification("unknown", f"{base} is not classified", tuple(argv))


# --------------------------------------------------------------------------
# Grants
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskGrant:
    grant_id: str
    task_id: str
    agent: str
    role: str
    repo_root: str
    git_common_dir: str
    worktree: str
    branch: str | None
    github_repo: str | None
    operations: frozenset[str]
    build_test_commands: tuple[tuple[str, ...], ...]
    granted_by: str
    write_authorized_by: str | None
    work_id: str | None
    created_at: str
    expires_at: str
    revoked_at: str | None = None
    revoked_by: str | None = None
    revision: int = 1

    def is_active(self, now: datetime | None = None) -> bool:
        current = now or _now()
        return self.revoked_at is None and current < _parse(self.expires_at)

    def public(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id, "task_id": self.task_id, "agent": self.agent, "role": self.role,
            "repo_root": self.repo_root, "worktree": self.worktree, "branch": self.branch,
            "github_repo": self.github_repo, "operations": sorted(self.operations),
            "build_test_commands": [list(c) for c in self.build_test_commands],
            "granted_by": self.granted_by, "write_authorized_by": self.write_authorized_by,
            "work_id": self.work_id, "created_at": self.created_at, "expires_at": self.expires_at,
            "revoked_at": self.revoked_at, "revoked_by": self.revoked_by, "revision": self.revision,
        }


def _row_to_grant(row: sqlite3.Row | None) -> TaskGrant | None:
    if row is None:
        return None
    return TaskGrant(
        grant_id=row["grant_id"], task_id=row["task_id"], agent=row["agent"], role=row["role"],
        repo_root=row["repo_root"], git_common_dir=row["git_common_dir"], worktree=row["worktree"],
        branch=row["branch"], github_repo=row["github_repo"],
        operations=frozenset(json.loads(row["operations"])),
        build_test_commands=tuple(tuple(c) for c in json.loads(row["build_test_commands"])),
        granted_by=row["granted_by"], write_authorized_by=row["write_authorized_by"], work_id=row["work_id"],
        created_at=row["created_at"], expires_at=row["expires_at"], revoked_at=row["revoked_at"],
        revoked_by=row["revoked_by"], revision=int(row["revision"]),
    )


GitRunner = Callable[[list[str], str], str]


def _git(args: list[str], cwd: str) -> str:
    result = subprocess.run(
        ["git", "--no-pager", *args], cwd=cwd, capture_output=True, text=True, timeout=5,
        env={**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode != 0:
        raise GrantError("GIT_FAILED", (result.stderr or "").strip()[:200])
    return result.stdout.strip()


def _github_slug(url: str) -> str | None:
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?", url.strip())
    return match.group(1).lower() if match else None


def resolve_worktree(worktree: str, *, git: GitRunner = _git) -> tuple[str, str, str]:
    """Returns (worktree_realpath, git_common_dir_realpath, repo_root_realpath).

    The worktree must be the top level of a git checkout, owned by the
    current user; symlinks are resolved so the grant pins real paths."""
    real = os.path.realpath(worktree)
    if not os.path.isdir(real):
        raise GrantError("WORKTREE_MISSING", real)
    if hasattr(os, "getuid") and os.stat(real).st_uid != os.getuid():
        raise GrantError("WORKTREE_NOT_OWNED", real)
    top = os.path.realpath(git(["rev-parse", "--show-toplevel"], real))
    if top != real:
        raise GrantError("NOT_WORKTREE_ROOT", f"{real} (toplevel {top})")
    common = git(["rev-parse", "--git-common-dir"], real)
    common_real = os.path.realpath(common if os.path.isabs(common) else os.path.join(real, common))
    if os.path.basename(common_real) != ".git":
        raise GrantError("UNSUPPORTED_GIT_LAYOUT", common_real)
    return real, common_real, os.path.dirname(common_real)


def _validate_build_test(commands: Iterable[Iterable[str]]) -> tuple[tuple[str, ...], ...]:
    """Each entry is an exact argv prefix such as ("python", "-m", "pytest").
    Broad prefixes (a bare interpreter, a shell, an env wrapper) are refused."""
    shells = {"bash", "sh", "zsh", "dash", "fish", "env", "xargs", "nohup", "timeout", "nice", "exec", "eval", "source"}
    out: list[tuple[str, ...]] = []
    for raw in commands:
        argv = tuple(raw)
        if len(argv) < 2:
            raise GrantError("BUILD_TEST_PREFIX_TOO_BROAD", " ".join(argv))
        if argv[0] in shells or argv[0] in PRIVILEGE_COMMANDS or argv[0] in GATED_COMMANDS or argv[0] in ("git", "gh"):
            raise GrantError("BUILD_TEST_PROGRAM_REFUSED", argv[0])
        if any(not _SAFE_ARG_RE.match(token) or not token for token in argv):
            raise GrantError("BUILD_TEST_UNSAFE_TOKEN", " ".join(argv))
        if argv[1] in ("-c", "-e", "--eval", "-r", "--require", "exec", "run-script", "x", "dlx", "npx"):
            raise GrantError("BUILD_TEST_PREFIX_TOO_BROAD", " ".join(argv))
        out.append(argv)
    return tuple(out)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_grants (
    grant_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    role TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    git_common_dir TEXT NOT NULL,
    worktree TEXT NOT NULL,
    branch TEXT,
    github_repo TEXT,
    operations TEXT NOT NULL,
    build_test_commands TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    write_authorized_by TEXT,
    work_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_by TEXT,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS task_grants_task ON task_grants(task_id);
CREATE TABLE IF NOT EXISTS task_grant_decisions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    grant_id TEXT,
    task_id TEXT,
    agent TEXT,
    tool TEXT NOT NULL,
    operation TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    command_sha256 TEXT,
    command_preview TEXT,
    policy_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_grant_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    event TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS consent_requests (
    request_id TEXT PRIMARY KEY,
    grant_id TEXT,
    grant_revision INTEGER,
    task_id TEXT,
    agent TEXT,
    tool TEXT NOT NULL,
    operation TEXT NOT NULL,
    command_preview TEXT,
    scope TEXT NOT NULL,
    state TEXT NOT NULL,
    inbox_ref TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resume_claims (
    receipt_id TEXT NOT NULL,
    attempt_key TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    head_sha TEXT,
    claimed_at TEXT NOT NULL,
    PRIMARY KEY (receipt_id, attempt_key)
);
"""

MIGRATIONS: list[Migration] = [Migration(1, "baseline: task grants v1", lambda connection: None)]

CONSENT_TTL = timedelta(hours=1)
RESUMABLE_RECEIPT_STATES = frozenset({"WAITING_CI", "WAITING_INPUT", "WAITING_APPROVAL", "PAUSED"})
TERMINAL_RECEIPT_STATES = frozenset({"CANCELLED", "PERSISTED", "SUCCEEDED", "FAILED", "DONE", "SESSION_DELETED"})


class TaskGrantStore:
    def __init__(self, path: str | Path | None = None, *, git: GitRunner = _git,
                 clock: Callable[[], datetime] = _now) -> None:
        self.path = Path(path) if path is not None else default_store_path()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._git = git
        self._clock = clock
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(_SCHEMA)
            apply_migrations(connection, MIGRATIONS)
        finally:
            connection.close()
        with contextlib.suppress(OSError):
            self.path.chmod(0o600)

    @contextlib.contextmanager
    def _connection(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")
        finally:
            connection.close()

    # -- grant lifecycle ---------------------------------------------------

    def issue(self, *, task_id: str, agent: str, role: str, worktree: str, operations: Iterable[str],
              granted_by: str, ttl: timedelta, branch: str | None = None, github_repo: str | None = None,
              build_test_commands: Iterable[Iterable[str]] = (), write_authorized_by: str | None = None,
              work_id: str | None = None) -> TaskGrant:
        if not _TASK_ID_RE.match(task_id or ""):
            raise GrantError("INVALID_TASK_ID", repr(task_id))
        if agent not in AGENTS:
            raise GrantError("INVALID_AGENT", repr(agent))
        if role not in ROLES:
            raise GrantError("INVALID_ROLE", repr(role))
        if not granted_by or not granted_by.strip():
            raise GrantError("GRANTOR_REQUIRED")
        ops = frozenset(operations)
        unknown = ops - ALL_OPERATIONS
        if unknown or not ops:
            raise GrantError("INVALID_OPERATIONS", ",".join(sorted(unknown)) or "empty")
        if not (MIN_TTL <= ttl <= MAX_TTL):
            raise GrantError("INVALID_TTL", f"{ttl} not within [{MIN_TTL}, {MAX_TTL}]")
        writes = ops & WRITE_OPERATIONS
        if writes:
            if role != ROLE_IMPLEMENTATION:
                raise GrantError("REVIEW_ROLE_IS_READ_ONLY", ",".join(sorted(writes)))
            if not write_authorized_by or not write_authorized_by.strip():
                raise GrantError("WRITE_REQUIRES_SEPARATE_AUTHORIZATION", ",".join(sorted(writes)))
        if (OP_COMMIT in ops or OP_PUSH in ops) and not (branch and _BRANCH_RE.match(branch)):
            raise GrantError("BRANCH_REQUIRED_FOR_COMMIT_OR_PUSH", repr(branch))
        if branch in ("main", "master", "release", "production", "prod"):
            raise GrantError("PROTECTED_BRANCH", branch)
        if OP_GH_READ in ops and not (github_repo and _REPO_SLUG_RE.match(github_repo)):
            raise GrantError("GITHUB_REPO_REQUIRED_FOR_GH_READ", repr(github_repo))
        build = _validate_build_test(build_test_commands)
        if OP_BUILD_TEST in ops and not build:
            raise GrantError("BUILD_TEST_COMMANDS_REQUIRED")
        if build and OP_BUILD_TEST not in ops:
            raise GrantError("BUILD_TEST_NOT_GRANTED")
        real, common, repo_root = resolve_worktree(worktree, git=self._git)
        if OP_GH_READ in ops:
            # gh without -R resolves the repo from origin: it must BE the granted repo.
            try:
                origin = self._git(["remote", "get-url", "origin"], real)
            except GrantError:
                raise GrantError("ORIGIN_REQUIRED_FOR_GH_READ", real) from None
            if _github_slug(origin) != github_repo.lower():
                raise GrantError("ORIGIN_IS_NOT_GRANTED_REPO", f"{origin} != {github_repo}")
        if branch and (OP_COMMIT in ops or OP_PUSH in ops):
            current = self._git(["rev-parse", "--abbrev-ref", "HEAD"], real)
            if current != branch:
                raise GrantError("WORKTREE_BRANCH_MISMATCH", f"{current} != {branch}")
        now = self._clock()
        grant = TaskGrant(
            grant_id="tg_" + secrets.token_hex(8), task_id=task_id, agent=agent, role=role,
            repo_root=repo_root, git_common_dir=common, worktree=real, branch=branch,
            github_repo=github_repo, operations=ops, build_test_commands=build, granted_by=granted_by,
            write_authorized_by=write_authorized_by if writes else None, work_id=work_id,
            created_at=_iso(now), expires_at=_iso(now + ttl),
        )
        with self._connection() as connection:
            connection.execute(
                """INSERT INTO task_grants (grant_id, task_id, agent, role, repo_root, git_common_dir,
                   worktree, branch, github_repo, operations, build_test_commands, granted_by,
                   write_authorized_by, work_id, created_at, expires_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (grant.grant_id, task_id, agent, role, repo_root, common, real, branch, github_repo,
                 json.dumps(sorted(ops)), json.dumps([list(c) for c in build]), granted_by,
                 grant.write_authorized_by, work_id, grant.created_at, grant.expires_at),
            )
            self._event(connection, grant.grant_id, "ISSUED", granted_by, grant.public())
        return grant

    def get(self, grant_id: str) -> TaskGrant | None:
        if not _GRANT_ID_RE.match(grant_id or ""):
            return None
        with self._connection() as connection:
            return _row_to_grant(connection.execute(
                "SELECT * FROM task_grants WHERE grant_id = ?", (grant_id,)).fetchone())

    def list(self, *, task_id: str | None = None) -> list[TaskGrant]:
        with self._connection() as connection:
            if task_id is None:
                rows = connection.execute("SELECT * FROM task_grants ORDER BY created_at").fetchall()
            else:
                rows = connection.execute("SELECT * FROM task_grants WHERE task_id = ? ORDER BY created_at", (task_id,)).fetchall()
        return [g for g in (_row_to_grant(r) for r in rows) if g is not None]

    def revoke(self, grant_id: str, *, revoked_by: str, reason: str = "") -> bool:
        """Idempotent. Also marks any still-pending consent request STALE so a
        late human answer cannot be mistaken for a current authorization."""
        now = _iso(self._clock())
        with self._connection() as connection:
            cursor = connection.execute(
                """UPDATE task_grants SET revoked_at = ?, revoked_by = ?, revision = revision + 1
                   WHERE grant_id = ? AND revoked_at IS NULL""", (now, revoked_by, grant_id))
            changed = cursor.rowcount > 0
            if changed:
                self._event(connection, grant_id, "REVOKED", revoked_by, {"reason": reason})
                connection.execute(
                    "UPDATE consent_requests SET state = 'STALE', updated_at = ? WHERE grant_id = ? AND state IN ('PENDING','ROUTED')",
                    (now, grant_id))
        return changed

    def events(self, grant_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute("SELECT * FROM task_grant_events WHERE grant_id = ? ORDER BY seq", (grant_id,)).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _event(connection: sqlite3.Connection, grant_id: str, event: str, actor: str, detail: Any) -> None:
        connection.execute(
            "INSERT INTO task_grant_events (at, grant_id, event, actor, detail) VALUES (?,?,?,?,?)",
            (_iso(_now()), grant_id, event, actor, json.dumps(detail, sort_keys=True, default=str)))

    # -- decisions audit ---------------------------------------------------

    def record_decision(self, decision: "Decision", *, tool: str, command: str | None,
                        grant_id: str | None, task_id: str | None, agent: str | None) -> None:
        preview = redact_text(command)[:200] if command else None
        digest = hashlib.sha256(command.encode()).hexdigest() if command else None
        with self._connection() as connection:
            connection.execute(
                """INSERT INTO task_grant_decisions (at, grant_id, task_id, agent, tool, operation,
                   decision, reason, command_sha256, command_preview, policy_version)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (_iso(self._clock()), grant_id, task_id, agent, tool, decision.operation,
                 decision.decision, decision.reason, digest, preview, POLICY_VERSION))

    def decisions(self, *, grant_id: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as connection:
            if grant_id is None:
                rows = connection.execute("SELECT * FROM task_grant_decisions ORDER BY seq").fetchall()
            else:
                rows = connection.execute("SELECT * FROM task_grant_decisions WHERE grant_id = ? ORDER BY seq", (grant_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- provider consent routing -----------------------------------------

    def record_consent_request(self, *, grant: TaskGrant | None, grant_id: str | None, task_id: str | None,
                               agent: str | None, tool: str, operation: str, command: str | None,
                               scope: dict[str, Any]) -> dict[str, Any]:
        """Idempotently records that the PROVIDER is asking a human. The key
        binds grant id + grant revision + exact tool input, so the same prompt
        is routed once, and a prompt raised under an older grant revision is a
        different (and, once the grant changes, STALE) request."""
        preview = redact_text(command)[:500] if command else None
        revision = grant.revision if grant else None
        key = json.dumps([grant_id, revision, tool, command, scope], sort_keys=True, default=str)
        request_id = "cr_" + hashlib.sha256(key.encode()).hexdigest()[:24]
        now = self._clock()
        with self._connection() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO consent_requests (request_id, grant_id, grant_revision, task_id, agent,
                   tool, operation, command_preview, scope, state, created_at, expires_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?, 'PENDING', ?,?,?)""",
                (request_id, grant_id, revision, task_id, agent, tool, operation, preview,
                 json.dumps(scope, sort_keys=True, default=str), _iso(now), _iso(now + CONSENT_TTL), _iso(now)))
            row = connection.execute("SELECT * FROM consent_requests WHERE request_id = ?", (request_id,)).fetchone()
        return dict(row)

    def consent_requests(self, *, state: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as connection:
            if state is None:
                rows = connection.execute("SELECT * FROM consent_requests ORDER BY created_at").fetchall()
            else:
                rows = connection.execute("SELECT * FROM consent_requests WHERE state = ? ORDER BY created_at", (state,)).fetchall()
        return [dict(r) for r in rows]

    def route_pending_consents(self, sink: Callable[[dict[str, Any]], str | None]) -> list[dict[str, Any]]:
        """Delivers each PENDING request to ``sink`` (the admin inbox) once.
        Expired or grant-stale requests are closed instead of delivered. The
        sink only notifies; the human answers in the provider's own UI."""
        now = self._clock()
        routed: list[dict[str, Any]] = []
        for request in self.consent_requests(state="PENDING"):
            grant = self.get(request["grant_id"]) if request["grant_id"] else None
            if now >= _parse(request["expires_at"]):
                self._set_consent_state(request["request_id"], "EXPIRED", None)
                continue
            if grant is not None and (not grant.is_active(now) or grant.revision != request["grant_revision"]):
                self._set_consent_state(request["request_id"], "STALE", None)
                continue
            payload = {**request, "scope": json.loads(request["scope"]),
                       "answer_in": "the provider's own permission dialog for this session; nothing here answers it"}
            ref = sink(payload)
            self._set_consent_state(request["request_id"], "ROUTED", ref)
            routed.append({**payload, "inbox_ref": ref, "state": "ROUTED"})
        return routed

    def _set_consent_state(self, request_id: str, state: str, ref: str | None) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE consent_requests SET state = ?, inbox_ref = COALESCE(?, inbox_ref), updated_at = ? WHERE request_id = ? AND state = 'PENDING'",
                (state, ref, _iso(self._clock()), request_id))

    # -- reconciliation / resume -------------------------------------------

    def claim_resume(self, *, grant_id: str, task_id: str, receipt_id: str, receipt_state: str,
                     expected_head_sha: str | None, attempt_key: str) -> dict[str, Any]:
        """Single-use permission to continue a paused task (e.g. CI follow-up).

        Requires: the grant is active and belongs to the task; the durable
        receipt is in a resumable (non-terminal) state; the worktree HEAD is
        exactly the SHA recorded when the task paused (otherwise the safe
        state is unknown and a human must look). ``attempt_key`` makes the
        claim idempotent: a replay returns DUPLICATE, never a second run."""
        grant = self.get(grant_id)
        if grant is None or grant.task_id != task_id:
            return {"ok": False, "code": "GRANT_NOT_FOR_TASK"}
        if not grant.is_active(self._clock()):
            return {"ok": False, "code": "GRANT_INACTIVE"}
        if receipt_state in TERMINAL_RECEIPT_STATES:
            return {"ok": False, "code": "RECEIPT_TERMINAL", "state": receipt_state}
        if receipt_state not in RESUMABLE_RECEIPT_STATES:
            return {"ok": False, "code": "RECEIPT_NOT_RESUMABLE", "state": receipt_state}
        if not expected_head_sha or not re.fullmatch(r"[0-9a-f]{40}", expected_head_sha):
            return {"ok": False, "code": "EXPECTED_HEAD_REQUIRED"}
        try:
            head = self._git(["rev-parse", "HEAD"], grant.worktree)
        except (GrantError, OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "code": "SAFE_STATE_UNKNOWN", "detail": str(exc)[:200]}
        if head != expected_head_sha:
            return {"ok": False, "code": "HEAD_MOVED", "expected": expected_head_sha, "observed": head}
        with self._connection() as connection:
            prior = connection.execute(
                "SELECT * FROM resume_claims WHERE receipt_id = ?", (receipt_id,)).fetchall()
            if any(row["attempt_key"] == attempt_key for row in prior):
                return {"ok": False, "code": "DUPLICATE", "receipt_id": receipt_id}
            if any(row["head_sha"] == head for row in prior):
                # Same receipt already resumed at this exact HEAD under another
                # key: resuming again would re-run the same work.
                return {"ok": False, "code": "ALREADY_RESUMED_AT_HEAD", "receipt_id": receipt_id}
            connection.execute(
                "INSERT INTO resume_claims (receipt_id, attempt_key, grant_id, head_sha, claimed_at) VALUES (?,?,?,?,?)",
                (receipt_id, attempt_key, grant_id, head, _iso(self._clock())))
            self._event(connection, grant_id, "RESUME_CLAIMED", "runtime",
                        {"receipt_id": receipt_id, "attempt_key": attempt_key, "head": head})
        return {"ok": True, "code": "CLAIMED", "receipt_id": receipt_id, "head": head}


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Decision:
    decision: str
    reason: str
    operation: str = "unknown"
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CallContext:
    grant_id: str | None
    task_id: str | None
    agent: str | None
    cwd: str | None
    tool_name: str
    tool_input: dict[str, Any]


_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_SELF_WIDENING_PARTS = (".claude", ".codex", ".git")
_SENSITIVE_EDIT_PREFIXES = (".github/workflows/", ".github/actions/", "deploy/", ".woodpecker", ".gitlab-ci")


def _inside(path: str, root: str) -> bool:
    real = os.path.realpath(path)
    return real == root or real.startswith(root.rstrip(os.sep) + os.sep)


def evaluate(store: TaskGrantStore, ctx: CallContext, *, now: datetime | None = None) -> Decision:
    """Pure policy decision for one tool call. Never raises for bad input."""
    current = now or store._clock()
    command = ctx.tool_input.get("command") if isinstance(ctx.tool_input, dict) else None

    if ctx.tool_name == "Bash":
        if not isinstance(command, str):
            return Decision(NONE, "no command")
        cls = classify_command(command)
        # Hard floor first: forbidden is denied with or without a grant.
        if cls.kind == "forbidden":
            return Decision(DENY, cls.reason, "forbidden")
        if cls.kind == "gated":
            return Decision(ASK, f"gated operation needs explicit human approval: {cls.reason}", "gated")
    elif ctx.tool_name in _EDIT_TOOLS:
        cls = None
        path = ctx.tool_input.get("file_path") or ctx.tool_input.get("notebook_path") if isinstance(ctx.tool_input, dict) else None
        if isinstance(path, str) and any(part in _SELF_WIDENING_PARTS for part in Path(path).parts):
            return Decision(DENY, "editing agent settings, hooks or git internals would widen permissions", "forbidden")
    else:
        return Decision(NONE, f"tool {ctx.tool_name} not governed by task grants")

    if not ctx.grant_id:
        return Decision(NONE, "no task grant bound to this session")
    grant = store.get(ctx.grant_id)
    if grant is None:
        return Decision(NONE, "unknown grant")
    if grant.revoked_at is not None:
        return Decision(NONE, "grant revoked")
    if current >= _parse(grant.expires_at):
        return Decision(NONE, "grant expired")
    if ctx.task_id != grant.task_id:
        return Decision(NONE, "task does not match grant")
    if ctx.agent != grant.agent:
        return Decision(NONE, "agent does not match grant")
    if not ctx.cwd or not _inside(ctx.cwd, grant.worktree):
        return Decision(NONE, "session cwd is outside the granted worktree")

    if cls is None:  # edit tool
        if OP_EDIT not in grant.operations:
            return Decision(NONE, "edit not granted", OP_EDIT)
        if not isinstance(path, str):
            return Decision(NONE, "edit without a path", OP_EDIT)
        absolute = path if os.path.isabs(path) else os.path.join(ctx.cwd, path)
        if not _inside(absolute, grant.worktree):
            return Decision(NONE, "edit target outside the granted worktree", OP_EDIT)
        relative = os.path.relpath(os.path.realpath(absolute), grant.worktree)
        if relative.startswith(_SENSITIVE_EDIT_PREFIXES):
            return Decision(ASK, f"edit to CI/deploy configuration {relative} needs explicit approval", "gated")
        return Decision(ALLOW, "edit inside granted worktree", OP_EDIT)

    if cls.kind == "unknown":
        # Build/test: exact argv-prefix match against the grant's own list.
        if OP_BUILD_TEST in grant.operations and cls.argv:
            for prefix in grant.build_test_commands:
                if tuple(cls.argv[:len(prefix)]) == prefix:
                    if any(t in BYPASS_FLAGS for t in cls.argv):
                        return Decision(DENY, "bypass flag", "forbidden")
                    return Decision(ALLOW, f"granted build/test command {' '.join(prefix)}", OP_BUILD_TEST)
        return Decision(NONE, cls.reason)

    op = cls.kind
    if op not in grant.operations:
        return Decision(NONE, f"{op} not granted", op)
    if op in (OP_REPO_READ, OP_COMMIT, OP_PUSH) and cls.git_dir is not None:
        target = cls.git_dir if os.path.isabs(cls.git_dir) else os.path.join(ctx.cwd, cls.git_dir)
        if not _inside(target, grant.worktree):
            return Decision(NONE, "git -C points outside the granted worktree", op)
    if op == OP_GH_READ:
        if cls.gh_repo is not None and cls.gh_repo.lower() != (grant.github_repo or "").lower():
            return Decision(NONE, f"gh --repo {cls.gh_repo} is not the granted repository", op)
        return Decision(ALLOW, f"granted gh read on {grant.github_repo}", op)
    if op in (OP_COMMIT, OP_PUSH):
        try:
            head_branch = store._git(["rev-parse", "--abbrev-ref", "HEAD"], grant.worktree)
        except (GrantError, OSError, subprocess.SubprocessError):
            return Decision(NONE, "cannot confirm current branch", op)
        if head_branch != grant.branch:
            return Decision(NONE, f"worktree is on {head_branch}, grant is for {grant.branch}", op)
        if op == OP_PUSH and cls.push_ref != grant.branch:
            return Decision(ASK, f"push of {cls.push_ref} is outside the granted branch {grant.branch}", "gated")
    return Decision(ALLOW, f"granted {op}", op)


# --------------------------------------------------------------------------
# Provider settings (Claude Code). Adds hooks; never removes provider rules,
# never enables a bypass mode, never turns the sandbox off.
# --------------------------------------------------------------------------

# Static floor that holds even if the hook is not running. Only things that
# are FORBIDDEN by policy belong here; destructive-but-legitimate operations
# (force push, reset --hard, merge ...) stay GATED, i.e. go to a human through
# the provider's own prompt, which also routes them to the admin inbox.
DENY_FLOOR = [
    "Bash(sudo:*)", "Bash(su:*)", "Bash(doas:*)", "Bash(pkexec:*)",
    "Bash(gh auth token:*)", "Bash(printenv:*)",
    "Edit(.claude/**)", "Write(.claude/**)", "Edit(.codex/**)", "Write(.codex/**)",
    "Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.config/gh/**)", "Read(**/.env)",
]


def claude_settings(grant: TaskGrant, *, python: str, db_path: str) -> dict[str, Any]:
    hook = [python, "-m", "terminal_mcp.task_grant_hook", "--db", db_path, "--grant", grant.grant_id,
            "--task", grant.task_id, "--agent", grant.agent]
    for token in hook:
        if not _SAFE_ARG_RE.match(token):
            raise GrantError("UNSAFE_HOOK_ARGUMENT", token)
    command = " ".join(hook)
    settings: dict[str, Any] = {
        "permissions": {"deny": list(DENY_FLOOR)},
        "hooks": {
            "PreToolUse": [{"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit",
                            "hooks": [{"type": "command", "command": command + " pretooluse", "timeout": 10}]}],
            "PermissionRequest": [{"matcher": "*",
                                   "hooks": [{"type": "command", "command": command + " permission-request", "timeout": 10}]}],
        },
    }
    if OP_BUILD_TEST in grant.operations:
        # Build/test runs inside the provider sandbox. autoAllowBashIfSandboxed
        # stays OFF: the sandbox must not become a blanket allow beyond the grant.
        settings["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": False}
    return settings


# --------------------------------------------------------------------------
# Admin inbox: provider consent requests go to the existing owner-approval
# store (work_store.work_approvals via WorkService.request_approval), which
# the Dot attention pilot (#162) already reads. This is a NOTIFICATION; the
# approval itself is given in the provider's own dialog.
# --------------------------------------------------------------------------

CONSENT_APPROVAL_KIND = "provider_consent"


def work_approval_sink(work_service: Any, work_id: str) -> Callable[[dict[str, Any]], str | None]:
    def sink(request: dict[str, Any]) -> str | None:
        scope = request.get("scope") or {}
        summary = (f"Provider consent requested: {request.get('agent')} {request.get('tool')} "
                   f"[{request.get('operation')}] {request.get('command_preview') or scope.get('file_path') or ''}")[:300]
        detail = json.dumps({
            "request_id": request.get("request_id"), "grant_id": request.get("grant_id"),
            "grant_revision": request.get("grant_revision"), "task_id": request.get("task_id"),
            "operation": request.get("operation"), "command": request.get("command_preview"),
            "scope": scope, "expires_at": request.get("expires_at"),
            "how_to_answer": request.get("answer_in"), "policy_version": POLICY_VERSION,
        }, sort_keys=True)
        result = work_service.request_approval(
            work_id, kind=CONSENT_APPROVAL_KIND, summary=summary, requested_by="task_grants",
            work_task_id=request.get("task_id"), detail=detail)
        if not isinstance(result, dict) or result.get("error"):
            raise GrantError("INBOX_REFUSED", str(result)[:200])
        approval = result.get("approval") if isinstance(result.get("approval"), dict) else result
        return approval.get("approval_id") or approval.get("id")
    return sink
