"""Read-only CI result checker for `TMCP-WAITING ... ci:<owner>/<repo>@<sha>`.

Answers one question for the autonomy engine: what is the CI state of this
commit? "PENDING" | "DONE" | "FAILED" | "CANCELLED", or "" when it cannot be
known (the engine treats "" as UNVERIFIED: never cleared, bounded by max=).

Safety properties (fail closed, no privilege use beyond reading):
* only repositories on an explicit allowlist are ever queried
  (TERMINAL_MCP_CI_REPOS="owner/repo,owner/repo"); empty allowlist -> off;
* repo and sha are validated before any process is spawned; argv is a list
  (no shell), and the only verb is `gh api` with GET;
* bounded: per-call timeout and a TTL cache per (repo, sha), so a long
  wait costs two small requests a minute, not one per tick;
* any error, truncation or unexpected shape is "" -- never DONE.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import OrderedDict
from typing import Any, Callable

_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")

#: check-run conclusions that mean the commit failed CI
_FAIL = {"failure", "timed_out", "startup_failure", "action_required"}
_OK = {"success", "neutral", "skipped"}
FINAL = {"DONE", "FAILED", "CANCELLED"}

CI_TTL_SECONDS = 60.0
CI_TIMEOUT_SECONDS = 15.0
_CACHE_MAX = 256


def parse_allowlist(value: str | None) -> frozenset[str]:
    repos = {part.strip().lower() for part in str(value or "").split(",") if part.strip()}
    return frozenset(repo for repo in repos if _REPO.match(repo))


def summarize(check_runs: dict[str, Any] | None, status: dict[str, Any] | None) -> str:
    """Pure: GitHub check-runs + combined-status payloads -> CI state."""
    if not isinstance(check_runs, dict) or not isinstance(status, dict):
        return ""
    runs = check_runs.get("check_runs")
    statuses = status.get("statuses")
    if not isinstance(runs, list) or not isinstance(statuses, list):
        return ""
    total = check_runs.get("total_count")
    complete_listing = isinstance(total, int) and total == len(runs)
    pending = False
    cancelled = False
    for run in runs:
        if not isinstance(run, dict):
            return ""
        if run.get("status") != "completed":
            pending = True
            continue
        conclusion = str(run.get("conclusion") or "")
        if conclusion in _FAIL:
            return "FAILED"                     # one failure decides, even if truncated
        if conclusion == "cancelled":
            cancelled = True
        elif conclusion not in _OK:
            return ""                           # unknown conclusion: never DONE
    for item in statuses:
        if not isinstance(item, dict):
            return ""
        state = str(item.get("state") or "")
        if state in {"failure", "error"}:
            return "FAILED"
        if state == "pending":
            pending = True
        elif state != "success":
            return ""
    status_total = status.get("total_count")
    if statuses or status_total != 0:
        # Legacy statuses: the listing must be complete, and GitHub's own
        # combined state must agree (it covers statuses beyond the page).
        # Only a verified total of 0 skips this (GitHub then says 'pending').
        combined = str(status.get("state") or "")
        if combined in {"failure", "error"}:
            return "FAILED"                     # a failure decides, even if truncated
        if not isinstance(status_total, int) or status_total != len(statuses):
            return ""
        if combined == "pending":
            pending = True
        elif combined != "success":
            return ""
    if not complete_listing:
        return ""                               # more runs than listed: unknown
    if pending or (not runs and not statuses):
        return "PENDING"                        # nothing reported yet counts as pending
    if cancelled:
        return "CANCELLED"
    return "DONE"


class GhCiResolver:
    """Callable(repo, sha) -> CI state, through the host's authenticated `gh`."""

    def __init__(self, allowed: frozenset[str], *,
                 runner: Callable[..., Any] = subprocess.run,
                 clock: Callable[[], float] = time.time,
                 ttl: float = CI_TTL_SECONDS, timeout: float = CI_TIMEOUT_SECONDS,
                 gh: str = "gh") -> None:
        self.allowed = frozenset(allowed)
        self._run, self._clock, self._ttl, self._timeout, self._gh = runner, clock, ttl, timeout, gh
        self._cache: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
        self.requests = 0

    def __call__(self, repo: str, sha: str) -> str:
        repo, sha = str(repo or "").strip().lower(), str(sha or "").strip().lower()
        if not _REPO.match(repo) or not _SHA.match(sha) or repo not in self.allowed:
            return ""
        key = (repo, sha)
        now = self._clock()
        hit = self._cache.get(key)
        # Every answer, final or not, is reused for the TTL only: a re-run
        # can turn DONE into FAILED and must be seen (independent review 11).
        if hit is not None and now - hit[0] < self._ttl:
            self._cache.move_to_end(key)
            return hit[1]
        state = summarize(self._get(f"repos/{repo}/commits/{sha}/check-runs?per_page=100"),
                          self._get(f"repos/{repo}/commits/{sha}/status?per_page=100"))
        if state:
            self._cache[key] = (now, state)
            self._cache.move_to_end(key)
            while len(self._cache) > _CACHE_MAX:
                self._cache.popitem(last=False)
        return state

    def _get(self, path: str) -> dict[str, Any] | None:
        self.requests += 1
        try:
            done = self._run([self._gh, "api", "--method", "GET", path],
                             capture_output=True, text=True, timeout=self._timeout,
                             check=False, stdin=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001 -- missing gh, timeout: unknown
            return None
        if getattr(done, "returncode", 1) != 0:
            return None
        try:
            payload = json.loads(done.stdout or "")
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None


def make_ci_resolver(env: dict) -> GhCiResolver | None:
    allowed = parse_allowlist(env.get("TERMINAL_MCP_CI_REPOS"))
    return GhCiResolver(allowed) if allowed else None
