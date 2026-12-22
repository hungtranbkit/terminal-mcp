"""Pre-launch workspace trust for owner-designated project roots (opt-in).

Owner requirement (2026-12-22): no repeated "Trust this folder?" prompts for
folders the owner already approved -- without blanket trust and without
turning any global security setting off.

What this does, ONLY with TERMINAL_MCP_WORKSPACE_TRUST=1:

1. The cwd is resolved and validated by the EXISTING launch policy
   (agent_launch_policy.validate_project_directory): realpath containment
   in allowed_cwd_roots after symlink resolution, ownership by this user of
   both the directory and the git common dir, a real git project whose
   canonical root (main checkout of a worktree) is one of the designated
   trusted_project_roots. Designation reuses fleet_readiness'
   trusted_project_roots, plus TERMINAL_MCP_TRUSTED_PROJECT_ROOTS
   (os.pathsep-separated). Nothing else is ever trusted: not $HOME, not
   /, not /tmp, not a non-git folder, not a root that is world-writable.
2. Only then the agent's OWN supported per-path trust entry is written,
   for that exact path:
   * claude: ``projects[<cwd>].hasTrustDialogAccepted = true`` in
     ~/.claude.json (the CLI's own record of an accepted trust dialog);
   * codex: ``[projects."<path>"] trust_level = "trusted"`` in
     ~/.codex/config.toml for the worktree toplevel (Codex resolves trust
     per project root).
   An explicit ``trust_level = "untrusted"`` is the owner's choice and is
   never overwritten (BLOCKED). Writes are atomic (temp + fsync + rename),
   abort if the file changed under us, keep the file mode, and are skipped
   entirely when the entry already says trusted (no churn).
3. The result is a READY preflight receipt: READY (already trusted or just
   applied), NOT_DESIGNATED (ordinary path: the CLI shows its own prompt,
   which TMCP still surfaces as a blocker and never answers), or BLOCKED.

Runtime answering of a trust prompt stays FORBIDDEN (autonomy
FORBIDDEN_ACTIONS 'trust_folder'): this module acts only before launch,
on a validated path, through configuration the CLI itself documents.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from .agent_launch_policy import LaunchPolicyError, validate_project_directory

FLAG_ENV = "TERMINAL_MCP_WORKSPACE_TRUST"
ROOTS_ENV = "TERMINAL_MCP_TRUSTED_PROJECT_ROOTS"
AGENTS = ("claude", "codex")

READY, NOT_DESIGNATED, BLOCKED, OFF = "READY", "NOT_DESIGNATED", "BLOCKED", "OFF"

#: Never trusted, whatever a designation says.
_NEVER = ("/", "/tmp", "/var/tmp", "/dev/shm", "/home", "/root", "/etc", "/usr")


def enabled(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(FLAG_ENV, "")).strip() == "1"


def designated_roots(config: Any, env: dict | None = None) -> tuple[str, ...]:
    env = os.environ if env is None else env
    roots: list[str] = []
    fleet = getattr(getattr(config, "session_lifecycle", None), "fleet_readiness", None) or {}
    if isinstance(fleet, dict):
        roots += [str(r) for r in fleet.get("trusted_project_roots", ()) or ()]
    roots += [r for r in str(env.get(ROOTS_ENV, "")).split(os.pathsep) if r.strip()]
    out: list[str] = []
    for root in roots:
        path = Path(root).expanduser()
        if not path.is_absolute():
            continue
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if str(resolved) in _NEVER or resolved == Path.home().resolve():
            continue
        if str(resolved) not in out:
            out.append(str(resolved))
    return tuple(out)


def _world_writable(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & stat.S_IWOTH)
    except OSError:
        return True


def _safe_path_text(path: Path) -> bool:
    text = str(path)
    return text.isprintable() and '"' not in text and "\\" not in text and "\n" not in text


def preflight(agent_type: str, cwd: str | os.PathLike[str], config: Any, *,
              env: dict | None = None, home: Path | None = None, apply: bool = True) -> dict[str, Any]:
    """READY preflight for one agent launch. Never raises."""
    env = os.environ if env is None else env
    if not enabled(env):
        return {"state": OFF}
    if agent_type not in AGENTS:
        return {"state": NOT_DESIGNATED, "code": "AGENT_HAS_NO_TRUST_PROMPT"}
    roots = designated_roots(config, env)
    if not roots:
        return {"state": NOT_DESIGNATED, "code": "NO_DESIGNATED_ROOTS"}
    allowed = tuple(getattr(getattr(config, "session_lifecycle", None), "allowed_cwd_roots", ()) or ())
    try:
        project = validate_project_directory(cwd, allowed_roots=allowed, trusted_project_roots=roots)
    except LaunchPolicyError as exc:
        # Not designated or not valid: the ordinary path (the CLI asks).
        return {"state": NOT_DESIGNATED, "code": exc.code}
    for path in {project.path, project.repo_root, project.canonical_repo_root}:
        if _world_writable(path):
            return {"state": BLOCKED, "code": "WORLD_WRITABLE_PROJECT", "path": str(path)}
        if not _safe_path_text(path):
            return {"state": BLOCKED, "code": "UNSAFE_PATH_TEXT"}
    home = Path(home) if home is not None else Path.home()
    target = project.path if agent_type == "claude" else project.repo_root
    try:
        if agent_type == "claude":
            result = _claude(home / ".claude.json", target, apply)
        else:
            result = _codex(home / ".codex" / "config.toml", target, apply)
    except Exception as exc:  # noqa: BLE001 -- never break a launch on this
        return {"state": BLOCKED, "code": "TRUST_WRITE_FAILED", "detail": type(exc).__name__}
    return {**result, "agent": agent_type, "path": str(target),
            "canonical_root": str(project.canonical_repo_root)}


# -- agent-specific writers ---------------------------------------------------

def _atomic_replace(path: Path, text: str, before: os.stat_result | None) -> None:
    mode = stat.S_IMODE(before.st_mode) if before is not None else 0o600
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.tmcp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        now = os.stat(path) if path.exists() else None
        if (before is None) != (now is None) or (
                before is not None and (now.st_mtime_ns, now.st_size) != (before.st_mtime_ns, before.st_size)):
            raise RuntimeError("CONCURRENT_CHANGE")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _claude(config_path: Path, target: Path, apply: bool) -> dict[str, Any]:
    for attempt in range(3):
        before = os.stat(config_path) if config_path.exists() else None
        if before is not None and (config_path.is_symlink() or before.st_uid != os.getuid()):
            return {"state": BLOCKED, "code": "AGENT_CONFIG_NOT_OWNED"}
        data = json.loads(config_path.read_text(encoding="utf-8")) if before is not None else {}
        if not isinstance(data, dict):
            return {"state": BLOCKED, "code": "AGENT_CONFIG_UNREADABLE"}
        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            return {"state": BLOCKED, "code": "AGENT_CONFIG_UNREADABLE"}
        entry = projects.get(str(target))
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return {"state": READY, "code": "ALREADY_TRUSTED", "applied": False}
        if not apply:
            return {"state": BLOCKED, "code": "TRUST_NOT_APPLIED"}
        entry = dict(entry) if isinstance(entry, dict) else {}
        entry["hasTrustDialogAccepted"] = True
        projects[str(target)] = entry
        try:
            _atomic_replace(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", before)
        except RuntimeError:
            continue                                   # the CLI wrote meanwhile: re-read, retry
        return {"state": READY, "code": "TRUST_APPLIED", "applied": True}
    return {"state": BLOCKED, "code": "AGENT_CONFIG_BUSY"}


def _toml_projects(text: str) -> dict[str, Any]:
    import tomllib
    data = tomllib.loads(text) if text.strip() else {}
    projects = data.get("projects", {})
    return projects if isinstance(projects, dict) else {}


def _codex(config_path: Path, target: Path, apply: bool) -> dict[str, Any]:
    for attempt in range(3):
        before = os.stat(config_path) if config_path.exists() else None
        if before is not None and (config_path.is_symlink() or before.st_uid != os.getuid()):
            return {"state": BLOCKED, "code": "AGENT_CONFIG_NOT_OWNED"}
        text = config_path.read_text(encoding="utf-8") if before is not None else ""
        try:
            projects = _toml_projects(text)
        except Exception:  # noqa: BLE001 -- never rewrite a file we cannot parse
            return {"state": BLOCKED, "code": "AGENT_CONFIG_UNREADABLE"}
        entry = projects.get(str(target))
        if isinstance(entry, dict):
            level = entry.get("trust_level")
            if level == "trusted":
                return {"state": READY, "code": "ALREADY_TRUSTED", "applied": False}
            # An explicit choice (untrusted, or anything else) is the owner's.
            return {"state": BLOCKED, "code": "OWNER_SET_TRUST_LEVEL", "trust_level": str(level)}
        if not apply:
            return {"state": BLOCKED, "code": "TRUST_NOT_APPLIED"}
        block = f'\n[projects."{target}"]\ntrust_level = "trusted"\n'
        new_text = (text if text.endswith("\n") or not text else text + "\n") + block
        if _toml_projects(new_text).get(str(target), {}).get("trust_level") != "trusted":
            return {"state": BLOCKED, "code": "AGENT_CONFIG_UNREADABLE"}
        config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _atomic_replace(config_path, new_text, before)
        except RuntimeError:
            continue
        return {"state": READY, "code": "TRUST_APPLIED", "applied": True}
    return {"state": BLOCKED, "code": "AGENT_CONFIG_BUSY"}
