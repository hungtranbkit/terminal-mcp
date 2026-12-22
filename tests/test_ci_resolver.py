"""CI result checker (autonomy VNext deployment): read-only, allowlisted, fail closed."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from terminal_mcp import ci_resolver as C

REPO, SHA = "hungtranbkit/terminal-mcp", "e436cf0"


def runs(*items, total=None):
    items = [dict(status=s, conclusion=c) for s, c in items]
    return {"total_count": len(items) if total is None else total, "check_runs": items}


def status(*states, total=None, combined=None):
    if combined is None:
        combined = ("failure" if {"failure", "error"} & set(states) else
                    "pending" if not states or "pending" in states else
                    "success" if all(s == "success" for s in states) else "x")
    return {"state": combined, "total_count": len(states) if total is None else total,
            "statuses": [{"state": s} for s in states]}


@pytest.mark.parametrize("check_runs, combined, want", [
    (runs(("completed", "success"), ("completed", "skipped")), status(), "DONE"),
    (runs(("completed", "success")), status("success"), "DONE"),
    (runs(("completed", "success"), ("in_progress", None)), status(), "PENDING"),
    (runs(), status(), "PENDING"),                                   # nothing reported yet
    (runs(), status("pending"), "PENDING"),
    (runs(("completed", "failure"), ("in_progress", None)), status(), "FAILED"),
    (runs(("completed", "timed_out")), status(), "FAILED"),
    (runs(("completed", "success")), status("error"), "FAILED"),
    (runs(("completed", "cancelled"), ("completed", "success")), status(), "CANCELLED"),
    (runs(("completed", "success"), total=150), status(), ""),       # truncated: unknown
    (runs(("completed", "failure"), total=150), status(), "FAILED"),  # a failure still decides
    (runs(("completed", "stale")), status(), ""),                     # unknown conclusion
    (runs(("completed", "success")), status("weird"), ""),
    (None, status(), ""), ({"check_runs": "x"}, status(), ""), (runs(), None, ""),
])
def test_summarize_never_reports_done_without_complete_success(check_runs, combined, want):
    assert C.summarize(check_runs, combined) == want


class Runner:
    def __init__(self, check_runs=None, combined=None, rc=0, raises=None):
        self.calls, self.check_runs, self.combined, self.rc, self.raises = [], check_runs, combined, rc, raises

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.raises:
            raise self.raises
        body = self.check_runs if "check-runs" in argv[-1] else self.combined
        return SimpleNamespace(returncode=self.rc, stdout=json.dumps(body))


def resolver(runner, clock=None, allowed=(REPO,)):
    return C.GhCiResolver(frozenset(allowed), runner=runner, clock=clock or (lambda: 0.0))


def test_only_get_requests_with_list_argv_no_shell_and_closed_stdin():
    r = Runner(runs(("completed", "success")), status())
    assert resolver(r)(REPO, SHA) == "DONE"
    for argv, kwargs in r.calls:
        assert argv[:4] == ["gh", "api", "--method", "GET"]
        assert argv[4].startswith(f"repos/{REPO}/commits/{SHA}/")
        assert "shell" not in kwargs and kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] == C.CI_TIMEOUT_SECONDS


@pytest.mark.parametrize("repo, sha", [
    ("other/repo", SHA),                         # not allowlisted
    (REPO, "HEAD"), (REPO, "e436cf0; rm -rf /"), (REPO, "../../x"), (REPO, "abc"),
    ("hungtranbkit/terminal-mcp/../x", SHA), ("a b/c", SHA), ("", SHA), (REPO, ""),
])
def test_unlisted_repo_or_malformed_input_spawns_nothing(repo, sha):
    r = Runner(runs(("completed", "success")), status())
    assert resolver(r)(repo, sha) == "" and r.calls == []


def test_allowlist_parsing_drops_garbage_and_empty_means_off():
    assert C.parse_allowlist(" A/b , bad, c/d;rm ,") == frozenset({"a/b"})
    assert C.make_ci_resolver({}) is None
    assert C.make_ci_resolver({"TERMINAL_MCP_CI_REPOS": "bad"}) is None
    assert C.make_ci_resolver({"TERMINAL_MCP_CI_REPOS": REPO}).allowed == frozenset({REPO})


@pytest.mark.parametrize("runner", [Runner(rc=1), Runner(raises=subprocess.TimeoutExpired("gh", 15)),
                                    Runner(raises=FileNotFoundError("gh"))])
def test_errors_are_unknown_never_done(runner):
    assert resolver(runner)(REPO, SHA) == ""


def test_bad_json_is_unknown():
    def runner(argv, **kwargs):
        return SimpleNamespace(returncode=0, stdout="<html>")
    assert resolver(runner)(REPO, SHA) == ""


def test_answers_are_cached_for_the_ttl_only():
    now = [0.0]
    r = Runner(runs(("in_progress", None)), status())
    res = resolver(r, clock=lambda: now[0])
    assert res(REPO, SHA) == "PENDING"
    first = len(r.calls)
    assert first == 2                                  # check-runs + combined status
    for t in (10, 30, 59):
        now[0] = t
        assert res(REPO, SHA) == "PENDING"
    assert len(r.calls) == first                       # within TTL: no request
    now[0] = 61
    r.check_runs = runs(("completed", "success"))
    assert res(REPO, SHA) == "DONE"
    done_calls = len(r.calls)
    now[0] = 100
    assert res(REPO, SHA) == "DONE" and len(r.calls) == done_calls        # within TTL
    r.check_runs = runs(("completed", "failure"))                         # re-run failed
    now[0] = 200
    assert res(REPO, SHA) == "FAILED"


def test_unknown_results_are_not_cached():
    r = Runner(rc=1)
    res = resolver(r)
    res(REPO, SHA); res(REPO, SHA)
    assert len(r.calls) == 4


# -- through the real supervisor (autonomy engine wired with the resolver) -------

def test_ci_wait_resolves_through_the_real_resolver_and_resumes_once(tmp_path):
    from tests.test_autonomy_vnext import World, _start
    r = Runner(runs(("in_progress", None)), status())
    w = World(tmp_path, ci=C.GhCiResolver(frozenset({REPO}), runner=r, clock=lambda: w.clock.now))
    holder = {}
    w.pane.script = lambda n, text: (f"TMCP-WAITING:{holder['tid']} ci:{REPO}@{SHA}" if n == 1 else "working")
    holder["tid"] = tid = _start(w)
    w.run(10)
    assert w.task(tid)["state"] == "WAITING_DEPENDENCY"
    w.run_for(30 * 60, step=3)                         # 600 ticks
    requests_while_pending = len(r.calls)
    assert requests_while_pending <= 2 * (30 * 60 / C.CI_TTL_SECONDS + 1)
    sent = len(w.pane.sent)
    r.check_runs = runs(("completed", "success"))
    w.run_for(180, step=3)
    resumes = [x for x, _ in w.pane.sent[sent:] if ", resume " in x]
    assert len(resumes) == 1 and "DONE" in resumes[0]


def test_ci_wait_on_an_unlisted_repo_never_clears(tmp_path):
    from tests.test_autonomy_vnext import World, _start
    r = Runner(runs(("completed", "success")), status())
    w = World(tmp_path, ci=C.GhCiResolver(frozenset({REPO}), runner=r, clock=lambda: w.clock.now))
    holder = {}
    w.pane.script = lambda n, text: (f"TMCP-WAITING:{holder['tid']} ci:evil/repo@{SHA} max=30"
                                     if n == 1 else "working")
    holder["tid"] = tid = _start(w)
    w.run(10)
    w.run_for(20 * 60, step=60)
    assert r.calls == []
    assert not [x for x, _ in w.pane.sent if "DONE" in x and ", resume " in x]



# -- independent review 11 regressions ----------------------------------------------

def test_r11_truncated_statuses_or_failed_combined_state_is_never_done():
    page = ["success"] * 100
    assert C.summarize(runs(("completed", "success")), status(*page, total=101, combined="failure")) == "FAILED"
    assert C.summarize(runs(("completed", "success")), status(*page, total=101, combined="success")) == ""
    assert C.summarize(runs(("completed", "success")), status("success", combined="pending")) == "PENDING"
    # No legacy statuses at all: GitHub reports 'pending' -- ignored (live shape).
    assert C.summarize(runs(("completed", "success")), {"state": "pending", "total_count": 0,
                                                         "statuses": []}) == "DONE"


def test_r12_empty_status_page_with_a_nonzero_total_is_never_done():
    bad = {"statuses": [], "total_count": 1, "state": "failure"}
    assert C.summarize(runs(("completed", "success")), bad) == "FAILED"
    assert C.summarize(runs(("completed", "success")), {"statuses": [], "total_count": 1,
                                                         "state": "success"}) == ""
    assert C.summarize(runs(("completed", "success")), {"statuses": [], "state": "pending"}) == ""
