"""Terminal MCP – SpecGuard V1, formerly Spec & Task Steward (docs/SPECGUARD.md): deterministic, isolated
fixtures only -- fake clock, fake gh, temporary sqlite stores and a
temporary repo holding a manifest, a spec and a ProjectFlow module map."""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from terminal_mcp import spec_steward as S
from terminal_mcp.config import _load_spec_steward_config, _specguard_section
from terminal_mcp.direct_task import DirectTaskStore, DirectTaskSupervisor
from terminal_mcp.muse_queue import MuseTaskStore

REPO = "acme/widget"
#: Linear-time checks: the quadratic versions take > 40 s on these inputs, so a
#: generous bound proves linearity without flaking on a loaded CI runner.
LINEAR_BUDGET_S = 5
SPEC = """# Living spec

| Feature | Status |
|---|---|
| WGT-F001 Auto reply in groups | VERIFIED |
| WGT-F002 Route picker | PLANNED |
| WGT-F003 Forward albums | IMPLEMENTED_NOT_LIVE_VERIFIED |
"""


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeGh:
    """PR facts keyed by number; `offline` makes every call fail."""

    def __init__(self) -> None:
        self.prs: dict[int, dict] = {}
        self.offline = False
        self.calls = 0

    def __call__(self, repo: str, number: int):
        self.calls += 1
        if self.offline:
            raise OSError("network unreachable")
        return self.prs.get(number)


def make_repo(tmp_path, spec: str = SPEC):
    root = tmp_path / "widget"
    (root / ".projectflow/knowledge").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "docs/REQUIREMENTS.md").write_text(spec, encoding="utf-8")
    (root / ".projectflow/knowledge/KNOWLEDGE_STATE.json").write_text(json.dumps({"modules": {
        "autobot": {"paths": ["app/autobot"]}, "routes": {"paths": ["app/routes"]},
        "forward": {"paths": ["app/forward"]}}}))
    (root / ".projectflow/traceability.json").write_text(json.dumps({
        "schema": S.MANIFEST_SCHEMA, "repo": REPO, "feature_prefix": "WGT-F",
        "spec": "docs/REQUIREMENTS.md", "changelog": "CHANGELOG.md",
        "knowledge": ".projectflow/knowledge/KNOWLEDGE_STATE.json"}))
    return root


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    gh = FakeGh()
    ci: dict[str, str] = {}
    submitted: list[dict] = []
    direct = DirectTaskStore(tmp_path / "direct.db")
    muse = MuseTaskStore(tmp_path / "muse.db")
    config = S.StewardConfig(enabled=True, repos={REPO: str(make_repo(tmp_path))},
                             target_repos={"wgt-": REPO})

    def build(store_path=tmp_path / "steward.db", **overrides):
        cfg = S.StewardConfig(**{**config.__dict__, **overrides})
        return S.SpecSteward(S.StewardStore(store_path), cfg, direct_db=direct.path, muse_db=muse.path,
                             pr_resolver=gh, ci_resolver=lambda repo, sha: ci.get(sha, "DONE"),
                             muse_submit=lambda **kw: submitted.append(kw) or {"id": f"muse_{len(submitted)}"},
                             clock=clock)

    steward = build()
    return {"steward": steward, "build": build, "clock": clock, "gh": gh, "ci": ci, "direct": direct,
            "muse": muse, "submitted": submitted, "tmp": tmp_path}


def intake(steward, *, key, text, source="chatgpt", target="hp/wgt-claude", task_ref=None, **trace):
    return steward.on_intake(source=source, request_key=key, task_ref=task_ref or f"dt_{key}",
                             target=target, text=text, title=None, metadata={"trace": trace})


def kinds(steward, state=None):
    return sorted(f["kind"] for f in steward.store.findings(state=state))


def complete(steward, task_ref, reason, outcome="DONE"):
    return steward.on_task_settled(task_ref, outcome=outcome, completed_at=steward.clock(), reason=reason)


# --- spec parsing / manifest -------------------------------------------------

def test_feature_matrix_parses_ids_and_maps_existing_status_words():
    features = S.parse_feature_matrix(SPEC, "WGT-F")
    assert list(features) == ["WGT-F001", "WGT-F002", "WGT-F003"]
    assert features["WGT-F001"].lifecycle == "verified_live"
    assert features["WGT-F002"].lifecycle == "requested"
    assert features["WGT-F003"].lifecycle == "implemented"
    assert S.lifecycle_of("VERIFIED LOCALLY — executor") == "implemented"
    assert S.lifecycle_of("something new") is None


def test_duplicate_feature_id_in_spec_is_refused():
    with pytest.raises(ValueError, match="duplicate feature id"):
        S.parse_feature_matrix(SPEC + "| WGT-F001 again | PLANNED |\n", "WGT-F")


def test_real_terminal_mcp_spec_and_manifest_parse():
    from pathlib import Path
    spec = S.load_repo_spec(Path(__file__).resolve().parents[1])
    assert spec.repo == "hungtranbkit/terminal-mcp" and spec.prefix == "TMCP-F"
    assert len(spec.features) >= 60 and "TMCP-F001" in spec.features
    assert spec.module_paths            # ProjectFlow module map reused
    unmapped = [f for f in spec.features.values() if f.lifecycle is None and
                not f.status_text.upper().startswith(("DEPRECATED", "0 WATCH"))]
    assert len(unmapped) <= 5, unmapped


# --- intake, provenance, redaction -----------------------------------------

def test_intake_records_provenance_impact_and_unknowns(world):
    steward = world["steward"]
    out = intake(steward, key="k1", text="Fix WGT-F001 duplicate auto reply", parent="muse:muse_abc",
                 impact={"module": ["autobot"], "testcases": "tests/autobot"})
    assert out["recorded"] and not out["replayed"] and out["feature_ids"] == ["WGT-F001"]
    assert out["unknown"] == ["api", "config", "data", "dependencies", "ux"]
    row = steward.store.intent_by_task("dt_k1")
    assert row["repo"] == REPO and row["parent_ref"] == "muse:muse_abc" and row["owner"] == "hp/wgt-claude"
    assert row["source"] == "chatgpt" and row["impact"]["testcases"] == ["tests/autobot"]


def test_replay_of_the_same_request_records_nothing_new(world):
    steward = world["steward"]
    first = intake(steward, key="k1", text="Fix WGT-F001 duplicate auto reply")
    again = intake(steward, key="k1", text="Fix WGT-F001 duplicate auto reply")
    assert again["replayed"] and again["intent_id"] == first["intent_id"]
    assert len(steward.store.requests_of(first["intent_id"])) == 1


def test_secrets_and_pins_never_reach_the_store(world):
    steward = world["steward"]
    secret = "ghp_" + "A" * 36
    intake(steward, key="k1", text=f"Fix WGT-F001; token {secret}; password: hunter22 owner PIN=4321")
    raw = b"".join(p.read_bytes() for p in world["tmp"].glob("steward.db*"))   # db + WAL
    for leaked in (secret.lower(), secret, "hunter22", "4321"):
        assert leaked.encode() not in raw, leaked
    row = steward.store.intent_by_task("dt_k1")
    assert len(row["request_preview"]) <= S.MAX_PREVIEW and len(row["request_sha256"]) == 64


def test_unknown_repo_and_feature_are_recorded_as_unknown_not_guessed(world):
    steward = world["steward"]
    out = steward.on_intake(source="chatgpt", request_key="x", task_ref="dt_x", target="hp/other-lane",
                            text="please look at logs", metadata=None)
    row = steward.store.intent_by_task("dt_x")
    assert out["repo"] == "unknown" and row["parent_ref"] == "unknown" and row["feature_ids"] == []
    assert row["change_kind"] == "unknown"


def test_feature_not_in_spec_becomes_a_proposal(world):
    steward = world["steward"]
    intake(steward, key="k1", text="Build WGT-F099 export")
    assert kinds(steward) == ["UNKNOWN_FEATURE"]


def test_intake_never_raises_into_the_caller(world, monkeypatch):
    steward = world["steward"]
    monkeypatch.setattr(steward.store, "insert_intent", lambda record, criteria=None: 1 / 0)
    out = intake(steward, key="k1", text="anything")
    assert out == {"recorded": False, "error": "ZeroDivisionError"}


# --- dedup / overlap (addendum: two sources, different wording) ---------------

def test_two_sources_same_intent_different_wording_is_one_intent_and_no_second_writer(world):
    steward = world["steward"]
    a = intake(steward, key="chat-1", text="Fix WGT-F001: Auto Bot sends a duplicate reply in the Test2 group",
               impact={"module": ["autobot"]}, target="hp/wgt-claude")
    b = intake(steward, key="muse-9", source="chatgpt->muse", target="dell/wgt-codex",
               text="Sửa WGT-F001 — Auto Bot trả lời trùng hai lần ở nhóm Test2", impact={"module": ["autobot"]})
    assert b["duplicate_of"] == a["intent_id"] and b["attach_to"] == "dt_chat-1"
    assert "do not start a second writer" in b["advice"]
    finding = [f for f in steward.store.findings() if f["kind"] == "DUPLICATE_WRITER"][0]
    assert finding["action"] == "ask_muse" and finding["detail"]["sources"] == ["chatgpt", "chatgpt->muse"]
    assert {r["request_key"] for r in steward.store.requests_of(b["intent_id"])} == {"muse-9"}
    assert steward.store.intent_by_request("chatgpt->muse", "muse-9")["state"] == "duplicate"


def test_same_wording_without_feature_ids_still_dedups(world):
    steward = world["steward"]
    a = intake(steward, key="a", text="route group picker must be searchable and scrollable on mobile")
    b = intake(steward, key="b", text="Route group picker: make it scrollable + searchable on mobile")
    assert b.get("duplicate_of") == a["intent_id"]


def test_overlap_with_a_different_intent_is_coordinated_not_merged(world):
    steward = world["steward"]
    a = intake(steward, key="a", text="WGT-F001 add per-group reply limit", impact={"module": ["autobot"]})
    b = intake(steward, key="b", text="WGT-F003 forward albums keep sender caption",
               impact={"module": ["autobot", "forward"]})
    assert "duplicate_of" not in b and b["overlaps"] == [a["intent_id"]]
    assert "coordinate" in b["advice"]
    assert kinds(steward) == ["OVERLAP"]
    assert steward.store.findings()[0]["action"] == "none"     # informational, not a blocker


def test_unrelated_intents_do_not_match():
    base = {"repo": REPO, "feature_ids": [], "impact": S.normalize_impact({})}
    a = {**base, "tokens": S.intent_tokens("dashboard dark mode colours")}
    b = {**base, "tokens": S.intent_tokens("backup the sqlite ledger nightly")}
    assert S.classify_pair(a, b) is None
    assert S.classify_pair({**a, "repo": "unknown"}, {**a, "repo": "unknown"}) is None


# --- completion: evidence vs intent ---------------------------------------------

def merged_pr(number, files, sha="a" * 40):
    return {"state": "closed", "merged": True, "head_sha": sha, "merge_sha": sha, "files": files}


def test_completed_behavior_change_without_spec_update_is_a_missed_update(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker", impact={"module": ["routes"]})
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "tests/routes.test.js"])
    result = complete(steward, "dt_k1", "TMCP-DONE: merged https://github.com/acme/widget/pull/41")
    assert "MISSED_SPEC_UPDATE:" + steward.store.intent_by_task("dt_k1")["intent_id"] in result["new_findings"][0]
    assert "PROPOSED_STATUS" in kinds(steward)                    # merged + CI green -> implemented, no more
    proposal = [f for f in steward.store.findings() if f["kind"] == "PROPOSED_STATUS"][0]
    assert proposal["detail"]["to"] == "IMPLEMENTED_NOT_LIVE_VERIFIED"


def test_spec_updated_in_the_same_pr_is_clean(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker", impact={"module": ["routes"]})
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    complete(steward, "dt_k1", "done, PR #41")
    assert "MISSED_SPEC_UPDATE" not in kinds(steward) and "SCOPE_DRIFT" not in kinds(steward)


def test_scope_drift_is_detected_from_the_actual_diff(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker", impact={"module": ["routes"]})
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "app/forward/album.js", "docs/REQUIREMENTS.md"])
    complete(steward, "dt_k1", "done #41")
    drift = [f for f in steward.store.findings() if f["kind"] == "SCOPE_DRIFT"][0]
    assert drift["detail"]["outside_scope"] == ["forward"] and drift["action"] == "ask_muse"


def test_undeclared_impact_is_informational_only(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    complete(steward, "dt_k1", "done #41")
    assert kinds(steward) == ["IMPACT_UNDECLARED", "PROPOSED_STATUS"]
    assert all(f["action"] == "none" for f in steward.store.findings())


def test_closed_unmerged_pr_with_task_done_is_a_false_done_risk(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    gh.prs[41] = {"state": "closed", "merged": False, "head_sha": "b" * 40, "merge_sha": None,
                  "files": ["app/routes/picker.js"]}
    complete(steward, "dt_k1", "TMCP-DONE PR #41")
    assert "FALSE_DONE_RISK" in kinds(steward) and "PROPOSED_STATUS" not in kinds(steward)


def test_open_pr_never_promotes_and_flags_a_spec_that_claims_more(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F001 auto reply")      # spec already says VERIFIED
    gh.prs[41] = {"state": "open", "merged": False, "head_sha": "c" * 40, "merge_sha": None,
                  "files": ["app/autobot/reply.js", "docs/REQUIREMENTS.md"]}
    complete(steward, "dt_k1", "done, see PR #41")
    assert "PR_NOT_MERGED" in kinds(steward) and "STATUS_AHEAD_OF_EVIDENCE" in kinds(steward)
    assert "PROPOSED_STATUS" not in kinds(steward)


def test_ci_failure_is_a_gap_and_blocks_promotion(world):
    steward, gh, ci = world["steward"], world["gh"], world["ci"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"], sha="d" * 40)
    ci["d" * 40] = "FAILED"
    complete(steward, "dt_k1", "done #41")
    assert "CI_FAILED" in kinds(steward) and "PROPOSED_STATUS" not in kinds(steward)


def test_done_behavior_change_without_any_evidence_is_flagged_not_promoted(world):
    steward = world["steward"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    complete(steward, "dt_k1", "TMCP-DONE")
    assert kinds(steward) == ["EVIDENCE_MISSING"]


def test_conflicting_change_to_approved_behavior_goes_to_the_owner(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Change WGT-F001 so the bot replies twice", change_kind="behavior_change_of_approved")
    gh.prs[41] = merged_pr(41, ["app/autobot/reply.js", "docs/REQUIREMENTS.md"])
    complete(steward, "dt_k1", "done #41")
    conflict = [f for f in steward.store.findings() if f["kind"] == "CONFLICTING_SPEC"][0]
    assert conflict["action"] == "ask_owner"
    assert (world["tmp"] / "widget/docs/REQUIREMENTS.md").read_text() == SPEC   # never edited


def test_chore_and_read_only_tasks_are_exempt(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="WGT-F002 rename helpers", docs_exempt="refactor")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js"])
    complete(steward, "dt_k1", "done #41")
    intake(steward, key="k2", text="audit logs", docs_exempt="read_only")
    complete(steward, "dt_k2", "TMCP-DONE")
    assert "MISSED_SPEC_UPDATE" not in kinds(steward) and "EVIDENCE_MISSING" not in kinds(steward)


# --- offline / timeout / retries -------------------------------------------------

def test_offline_evidence_is_retried_with_a_bound_and_never_judged(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    gh.offline = True
    first = complete(steward, "dt_k1", "done #41")
    assert first == {"evaluated": False, "retry": True} and kinds(steward) == []
    gh.offline = False
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    run = steward.run_cycle()
    assert run["status"] == "ok" and "PROPOSED_STATUS" in kinds(steward)


def test_permanently_offline_stops_retrying_after_the_bound(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    gh.offline = True
    complete(steward, "dt_k1", "done #41")
    for _ in range(10):
        steward.run_cycle()
    row = steward.store.intent_by_task("dt_k1")
    assert row["eval_attempts"] <= steward.config.max_eval_attempts
    assert row["evidence"]["evidence_unavailable"] is True
    assert "MISSED_SPEC_UPDATE" not in kinds(steward)               # unknown is never a verdict


# --- reconciliation timer: missed events, restart, overlap, budget -----------------

def add_direct(world, key, text, state="DONE", reason="TMCP-DONE"):
    direct, now = world["direct"], time.time()
    task_id = "dt_" + key.rjust(16, "0")
    direct.insert({"task_id": task_id, "target": "hp/wgt-claude", "mode": "agent", "state": state,
                   "receipt": "PERSISTED", "steps": [text], "continue_text": None, "max_continuations": 6,
                   "idempotency_key": key, "require_idle": 0, "created_at": now, "updated_at": now,
                   "completed_at": now, "reason": reason})
    return task_id


def test_missed_completion_event_is_found_by_the_scan(world):
    steward = world["steward"]
    tid = add_direct(world, "r1", "Fix WGT-F002 picker")
    steward.on_intake(source="chatgpt", request_key="r1", task_ref=tid, target="hp/wgt-claude",
                      text="Fix WGT-F002 picker", metadata=None)
    # the completion hook never fired (complete() outside a tick, or a crash)
    run = steward.run_cycle()
    assert run["status"] == "ok" and run["scanned"] >= 1
    assert steward.store.intent_by_task(tid)["completed_at"] is not None
    assert "EVIDENCE_MISSING" in kinds(steward)


def test_completed_task_with_no_intent_is_untraced_not_assumed(world):
    steward = world["steward"]
    tid = add_direct(world, "r2", "some old task")
    steward.run_cycle()
    finding = [f for f in steward.store.findings() if f["kind"] == "UNTRACED_TASK"][0]
    assert finding["task_ref"] == tid and finding["action"] == "none"


def test_tasks_before_trace_since_are_never_judged(world):
    steward = world["build"](trace_since=time.time() + 3600)
    add_direct(world, "r3", "historical task")
    steward.run_cycle()
    assert kinds(steward) == []


def test_restart_resumes_from_the_cursor_without_replaying(world):
    steward = world["steward"]
    for n in range(3):
        add_direct(world, f"r{n}", f"task {n}")
    steward.run_cycle()
    before = steward.store.findings()
    restarted = world["build"]()                       # new process, same store
    run = restarted.run_cycle()
    assert run["scanned"] == 0 and restarted.store.findings() == before


def test_budget_timeout_stops_mid_batch_and_the_next_cycle_continues(world):
    steward, clock = world["steward"], world["clock"]
    for n in range(5):
        add_direct(world, f"b{n}", f"task {n}")
    real = steward.store.set_cursor
    calls = {"n": 0}

    def slow_cursor(name, position):                   # each row "takes" 8 s
        calls["n"] += 1
        clock.now += 8
        real(name, position)
    steward.store.set_cursor = slow_cursor
    first = steward.run_cycle()
    assert first["scanned"] < 5
    steward.store.set_cursor = real
    second = steward.run_cycle()
    assert first["scanned"] + second["scanned"] == 5
    assert len([f for f in steward.store.findings() if f["kind"] == "UNTRACED_TASK"]) == 5


def test_two_stewards_never_run_a_cycle_at_the_same_time(world):
    steward = world["steward"]
    other = world["build"]()
    assert steward.store.acquire_lease("reconcile", steward.holder, 60, world["clock"]())
    assert other.run_cycle()["status"] == "skipped_overlap"
    steward.store.release_lease("reconcile", steward.holder)
    assert other.run_cycle()["status"] == "ok"


def test_findings_are_idempotent_across_cycles(world):
    steward = world["steward"]
    add_direct(world, "d1", "task")
    for _ in range(3):
        steward.run_cycle()
    assert kinds(steward) == ["UNTRACED_TASK"]


def test_muse_delegation_is_traced_by_the_scan_with_its_source(world):
    steward, muse = world["steward"], world["muse"]
    task = muse.submit("Fix WGT-F002 route picker on the phone", title="route picker", source="chatgpt",
                       idempotency_key="m1")
    steward.run_cycle()
    row = steward.store.intent_by_task(task["id"])
    assert row["source"] == "chatgpt->muse" and row["feature_ids"] == ["WGT-F002"]
    # Muse -> Claude child keeps its parent; the link is declared, not assumed
    intake(steward, key="child", text="WGT-F002 implement picker search", parent=f"muse:{task['id']}",
           source="muse")
    assert steward.store.intent_by_task("dt_child")["parent_ref"] == f"muse:{task['id']}"


def test_context_loss_keeps_the_original_request(world):
    """The delegating chat or the agent session is lost: a replay under the
    same key finds the stored intent, and the original request is intact."""
    steward = world["steward"]
    first = intake(steward, key="ctx", text="Fix WGT-F002 route picker: search + scroll",
                   impact={"module": ["routes"]})
    reborn = world["build"]()
    again = reborn.on_intake(source="chatgpt", request_key="ctx", task_ref="dt_ctx", target="hp/wgt-claude",
                             text="(new chat) continue the route picker work", metadata=None)
    assert again["replayed"] and again["intent_id"] == first["intent_id"]
    row = reborn.store.intent_by_task("dt_ctx")
    assert "search + scroll" in row["request_preview"] and row["impact"]["module"] == ["routes"]


# --- propose mode, disabled timer, health ---------------------------------------

def test_dry_run_never_dispatches_and_propose_asks_muse_once_per_gap(world):
    steward = world["steward"]
    intake(steward, key="k1", text="Fix WGT-F002 route picker")
    complete(steward, "dt_k1", "TMCP-DONE")
    steward.run_cycle()
    assert world["submitted"] == []
    proposing = world["build"](mode="propose")
    proposing.run_cycle()
    proposing.run_cycle()
    assert len(world["submitted"]) == 1
    assert world["submitted"][0]["idempotency_key"].startswith("steward:EVIDENCE_MISSING:")
    assert world["submitted"][0]["source"] == "steward"


def test_informational_findings_never_ask_anyone(world):
    steward = world["build"](mode="propose")
    add_direct(world, "u1", "untraced")
    steward.run_cycle()
    assert world["submitted"] == []


def test_daily_audit_runs_once_per_day_and_flags_an_unreadable_spec(world, tmp_path):
    steward = world["build"](repos={REPO: str(world["tmp"] / "widget"), "acme/gone": str(tmp_path / "nope")})
    clock = world["clock"]
    loop = S.SpecStewardLoop(steward, clock=clock, localtime=lambda t: time.struct_time(
        (2026, 12, 23, 4, 0, 0, 2, 357, 0)))
    assert loop.tick()["kind"] == "daily"
    assert loop.tick()["kind"] == "cycle"
    assert "SPEC_UNAVAILABLE" in kinds(steward)


def test_loop_backs_off_on_errors_and_recovers():
    loop = S.SpecStewardLoop(type("St", (), {"config": S.StewardConfig(interval_seconds=900)})())
    assert [loop.next_delay({"status": "error"}) for _ in range(6)] == [60, 120, 240, 480, 900, 900]
    assert loop.next_delay({"status": "ok"}) == 900 and loop.failures == 0


def test_health_reports_lag_counts_and_cursor(world):
    steward = world["steward"]
    assert steward.health()["status"] == "DEGRADED"           # enabled, never ran
    steward.run_cycle()
    health = steward.health()
    assert health["status"] == "OK" and health["policy"] == S.POLICY_VERSION
    assert set(health["cursors"]) == {"direct", "muse"}
    assert world["build"](enabled=False).health()["status"] == "OFF"


def test_no_llm_and_bounded_work_per_cycle(world):
    steward, gh = world["steward"], world["gh"]
    for n in range(30):
        add_direct(world, f"t{n}", f"task {n} #4{n}")
    small = world["build"](batch_limit=10)
    run = small.run_cycle()
    assert run["scanned"] == 10 and gh.calls == 0       # untraced rows never call gh
    assert all(len(json.dumps(f["detail"])) <= 8000 for f in small.store.findings())


# --- config + integration with the real ingress / supervisor ---------------------

def test_config_defaults_are_off_and_dry_run():
    cfg = _load_spec_steward_config({})
    assert cfg.enabled is False and cfg.mode == "dry_run" and cfg.interval_seconds == 900
    with pytest.raises(ValueError):
        _load_spec_steward_config({"mode": "auto_edit"})
    with pytest.raises(ValueError):
        _load_spec_steward_config({"interval_seconds": 5})
    with pytest.raises(ValueError):
        _load_spec_steward_config({"repos": {"acme/x": "relative/path"}})
    with pytest.raises(ValueError):
        _load_spec_steward_config({"target_repos": {"wgt-": "acme/unknown"}})
    with pytest.raises(ValueError):
        _load_spec_steward_config({"bogus": 1})


def test_supervisor_completion_hook_fires_once_per_settled_task(tmp_path):
    from tests.test_direct_task_lifecycle import Clock as DClock, FakePane, _run
    clock, pane = DClock(), FakePane(agent="claude", script=lambda n, text: "TMCP-DONE:" + holder["tid"])
    holder: dict = {}
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "d.db"), send=pane.send, status=pane.status,
                               tail=pane.tail, clock=clock, settle_seconds=5)
    settled: list[str] = []
    sup.on_settled = lambda task: settled.append(task["task_id"])
    holder["tid"] = sup.start("hp/wgt-claude", text="do it", mode="agent")["task"]["task_id"]
    _run(sup, clock, 20)
    assert sup.store.get(holder["tid"])["state"] == "DONE" and settled == [holder["tid"]]


def test_a_failing_completion_hook_never_stalls_supervision(tmp_path):
    from tests.test_direct_task_lifecycle import Clock as DClock, FakePane, _run
    clock, pane = DClock(), FakePane(agent="claude", script=lambda n, text: "TMCP-DONE:" + holder["tid"])
    holder: dict = {}
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "d.db"), send=pane.send, status=pane.status,
                               tail=pane.tail, clock=clock, settle_seconds=5)
    sup.on_settled = lambda task: 1 / 0
    holder["tid"] = sup.start("hp/wgt-claude", text="do it", mode="agent")["task"]["task_id"]
    _run(sup, clock, 20)
    assert sup.store.get(holder["tid"])["state"] == "DONE"


def test_supervise_ingress_attaches_an_advisory_and_never_changes_the_answer(world):
    from tests.test_issue118_durable_start import build
    tools, controller, _ = build(world["tmp"] / "ingress")
    controller.statuses["codex"] = [{"state": "IDLE", "agent_type": "codex", "exists": True, "node_id": "macbook"}]
    controller.tails["codex"] = "› "
    controller.send_result = {"delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                              "agent_type": "codex", "enter_count": 1, "submission_id": "sub-1"}
    tools.spec_steward = world["steward"]
    out = tools.turn(action="supervise", target="codex", text="Fix WGT-F002 picker", idempotency_key="sv1",
                     args={"trace": {"repo": REPO, "parent": "muse:muse_1", "impact": {"module": ["routes"]}}})
    assert out["steward"]["recorded"] and out["steward"]["feature_ids"] == ["WGT-F002"]
    row = world["steward"].store.intent_by_request("mcp:supervise", "sv1")
    assert row["parent_ref"] == "muse:muse_1" and row["repo"] == REPO
    tools.spec_steward = None
    plain = tools.turn(action="supervise", target="codex", text="other", idempotency_key="sv2")
    assert "steward" not in plain


def test_a_broken_steward_never_costs_a_delegation(world):
    from tests.test_issue118_durable_start import build
    tools, controller, _ = build(world["tmp"] / "ingress2")
    controller.statuses["codex"] = [{"state": "IDLE", "agent_type": "codex", "exists": True, "node_id": "macbook"}]
    controller.tails["codex"] = "› "
    controller.send_result = {"delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                              "agent_type": "codex", "enter_count": 1, "submission_id": "sub-1"}
    tools.spec_steward = type("Broken", (), {"on_intake": lambda self, **kw: 1 / 0})()
    out = tools.turn(action="supervise", target="codex", text="x", idempotency_key="sv3")
    assert out.get("task_id") or (out.get("task") or {}).get("task_id")
    assert "steward" not in out


# =============================================================================
# Owner priority: no lost admin instruction, no silent feature loss
# =============================================================================

def crits(steward, ref):
    intent = steward.store.intent_by_task(ref)
    return [c["text"] for c in steward.store.criteria_of(intent["intent_id"])]


def test_criteria_are_versioned_with_receipts_and_follow_ups_amend(world):
    steward = world["steward"]
    out = intake(steward, key="k1", text="Fix WGT-F003 albums.\n- albums must reach the same group\n"
                                         "- the sender caption must be kept")
    assert len(out["criteria"]) == 2
    follow = steward.on_intake(source="chatgpt", request_key="k1-followup", task_ref=None, target="hp/wgt-claude",
                               text="Also: Test2 albums must never be dropped while Forward runs",
                               metadata={"trace": {"amends": "dt_k1"}})
    assert follow["version"] == 2 and len(follow["criteria"]) == 1 and follow["receipt"].startswith("rcp_")
    receipts = steward.store.requests_of(out["intent_id"])
    assert [(r["version"], r["kind"]) for r in receipts] == [(1, "intake"), (2, "amendment")]
    rows = steward.store.criteria_of(out["intent_id"])
    assert [r["version"] for r in rows] == [1, 1, 2] and all(r["receipt_id"] for r in rows)
    again = steward.on_intake(source="chatgpt", request_key="k1-followup", task_ref=None, target="hp/wgt-claude",
                              text="Also: Test2 albums must never be dropped", metadata={"trace": {"amends": "dt_k1"}})
    assert again["replayed"] and len(steward.store.criteria_of(out["intent_id"])) == 3


def test_a_follow_up_for_an_unknown_intent_is_an_orphan_never_dropped(world):
    steward = world["steward"]
    out = steward.on_intake(source="chatgpt", request_key="lost-1", task_ref=None, target="hp/wgt-claude",
                            text="also the PIN screen must stay", metadata={"trace": {"amends": "dt_gone"}})
    assert out["orphan"] is True
    orphan = [f for f in steward.store.findings() if f["kind"] == "ORPHAN_REQUEST"][0]
    assert orphan["action"] == "ask_muse" and orphan["detail"]["amends"] == "dt_gone"
    assert orphan["detail"]["request_sha256"] and "must stay" in orphan["detail"]["request_preview"]
    assert steward.store.orphans()[0]["amends"] == "dt_gone"


def test_dedupe_retains_every_distinct_criterion_on_the_root(world):
    steward = world["steward"]
    a = intake(steward, key="a", text="Fix WGT-F001 duplicate auto reply.\n- the bot must reply once per message",
               impact={"module": ["autobot"]})
    b = intake(steward, key="b", source="chatgpt->muse", target="dell/wgt-codex",
               text="WGT-F001 Auto Bot trả lời trùng.\n- bot phải trả lời 1 lần mỗi tin\n"
                    "- reply must not be blocked by Forward", impact={"module": ["autobot"]})
    assert b["duplicate_of"] == a["intent_id"] and b["root_version"] == 2
    root = [c["text"] for c in steward.store.criteria_of(a["intent_id"])]
    assert any("blocked by Forward" in t for t in root)           # the new criterion survived dedupe
    assert len(root) == 3                                          # VN rewording kept: distinct wording


def test_muse_handoff_carries_the_parents_criteria(world):
    steward, muse = world["steward"], world["muse"]
    task = muse.submit("Fix WGT-F003 albums.\n- albums must reach the same group", title="albums",
                       source="chatgpt", idempotency_key="m-h")
    steward.run_cycle()
    intake(steward, key="child", text="WGT-F003 implement", parent=f"muse:{task['id']}", source="muse")
    assert any("same group" in t for t in crits(steward, "dt_child"))


def test_uncovered_criterion_is_routed_and_withholds_status_until_cited(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="Fix WGT-F002 route picker.\n- the picker must be searchable\n"
                                         "- the picker must scroll on mobile", impact={"module": ["routes"]})
    ac1, ac2 = out["criteria"]
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = f"Covers {ac1}: tests/routes.test.js::search"
    complete(steward, "dt_k1", "TMCP-DONE #41")
    gaps = [f for f in steward.store.findings() if f["kind"] == "CRITERION_UNCOVERED"]
    assert [g["detail"]["criterion"] for g in gaps] == [ac2]
    assert gaps[0]["detail"]["route_to"] == "hp/wgt-claude" and gaps[0]["detail"]["receipt"].startswith("rcp_")
    assert "PROPOSED_STATUS" not in kinds(steward)                 # withheld while a criterion is unproven
    assert steward.report()["withheld_features"] == ["WGT-F002"]
    # recovery: the owner cites the evidence; the re-evaluation resolves it and only then promotes
    gh.prs[41]["body"] += f"\nCovers {ac2}: tests/routes.test.js::scroll-mobile"
    steward.store.update_intent(steward.store.intent_by_task("dt_k1")["intent_id"], evaluated_at=None,
                                eval_attempts=0)
    steward.run_cycle()
    assert kinds(steward, "proposed").count("CRITERION_UNCOVERED") == 0
    assert "PROPOSED_STATUS" in kinds(steward) and steward.report()["withheld_features"] == []


def test_a_late_follow_up_reopens_a_finished_evaluation(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="Fix WGT-F002 picker.\n- picker must be searchable")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    complete(steward, "dt_k1", "done #41")
    assert "CRITERION_UNCOVERED" not in kinds(steward)
    steward.on_amendment(source="chatgpt", request_key="late", amends="dt_k1",
                         text="- the picker must remember the last group")
    steward.run_cycle()
    assert "CRITERION_UNCOVERED" in kinds(steward)


def test_retiring_a_criterion_needs_an_explicit_approval(world):
    steward = world["steward"]
    out = intake(steward, key="k1", text="WGT-F002.\n- picker must be searchable")
    with pytest.raises(ValueError):
        steward.store.retire_criterion(out["criteria"][0], "", world["clock"]())
    assert steward.store.retire_criterion(out["criteria"][0], "delegation:dlg_123", world["clock"]())
    assert steward.store.criteria_of(steward.store.intent_by_task("dt_k1")["intent_id"]) == []


def test_orphan_audit_finds_a_request_whose_task_never_existed(world):
    steward, clock = world["steward"], world["clock"]
    intake(steward, key="ghost", text="WGT-F002 something", task_ref="dt_doesnotexist000")
    clock.now += 7200
    steward._integrity_audit(clock.now + 60, 100)
    assert "ORPHAN_REQUEST" in kinds(steward)


# --- ZGH-shaped negative pilot: a real git repo, base release vs candidate ---------

ZGH_SPEC = """| Feature | Status |
|---|---|
| ZGH-F001 Forward text to the owner's group | VERIFIED |
| ZGH-F004 Test2 same-group album forward | VERIFIED |
"""
LANE = """class LiveCanaryLane {
  void forwardText(Msg m) { send(m.text); }
  void forwardSameGroupAlbum(Album a) { if (ALBUM_ENABLED) { shareAll(a.photos); } }
}
"""
TEST_FWD = """test('forwards text', () => { expect(fwd('hi')).toBe('hi'); });
"""
TEST_ALBUM = """test('Test2 album stays in the same group', () => {
  expect(route(album)).toBe('Test2');
  expect(album.photos.length).toBe(3);
});
test('other', () => { expect(1).toBe(1); });
"""


def git(root, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                               "PATH": "/usr/bin:/bin", "HOME": str(root)}).stdout.strip()


@pytest.fixture
def zgh(tmp_path):
    root = tmp_path / "zgh"
    (root / ".projectflow").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "app").mkdir()
    (root / "tests").mkdir()
    (root / ".projectflow/traceability.json").write_text(json.dumps({
        "schema": S.MANIFEST_SCHEMA, "repo": "acme/zgh", "feature_prefix": "ZGH-F", "spec": "docs/SPEC.md",
        "inventory": ".projectflow/feature_inventory.json"}))
    (root / ".projectflow/feature_inventory.json").write_text(json.dumps({
        "schema": S.INVENTORY_SCHEMA, "features": {
            "ZGH-F001": {"owner": "muse:zgh-release", "expected": "text forwarded",
                         "tests": [{"path": "tests/forward.test.cjs", "name": "forwards text"}],
                         "markers": [{"path": "app/LiveCanaryLane.java", "contains": "void forwardText("}]},
            "ZGH-F004": {"owner": "muse:zgh-release", "expected": "a Test2 album is forwarded to the same group",
                         "tests": [{"path": "tests/album.test.cjs", "name": "Test2 album stays in the same group"}],
                         "markers": [{"path": "app/LiveCanaryLane.java", "contains": "void forwardSameGroupAlbum(",
                                      "disabled_if": "ALBUM_ENABLED = false"}],
                         "qa_required": True}}}))
    (root / "docs/SPEC.md").write_text(ZGH_SPEC)
    (root / "app/LiveCanaryLane.java").write_text(LANE)
    (root / "tests/forward.test.cjs").write_text(TEST_FWD)
    (root / "tests/album.test.cjs").write_text(TEST_ALBUM)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "release vc380")
    git(root, "tag", "vc380")
    steward = S.SpecSteward(S.StewardStore(tmp_path / "zs.db"),
                            S.StewardConfig(enabled=True, repos={"acme/zgh": str(root)}), clock=Clock())
    steward.accept_release("acme/zgh", "vc380", "release-owner")
    return root, steward


def candidate(root, name, edits):
    git(root, "checkout", "-q", "-B", name, "vc380")
    for path, text in edits.items():
        target = root / path
        if text is None:
            target.unlink()
        else:
            target.write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", name)
    return git(root, "rev-parse", "HEAD")


def qa_for(root, sha):
    inv = json.loads((root / ".projectflow/feature_inventory.json").read_text())
    inv["qa_evidence"] = {"ZGH-F004": {"ref": sha[:12], "evidence": "device album QA receipt"}}
    return json.dumps(inv)


def test_zgh_dropping_the_same_group_album_is_caught_while_forward_still_passes(zgh):
    root, steward = zgh
    head = candidate(root, "drop-album", {"app/LiveCanaryLane.java": LANE.replace(
        "  void forwardSameGroupAlbum(Album a) { if (ALBUM_ENABLED) { shareAll(a.photos); } }\n", "")})
    result = steward.check_release("acme/zgh", head)
    by_kind = {(f["kind"], f["feature_id"]) for f in result["findings"]}
    assert ("BEHAVIOR_REMOVED", "ZGH-F004") in by_kind
    assert not any(f["feature_id"] == "ZGH-F001" for f in result["findings"])   # forward is fine
    assert result["withheld"] == ["ZGH-F004"] and result["base_sha"] == git(root, "rev-parse", "vc380")
    routed = [f for f in steward.store.findings() if f["kind"] == "BEHAVIOR_REMOVED"][0]
    assert routed["detail"]["route_to"] == "muse:zgh-release" and routed["action"] == "ask_muse"


def test_zgh_disabling_the_album_behaviour_by_flag_is_caught(zgh):
    root, steward = zgh
    head = candidate(root, "flag-off", {"app/LiveCanaryLane.java": "static final boolean ALBUM_ENABLED = false;\n"
                                        + LANE})
    kinds_found = {f["kind"] for f in steward.check_release("acme/zgh", head)["findings"]}
    assert "BEHAVIOR_DISABLED" in kinds_found


def test_zgh_deleting_skipping_or_weakening_its_test_is_caught(zgh):
    root, steward = zgh
    deleted = candidate(root, "del-test", {"tests/album.test.cjs": None})
    assert "TEST_REMOVED" in {f["kind"] for f in steward.check_release("acme/zgh", deleted)["findings"]}
    skipped = candidate(root, "skip-test", {"tests/album.test.cjs": TEST_ALBUM.replace(
        "test('Test2 album", "test.skip('Test2 album")})
    assert "TEST_SKIPPED" in {f["kind"] for f in steward.check_release("acme/zgh", skipped)["findings"]}
    weakened = candidate(root, "weak-test", {"tests/album.test.cjs": TEST_ALBUM.replace(
        "  expect(album.photos.length).toBe(3);\n", "")})
    assert "TEST_WEAKENED" in {f["kind"] for f in steward.check_release("acme/zgh", weakened)["findings"]}


def test_zgh_dropping_the_inventory_entry_and_spec_row_does_not_hide_the_loss(zgh):
    root, steward = zgh
    inv = json.loads((root / ".projectflow/feature_inventory.json").read_text())
    del inv["features"]["ZGH-F004"]
    head = candidate(root, "hide", {".projectflow/feature_inventory.json": json.dumps(inv),
                                    "docs/SPEC.md": ZGH_SPEC.replace("| ZGH-F004 Test2 same-group album forward | VERIFIED |\n", ""),
                                    "tests/album.test.cjs": None,
                                    "app/LiveCanaryLane.java": LANE.replace("forwardSameGroupAlbum", "unused")})
    found = {f["kind"] for f in steward.check_release("acme/zgh", head)["findings"]}
    assert {"INVENTORY_ENTRY_REMOVED", "FEATURE_REMOVED_UNAPPROVED", "TEST_REMOVED", "BEHAVIOR_REMOVED"} <= found


def test_zgh_green_suite_without_qa_for_this_candidate_is_withheld(zgh):
    root, steward = zgh
    head = candidate(root, "no-qa", {"README.md": "docs only\n"})
    result = steward.check_release("acme/zgh", head)
    assert [f["kind"] for f in result["findings"]] == ["MISSING_QA_EVIDENCE"]


def test_zgh_recovery_resolves_findings_and_retirement_needs_approval(zgh):
    root, steward = zgh
    broken = candidate(root, "broken", {"tests/album.test.cjs": None})
    steward.check_release("acme/zgh", broken)
    assert "TEST_REMOVED" in kinds(steward, "proposed")
    # recovery: restore the test (back to the release code), attach QA evidence
    git(root, "checkout", "-q", "-B", "fixed", "vc380")
    (root / "app/LiveCanaryLane.java").write_text(LANE + "// unrelated fix\n")
    git(root, "commit", "-q", "-am", "fix")
    stale = git(root, "rev-parse", "HEAD~1")             # QA for older code does not count
    (root / ".projectflow/feature_inventory.json").write_text(qa_for(root, stale))
    git(root, "commit", "-q", "-am", "qa evidence (stale)")
    assert "MISSING_QA_EVIDENCE" in {f["kind"] for f in steward.check_release("acme/zgh", "HEAD")["findings"]}
    tested = git(root, "rev-parse", "HEAD~1")            # the fix commit: the code QA actually ran on
    (root / ".projectflow/feature_inventory.json").write_text(qa_for(root, tested))
    git(root, "commit", "-q", "-am", "qa evidence for the fix commit")
    result = steward.check_release("acme/zgh", "HEAD")    # differs from `tested` only by the inventory
    assert result["findings"] == [] and steward.report()["withheld_features"] == []
    assert "TEST_REMOVED" not in kinds(steward, "proposed")
    # a deletion is accepted only when the release owner records the retirement
    gone = candidate(root, "retire", {"tests/album.test.cjs": None,
                                      "app/LiveCanaryLane.java": LANE.replace("forwardSameGroupAlbum", "x")})
    assert steward.check_release("acme/zgh", gone)["withheld"] == ["ZGH-F004"]
    steward.on_intake(source="chatgpt", request_key="retire-2", task_ref="dt_r2", target="hp/zgh",
                      text="Retire ZGH-F004", metadata={"trace": {"repo": "acme/zgh", "change_kind": "retire",
                                                                  "feature": "ZGH-F004",
                                                                  "approvals": ["dlg_owner_42"]}})
    assert steward.check_release("acme/zgh", gone)["withheld"] == ["ZGH-F004"]   # a request is not a decision
    assert "RETIREMENT_REQUESTED" in kinds(steward)
    with pytest.raises(ValueError):
        steward.store.record_retirement("acme/zgh", "ZGH-F004", "yes", "release-owner", 0)
    steward.store.record_retirement("acme/zgh", "ZGH-F004", "dlg_owner_42", "release-owner", 0)
    retired = steward.check_release("acme/zgh", gone)
    assert retired["withheld"] == [] and "ZGH-F004" in retired["retired"]


def test_zgh_lost_follow_up_is_detected_and_recovered(zgh):
    root, steward = zgh
    gh = FakeGh()
    steward.pr_resolver = gh
    first = steward.on_intake(source="chatgpt", request_key="z1", task_ref="dt_z1", target="hp/zgh-claude",
                              text="Fix ZGH-F001 forward.\n- text must reach the owner's group",
                              metadata={"trace": {"repo": "acme/zgh"}})
    follow = steward.on_amendment(source="chatgpt", request_key="z1-f", amends="dt_z1",
                                  text="- Test2 same-group albums must still be forwarded")
    # the agent never saw the follow-up: it cites only the first criterion
    gh.prs[7] = merged_pr(7, ["app/LiveCanaryLane.java", "docs/SPEC.md"])
    gh.prs[7]["body"] = f"{first['criteria'][0]} covered by tests/forward.test.cjs"
    complete(steward, "dt_z1", "TMCP-DONE https://github.com/acme/zgh/pull/7")
    gap = [f for f in steward.store.findings() if f["kind"] == "CRITERION_UNCOVERED"]
    assert [g["detail"]["criterion"] for g in gap] == follow["criteria"]
    assert gap[0]["detail"]["version"] == 2
    gh.prs[7]["body"] += f"\n{follow['criteria'][0]}: tests/album.test.cjs::Test2 album stays in the same group"
    steward.store.update_intent(first["intent_id"], evaluated_at=None, eval_attempts=0)
    steward._retry_pending(steward.clock() + 60, 10)
    assert "CRITERION_UNCOVERED" not in kinds(steward, "proposed")


# --- SpecGuard V1: name, aliases, change classification ---------------------------

def test_specguard_name_and_aliases_are_discoverable(world):
    health = world["steward"].health()
    assert health["name"] == "Terminal MCP – SpecGuard V1"
    assert "Spec & Task Steward" in health["aliases"] and "Living Spec & Task Traceability" in health["aliases"]
    assert health["policy"] == "specguard-1.0.0"


@pytest.mark.parametrize("text,trace,expected", [
    ("Sửa lỗi WGT-F002 picker bị crash", {}, ["bug"]),
    ("Add a new feature: export routes", {}, ["feature"]),
    ("Upgrade gradle and bump dependency versions", {}, ["upgrade"]),
    ("Fix PIN auth bypass and add migration for the token table", {}, ["bug", "data", "security"]),
    ("release vc381 apk", {}, ["release"]),
    ("anything", {"change_class": ["feature", "release", "bogus"]}, ["feature", "release"]),
    ("tidy", {"docs_exempt": "refactor"}, ["refactor"]),
    ("look at it", {}, ["unknown"]),
])
def test_intake_change_classification_is_multi_label(text, trace, expected):
    assert S.classify_intake(text, trace) == expected


def test_diff_classification_does_not_mistake_the_spec_for_requirements_txt():
    assert S.classify_diff(["docs/REQUIREMENTS.md"]) == ["docs_or_tests"]
    assert "upgrade" in S.classify_diff(["requirements-dev.txt"])
    assert {"release", "security"} <= set(S.classify_diff(["CHANGELOG.md", "app/auth/pin.py"]))


def test_reconcile_flags_a_diff_beyond_the_approved_change_class(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="Fix WGT-F002 route picker", change_class="bug")
    assert out["change_labels"] == ["bug"]
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "app/auth/session_token.py", "docs/REQUIREMENTS.md"])
    complete(steward, "dt_k1", "done #41")
    mismatch = [f for f in steward.store.findings() if f["kind"] == "CHANGE_CLASS_MISMATCH"][0]
    assert mismatch["detail"]["undeclared"] == ["security"] and mismatch["action"] == "ask_muse"


def test_a_refactor_that_changes_behavior_is_flagged(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="WGT-F002 tidy picker", change_class=["refactor"])
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    complete(steward, "dt_k1", "done #41")
    assert "CHANGE_CLASS_MISMATCH" in kinds(steward)


def test_supervise_status_shows_the_specguard_view(world):
    steward = world["steward"]
    intake(steward, key="k1", text="Fix WGT-F002 picker.\n- picker must be searchable")
    view = steward.task_view("dt_k1")
    assert view["traced"] and view["criteria"] == 1 and view["change_labels"] == ["bug"]
    assert steward.task_view("dt_nope") == {"name": S.PRODUCT_NAME, "traced": False}


def test_specguard_config_key_and_its_alias():
    assert _specguard_section({"specguard": {"enabled": True}}) == {"enabled": True}
    assert _specguard_section({"spec_steward": {"mode": "propose"}}) == {"mode": "propose"}
    assert _specguard_section({}) == {}
    with pytest.raises(ValueError):
        _specguard_section({"specguard": {}, "spec_steward": {}})


def test_zgh_an_unresolvable_candidate_ref_is_an_error_not_a_mass_removal(zgh):
    root, steward = zgh
    result = steward.check_release("acme/zgh", "no-such-branch")
    assert result["error"] == "HEAD_REF_UNRESOLVED" and result["findings"] == []
    assert steward.store.findings() == []


# =============================================================================
# Independent review round 1 (Codex) regressions
# =============================================================================

def test_r1_settlement_hook_is_async_and_never_blocks_the_tick(world):
    import threading
    steward = world["steward"]
    gate = threading.Event()
    calls = []

    def slow(task_ref, **kw):
        calls.append(task_ref)
        gate.wait(5)
    steward.on_task_settled = slow
    started = time.monotonic()
    assert steward.settle_async("dt_x", outcome="DONE", completed_at=1.0, reason="r") is True
    assert time.monotonic() - started < 0.2          # the tick does not wait for evidence
    gate.set()
    for _ in range(50):
        if calls:
            break
        time.sleep(0.02)
    assert calls == ["dt_x"]


def test_r1_settle_queue_full_falls_back_to_the_timer(world):
    steward = world["steward"]
    import queue
    steward._settle_queue = queue.Queue(maxsize=1)
    steward._worker = type("Alive", (), {"is_alive": lambda self: True})()
    assert steward.settle_async("a", outcome="DONE", completed_at=1, reason="") is True
    assert steward.settle_async("b", outcome="DONE", completed_at=1, reason="") is False


def test_r1_reversed_criteria_are_distinct():
    a = "Copy invoices from staging to production"
    b = "Copy invoices from production to staging"
    assert S.criterion_sha(a) != S.criterion_sha(b)
    assert len(S.extract_criteria("", [a, b])) == 2
    assert S.criterion_sha("Must  keep the PIN!") == S.criterion_sha("must keep the pin")
    assert S.criterion_sha("Amount must be < 100") != S.criterion_sha("Amount must be > 100")


def test_r1_mixed_bullets_and_prose_keep_both():
    text = "The picker must stay searchable.\n- the list must scroll on mobile"
    got = S.extract_criteria(text)
    assert any("searchable" in c for c in got) and any("scroll" in c for c in got)


def test_r1_citing_ac10_does_not_cover_ac1(world):
    steward, gh = world["steward"], world["gh"]
    body = "WGT-F002 picker.\n" + "\n".join(f"- the picker must do thing number {w}" for w in
                                              "one two three four five six seven eight nine ten".split())
    out = intake(steward, key="k1", text=body)
    assert len(out["criteria"]) == 10
    ac10 = [c for c in out["criteria"] if c.endswith(".ac10")][0]
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = ac10
    complete(steward, "dt_k1", "done #41")
    uncovered = {f["detail"]["criterion"] for f in steward.store.findings() if f["kind"] == "CRITERION_UNCOVERED"}
    assert out["criteria"][0] in uncovered and ac10 not in uncovered and len(uncovered) == 9


def test_r1_approvals_must_be_explicit_references():
    assert S.approval_refs([True, "yes", "no", 1, "dlg_abc123", "scope:zgh.release"]) == ["dlg_abc123",
                                                                                          "scope:zgh.release"]
    assert S.approval_refs("no") == [] and S.approval_refs(True) == []


def test_r1_retirement_is_only_what_the_release_owner_recorded(zgh):
    root, steward = zgh
    gone = candidate(root, "retire2", {"tests/album.test.cjs": None, "tests/forward.test.cjs": None})
    steward.on_intake(source="chatgpt", request_key="r", task_ref="dt_r", target="hp/zgh",
                      text="Retire ZGH-F004 but keep ZGH-F001 exactly as is",
                      metadata={"trace": {"repo": "acme/zgh", "change_kind": "retire", "feature": "ZGH-F004",
                                          "approvals": ["approval:nonexistent"]}})
    assert set(steward.check_release("acme/zgh", gone)["withheld"]) == {"ZGH-F001", "ZGH-F004"}
    steward.store.record_retirement("acme/zgh", "ZGH-F004", "dlg_owner_42", "release-owner", 0)
    result = steward.check_release("acme/zgh", gone)
    assert "ZGH-F004" in result["retired"] and result["withheld"] == ["ZGH-F001"]


def test_r1_reflog_style_refs_resolve_instead_of_mass_removal(zgh):
    root, steward = zgh
    candidate(root, "c1", {"README.md": "x\n"})
    result = steward.check_release("acme/zgh", "c1@{0}")
    assert result.get("error") is None
    assert [f["kind"] for f in result["findings"]] == ["MISSING_QA_EVIDENCE"]


def test_r1_git_read_failure_is_an_error_not_a_verdict(zgh, monkeypatch):
    root, steward = zgh
    head = candidate(root, "c2", {"README.md": "y\n"})

    def broken(*a, **k):
        raise S.GitReadError("timeout")
    monkeypatch.setattr(S, "git_show", broken)
    result = steward.check_release("acme/zgh", head)
    assert result["error"] == "CHECK_FAILED" and result["findings"] == []


def test_r1_a_recurring_regression_reopens(zgh):
    root, steward = zgh
    broken = candidate(root, "b1", {"tests/album.test.cjs": None})
    steward.check_release("acme/zgh", broken)
    fixed = candidate(root, "f1", {"README.md": "z\n"})
    steward.check_release("acme/zgh", fixed)
    assert "TEST_REMOVED" not in kinds(steward, "proposed")
    steward.check_release("acme/zgh", broken)
    assert "TEST_REMOVED" in kinds(steward, "proposed")
    assert "ZGH-F004" in steward.report()["withheld_features"]


def test_r1_accepted_release_is_pinned_to_a_sha(zgh):
    root, steward = zgh
    git(root, "branch", "-f", "rel", "vc380")
    steward.accept_release("acme/zgh", "rel", "owner")
    git(root, "checkout", "-q", "rel")
    (root / "tests/album.test.cjs").unlink()
    git(root, "commit", "-qam", "advance the branch, dropping the test")
    result = steward.check_release("acme/zgh", "rel")      # base is the pinned SHA, not the moved branch
    assert "TEST_REMOVED" in {f["kind"] for f in result["findings"]}
    with pytest.raises(ValueError):
        steward.store.accept_release("acme/zgh", "main", "owner", 0)


def test_r1_pr_bodies_never_reach_findings_and_oversize_detail_stays_json(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="k1", text="Fix WGT-F002 picker")
    gh.prs[41] = {"state": "closed", "merged": False, "head_sha": "b" * 40, "merge_sha": None,
                  "files": ["app/routes/picker.js"], "body": "customer Nguyen PIN: 4321 " + "x" * 20000}
    complete(steward, "dt_k1", "done #41")
    raw = b"".join(p.read_bytes() for p in world["tmp"].glob("steward.db*"))
    assert b"4321" not in raw and b"Nguyen" not in raw
    assert all(isinstance(f["detail"], dict) for f in steward.store.findings())
    huge = S._finding_body({"a": "y" * 20000, "b": 1})
    assert json.loads(huge)["truncated"] is True and json.loads(huge)["b"] == 1


def test_r1_redaction_catches_words_between_keyword_and_value():
    assert "4321" not in S.redact("PIN code: 4321")
    assert "hunter2" not in S.redact("the admin password is hunter2")


def test_r1_receipt_and_criteria_are_atomic(world, monkeypatch):
    steward = world["steward"]
    intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable")
    real = S.StewardStore._criteria_tx

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(S.StewardStore, "_criteria_tx", staticmethod(boom))
    with pytest.raises(sqlite3.OperationalError):
        steward.store.add_receipt(steward.store.intent_by_task("dt_k1")["intent_id"], source="chatgpt",
                                  request_key="f1", task_ref=None, preview="p", sha="s", kind="amendment",
                                  now=1.0, criteria=["- must scroll"])
    monkeypatch.setattr(S.StewardStore, "_criteria_tx", staticmethod(real))
    # nothing half-written: the retry is NOT treated as a replay
    out = steward.on_amendment(source="chatgpt", request_key="f1", amends="dt_k1",
                               text="- the picker must scroll")
    assert out.get("replayed") is None and len(out["criteria"]) == 1


def test_r1_amendment_during_evaluation_keeps_it_pending(world, monkeypatch):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    real = steward._criteria_coverage

    def racing(*a, **k):
        steward.on_amendment(source="chatgpt", request_key="late", amends="dt_k1",
                             text="- the picker must remember the last group")
        return real(*a, **k)
    monkeypatch.setattr(steward, "_criteria_coverage", racing)
    result = complete(steward, "dt_k1", "done #41")
    assert result.get("superseded") is True
    assert steward.store.intent_by_task("dt_k1")["evaluated_at"] is None
    monkeypatch.setattr(steward, "_criteria_coverage", real)
    steward.run_cycle()
    assert "CRITERION_UNCOVERED" in kinds(steward)


def test_r1_orphan_keeps_its_declared_acceptance(world):
    steward = world["steward"]
    steward.on_intake(source="chatgpt", request_key="o1", task_ref=None, target="hp/x",
                      text="Additional requirements",
                      metadata={"trace": {"amends": "dt_none", "acceptance": ["album must keep all photos",
                                                                              "caption must stay"]}})
    orphan = steward.store.orphans()[0]
    assert orphan["criteria"] == ["album must keep all photos", "caption must stay"]
    many = [f"criterion number {n} must hold " + "x" * 200 for n in range(300)]
    steward.on_amendment(source="chatgpt", request_key="o2", amends="dt_none", text="more", acceptance=many)
    assert len([o for o in steward.store.orphans() if len(o["criteria"]) == 300]) == 1


def test_r1_amending_task_evidence_is_used(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    complete(steward, "dt_k1", "done #41")
    follow = steward.on_amendment(source="chatgpt", request_key="f", amends="dt_k1",
                                  text="- picker must remember the group", task_ref="dt_k2")
    complete(steward, "dt_k1", "done #41")
    assert "CRITERION_UNCOVERED" in kinds(steward, "proposed")
    complete(steward, "dt_k2", f"done; {follow['criteria'][0]} covered by tests/picker.test.js")
    assert "CRITERION_UNCOVERED" not in kinds(steward, "proposed")


def test_r1_lease_has_no_reentry_and_stale_runs_cannot_move_cursors(world):
    steward, clock = world["steward"], world["clock"]
    assert steward.store.acquire_lease("reconcile", "h1", 60, clock())
    assert not steward.store.acquire_lease("reconcile", "h1", 60, clock())     # same holder: no re-entry
    assert steward.run_cycle()["status"] == "skipped_overlap"
    assert steward.store.set_cursor("scan:direct", {"ts": 1}, lease=("reconcile", "other"), now=clock()) is False
    assert steward.store.set_cursor("scan:direct", {"ts": 1}, lease=("reconcile", "h1"), now=clock()) is True


def test_r1_scanner_does_not_advance_past_a_failed_settlement(world, monkeypatch):
    steward = world["steward"]
    tid = add_direct(world, "k1", "Fix WGT-F002 picker")
    intake(steward, key="k1", text="WGT-F002 picker", task_ref=tid)
    monkeypatch.setattr(steward, "on_task_settled", lambda *a, **k: {"failed": True})
    steward.run_cycle()
    assert steward.store.cursor("scan:direct") == {}
    monkeypatch.undo()
    steward.run_cycle()
    assert steward.store.cursor("scan:direct").get("id") == tid


def test_r1_supervise_intake_sees_every_step(world):
    steward = world["steward"]
    out = steward.on_intake(source="mcp:supervise", request_key="s", task_ref="dt_s", target="hp/x",
                            text="\n".join(["Fix WGT-F002", "- picker must scroll", "- picker must search"]),
                            title=None, metadata={})
    assert len(out["criteria"]) == 2


def test_r1_invalid_specguard_config_never_stops_the_controller(caplog):
    from terminal_mcp.config import _safe_specguard_config
    cfg = _safe_specguard_config({"specguard": {"enabled": True, "interval_seconds": 0}})
    assert cfg.enabled is False


def test_r1_dispatch_attempts_are_bounded_even_when_submit_fails(world):
    steward = world["steward"]
    steward.config.mode = "propose"
    for n in range(30):
        steward.store.upsert_finding(f"MISSED_SPEC_UPDATE:x{n}", "MISSED_SPEC_UPDATE", intent_id=None,
                                     task_ref=None, feature_id=None, repo=None, detail={}, now=1.0)
    attempts = []

    def failing(**kw):
        attempts.append(kw)
        raise RuntimeError("down")
    steward.muse_submit = failing
    steward._dispatch_gaps(limit=20)
    assert len(attempts) == 20


# =============================================================================
# Independent review round 2 (Codex) regressions
# =============================================================================

def test_r2_an_orphan_muse_row_does_not_stop_the_scan(world):
    steward, muse = world["steward"], world["muse"]
    muse.submit("follow-up", title="t", source="chatgpt", idempotency_key="m-o",
                context=json.dumps({"trace": {"amends": "dt_never"}}))
    later = muse.submit("Fix WGT-F003 albums", title="albums", source="chatgpt", idempotency_key="m-2")
    steward.run_cycle()
    steward.run_cycle()
    assert steward.store.intent_by_task(later["id"]) is not None
    assert steward.store.cursor("scan:muse").get("id") == later["id"]
    assert len(steward.store.orphans()) == 1


def test_r2_retiring_a_criterion_does_not_wedge_evaluation(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable\n- picker must scroll")
    steward.store.retire_criterion(out["criteria"][1], "dlg_owner_42", 0)
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    assert complete(steward, "dt_k1", "done #41")["evaluated"] is True
    with pytest.raises(ValueError):
        steward.store.retire_criterion(out["criteria"][0], "no", 0)


def test_r2_amendment_settling_first_does_not_own_the_completion(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable")
    follow = steward.on_amendment(source="chatgpt", request_key="f", amends="dt_k1",
                                  text="- picker must remember the group", task_ref="dt_k2")
    complete(steward, "dt_k2", "could not finish", outcome="FAILED")
    intent = steward.store.intent_by_task("dt_k1")
    assert intent["completed_at"] is None and intent["outcome"] is None
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = f"{out['criteria'][0]} {follow['criteria'][0]}"
    complete(steward, "dt_k1", "TMCP-DONE #41")
    intent = steward.store.intent_by_task("dt_k1")
    assert intent["outcome"] == "DONE" and "CRITERION_UNCOVERED" not in kinds(steward, "proposed")


def test_r2_a_settlement_during_evaluation_keeps_it_pending(world, monkeypatch):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable")
    follow = steward.on_amendment(source="chatgpt", request_key="f", amends="dt_k1",
                                  text="- picker must remember the group", task_ref="dt_k2")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    real = steward._criteria_coverage

    def racing(*a, **k):
        steward.store.record_settlement(steward.store.intent_by_task("dt_k1")["intent_id"], "dt_k2", "DONE", 2.0,
                                        f"{follow['criteria'][0]} covered", 2.0)
        return real(*a, **k)
    monkeypatch.setattr(steward, "_criteria_coverage", racing)
    assert complete(steward, "dt_k1", "done #41").get("superseded") is True
    monkeypatch.setattr(steward, "_criteria_coverage", real)
    steward.run_cycle()
    assert "CRITERION_UNCOVERED" not in kinds(steward, "proposed")


def test_r2_amending_task_finishing_later_is_read_by_the_scan(world):
    steward, gh = world["steward"], world["gh"]
    tid = add_direct(world, "k1", "WGT-F002 picker", reason="TMCP-DONE #41")
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable", task_ref=tid)
    follow = steward.on_amendment(source="chatgpt", request_key="f", amends=tid,
                                  text="- picker must remember the group", task_ref="dt_00000000000000k2")
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    steward.run_cycle()
    assert "CRITERION_UNCOVERED" in kinds(steward, "proposed")
    time.sleep(0.01)
    add_direct(world, "k2", "follow-up", reason=f"TMCP-DONE {follow['criteria'][0]} tests/picker.test.js")
    steward.run_cycle()
    assert "CRITERION_UNCOVERED" not in kinds(steward, "proposed")


def test_r2_reaccepting_an_older_release_makes_it_current(zgh):
    root, steward = zgh
    a = git(root, "rev-parse", "vc380")
    b = candidate(root, "rel-b", {"README.md": "b\n"})
    steward.clock.now += 1
    steward.accept_release("acme/zgh", b, "owner")
    steward.clock.now += 1
    steward.accept_release("acme/zgh", a, "owner")      # rollback to A
    assert steward.store.last_release("acme/zgh") == a


def test_r2_a_missing_tree_object_is_an_error_not_an_absence(zgh, monkeypatch):
    root, steward = zgh
    head = candidate(root, "c9", {"README.md": "q\n"})
    import subprocess
    real_run = subprocess.run

    def flaky(argv, *a, **k):
        if "ls-tree" in argv and "tests/album.test.cjs" in argv:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: bad tree object")
        return real_run(argv, *a, **k)
    monkeypatch.setattr(subprocess, "run", flaky)
    result = steward.check_release("acme/zgh", head)
    assert result["error"] == "CHECK_FAILED" and result["findings"] == []


def test_r2_check_budget_is_enforced_inside_a_feature(zgh, monkeypatch):
    root, steward = zgh
    head = candidate(root, "c10", {"README.md": "r\n"})
    ticks = iter(range(0, 100000, 50))
    monkeypatch.setattr(S.time, "monotonic", lambda: float(next(ticks)))
    assert S.check_candidate(root, "vc380", head, budget_seconds=120)["error"] == "CHECK_BUDGET_EXCEEDED"


def test_r2_an_oversized_inventory_is_refused_not_truncated(zgh):
    root, steward = zgh
    inv = json.loads((root / ".projectflow/feature_inventory.json").read_text())
    inv["features"]["ZGH-F004"]["tests"] = [{"path": "tests/album.test.cjs", "name": f"t{n}"} for n in range(201)]
    git(root, "checkout", "-q", "-B", "huge", "vc380")
    (root / ".projectflow/feature_inventory.json").write_text(json.dumps(inv))
    git(root, "commit", "-qam", "huge inventory")
    assert S.check_candidate(root, "huge", "huge")["error"] == "INVENTORY_TOO_LARGE"


def test_r2_sensitive_request_keys_and_contact_details_are_not_stored(world):
    steward = world["steward"]
    steward.on_intake(source="chatgpt", request_key="token=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                      task_ref="dt_s1", target="hp/x",
                      text="WGT-F002 call the customer at 0912 345 678 or a.b@example.com",
                      title=None, metadata={})
    steward.on_amendment(source="chatgpt", request_key="password=hunter22", amends="dt_none", text="x")
    raw = b"".join(p.read_bytes() for p in world["tmp"].glob("steward.db*"))
    for needle in (b"ghp_abcdefghij", b"hunter22", b"0912 345 678", b"a.b@example.com"):
        assert needle not in raw, needle
    again = steward.on_intake(source="chatgpt", request_key="token=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                              task_ref="dt_s1", target="hp/x", text="WGT-F002 call", title=None, metadata={})
    assert again["replayed"] is True


def test_r2_muse_context_acceptance_survives_an_empty_column(world):
    steward, muse = world["steward"], world["muse"]
    task = muse.submit("Fix WGT-F003 albums", title="albums", source="chatgpt", idempotency_key="m-a",
                       context=json.dumps({"acceptance": ["albums must keep every photo"]}))
    steward.run_cycle()
    texts = [c["text"] for c in steward.store.criteria_of(steward.store.intent_by_task(task["id"])["intent_id"])]
    assert "albums must keep every photo" in texts


def test_r2_stale_audit_paginates(world):
    steward, clock = world["steward"], world["clock"]
    for n in range(5):
        intake(steward, key=f"s{n}", text=f"WGT-F00{n} thing {n}")
    clock.now += 20 * 86400
    seen = set()
    for _ in range(3):
        steward._integrity_audit(clock.now + 60, 2)
        seen |= {f["intent_id"] for f in steward.store.findings() if f["kind"] == "STALE_INTENT"}
    assert len(seen) == 5


def test_r2_dispatch_reaches_actionable_findings_behind_informational_ones(world):
    steward = world["steward"]
    steward.config.mode = "propose"
    for n in range(600):
        steward.store.upsert_finding(f"UNTRACED_TASK:u{n}", "UNTRACED_TASK", intent_id=None, task_ref=None,
                                     feature_id=None, repo=None, detail={}, now=1.0)
    steward.store.upsert_finding("MISSED_SPEC_UPDATE:z", "MISSED_SPEC_UPDATE", intent_id=None, task_ref=None,
                                 feature_id=None, repo=None, detail={}, now=2.0)
    sent = []
    steward.muse_submit = lambda **kw: sent.append(kw) or {"id": "muse_1"}
    steward._dispatch_gaps(limit=20)
    assert [k["idempotency_key"] for k in sent] == ["steward:MISSED_SPEC_UPDATE:z"]


def test_r2_lease_lost_mid_run_stops_without_writing(world, monkeypatch):
    steward = world["steward"]
    for n in range(3):
        add_direct(world, f"l{n}", "x")
    monkeypatch.setattr(steward.store, "renew_lease", lambda *a, **k: False)
    run = steward.run_cycle()
    assert run["status"] == "lease_lost"


def test_r2_lease_ownership_uses_the_injected_clock(world):
    steward, clock = world["steward"], world["clock"]
    assert steward.store.acquire_lease("reconcile", "h", 60, clock())
    assert steward.store.set_cursor("x", {"a": 1}, lease=("reconcile", "h"), now=clock())
    assert not steward.store.set_cursor("x", {"a": 2}, lease=("reconcile", "h"), now=clock() + 61)


def test_r2_supervisor_event_dropped_on_a_full_queue_is_recovered_by_the_timer(world):
    import queue
    steward, gh = world["steward"], world["gh"]
    tid = add_direct(world, "w1", "WGT-F002 picker", reason="TMCP-DONE #41")
    out = intake(steward, key="w1", text="WGT-F002 picker.\n- picker must be searchable", task_ref=tid)
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    gh.prs[41]["body"] = out["criteria"][0]
    steward._settle_queue = queue.Queue(maxsize=1)
    steward._settle_queue.put(("other", "DONE", 1.0, ""))
    steward._worker = type("Alive", (), {"is_alive": lambda self: True})()
    assert steward.settle_async(tid, outcome="DONE", completed_at=1.0, reason="TMCP-DONE #41") is False
    assert steward.store.intent_by_task(tid)["completed_at"] is None
    steward.run_cycle()
    assert steward.store.intent_by_task(tid)["completed_at"] is not None
    assert "PROPOSED_STATUS" in kinds(steward)


def test_r2_mcp_app_wires_the_supervisor_to_the_async_path():
    import inspect
    from terminal_mcp import mcp_app
    src = inspect.getsource(mcp_app)
    assert "direct_tasks.on_settled = lambda task: spec_steward.settle_async(" in src
    assert "spec_steward.on_task_settled(" not in src


# =============================================================================
# Independent review round 3 (Codex) regressions
# =============================================================================

@pytest.mark.parametrize("bad", [{"interval_seconds": float("inf")}, {"interval_seconds": None},
                                 {"repos": 7}, {"mode": ["x"]}])
def test_r3_any_malformed_specguard_section_leaves_it_off(bad):
    from terminal_mcp.config import _safe_specguard_config
    assert _safe_specguard_config({"specguard": {"enabled": True, **bad}}).enabled is False


def test_r3_interrupted_duplicate_merge_is_repaired_by_the_scan(world, monkeypatch):
    steward, muse = world["steward"], world["muse"]
    root = intake(steward, key="a", text="Fix WGT-F001 duplicate auto reply.\n- the bot must reply once",
                  impact={"module": ["autobot"]})
    real = steward.on_amendment

    def crash(**kw):
        raise RuntimeError("power cut")
    monkeypatch.setattr(steward, "on_amendment", crash)
    task = muse.submit("WGT-F001 Auto Bot trả lời trùng.\n- reply must not be blocked by Forward",
                       title="autobot", source="chatgpt", idempotency_key="m-dup",
                       context=json.dumps({"trace": {"repo": REPO, "impact": {"module": ["autobot"]}}}))
    out = steward.on_intake(source="chatgpt->muse", request_key=f"muse:{task['id']}", task_ref=task["id"],
                            target=f"muse/{task['id']}", text=task["prompt"], title="autobot",
                            metadata={"context": json.dumps({"trace": {"repo": REPO,
                                                                       "impact": {"module": ["autobot"]}}})})
    assert out.get("error") == "RuntimeError"                  # the merge really was interrupted
    texts = [c["text"] for c in steward.store.criteria_of(root["intent_id"])]
    assert not any("blocked by Forward" in t for t in texts)
    monkeypatch.setattr(steward, "on_amendment", real)
    steward.run_cycle()
    texts = [c["text"] for c in steward.store.criteria_of(root["intent_id"])]
    assert any("blocked by Forward" in t for t in texts)


def test_r3_unknown_features_are_capped(world):
    steward = world["steward"]
    out = steward.on_intake(source="chatgpt", request_key="f", task_ref="dt_f", target="hp/x", text="x",
                            title=None, metadata={"trace": {"feature": [f"WGT-F{n:03d}" for n in range(100, 400)]}})
    assert len(out["feature_ids"]) == 20


def test_r3_long_criteria_stay_distinct_and_overflow_is_loud():
    base = "the export must include " + "y" * 1200
    got = S.extract_criteria("", [base + " A", base + " B"])
    assert len(got) == 2 and got[0] != got[1] and S.criterion_sha(got[0]) != S.criterion_sha(got[1])
    with pytest.raises(ValueError):
        S.extract_criteria("", [f"c{n} must hold" for n in range(S.MAX_CRITERIA + 1)])


def test_r3_a_late_committed_muse_row_behind_the_cursor_is_still_traced(world):
    steward, muse = world["steward"], world["muse"]
    first = muse.submit("Fix WGT-F003 albums", title="a", source="chatgpt", idempotency_key="m-1")
    steward.run_cycle()
    # a writer stamped its time before the cursor moved, committed after
    late = muse.submit("Fix WGT-F002 picker", title="b", source="chatgpt", idempotency_key="m-late")
    connection = sqlite3.connect(muse.path)
    cursor_ts = steward.store.cursor("scan:muse")["ts"]
    connection.execute("UPDATE muse_tasks SET updated_at = ? WHERE id = ?", (cursor_ts - 5, late["id"]))
    connection.commit()
    connection.close()
    steward.run_cycle()
    assert steward.store.intent_by_task(late["id"]) is not None


def test_r3_credentials_in_provenance_are_never_stored(world):
    steward = world["steward"]
    steward.on_intake(source="password=hunter22", request_key="k", task_ref="dt_p", target="hp/x", text="x",
                      title=None, metadata={"trace": {"change_kind": "token=ghp_abcdefghijklmnopqrstuvwxyz0123"}})
    raw = b"".join(p.read_bytes() for p in world["tmp"].glob("steward.db*"))
    assert b"hunter22" not in raw and b"ghp_abcdefghij" not in raw
    assert steward.store.intent_by_task("dt_p")["change_kind"] == "unknown"


def test_r3_a_malformed_muse_row_cannot_starve_later_rows(world, monkeypatch):
    steward, muse = world["steward"], world["muse"]
    bad = muse.submit("x", title="bad", source="chatgpt", idempotency_key="m-bad",
                      context=json.dumps({"trace": {"features": 42}}))
    good = muse.submit("Fix WGT-F003 albums", title="good", source="chatgpt", idempotency_key="m-good")
    real = steward.on_intake

    def broken(**kw):
        if kw.get("task_ref") == bad["id"]:
            return {"recorded": False, "error": "TypeError"}
        return real(**kw)
    monkeypatch.setattr(steward, "on_intake", broken)
    for _ in range(4):
        steward.run_cycle()
    assert steward.store.intent_by_task(good["id"]) is not None
    assert "INTAKE_FAILED" in kinds(steward)
    monkeypatch.setattr(steward, "on_intake", real)
    out = steward.on_intake(source="chatgpt->muse", request_key="m-x", task_ref="muse_x", target="muse/x",
                            text="y", title=None, metadata={"context": json.dumps({"trace": {"features": 42}})})
    assert out["recorded"] is True                       # malformed trace fields are ignored, not fatal


def test_r3_event_driven_muse_intake_reads_acceptance_inside_a_context_string(world):
    steward = world["steward"]
    out = steward.on_intake(source="chatgpt->muse", request_key="m1", task_ref="muse_1", target="muse/1",
                            text="Fix WGT-F003", title=None,
                            metadata={"context": json.dumps({"acceptance": ["Preserve all existing albums"]})})
    texts = [c["text"] for c in steward.store.criteria_of(out["intent_id"])]
    assert texts == ["Preserve all existing albums"]


def test_r3_trailing_pipe_is_optional_in_the_matrix():
    with_pipe = S.parse_feature_matrix("| WGT-F001 Picker | VERIFIED |\n", "WGT-F")
    without = S.parse_feature_matrix("| WGT-F001 Picker | VERIFIED\n", "WGT-F")
    assert with_pipe["WGT-F001"].status_text == without["WGT-F001"].status_text == "VERIFIED"


def test_r3_a_retired_criterion_asked_for_again_is_reinstated(world):
    steward = world["steward"]
    out = intake(steward, key="k1", text="WGT-F002 picker.\n- picker must be searchable")
    steward.store.retire_criterion(out["criteria"][0], "dlg_owner_42", 0)
    again = steward.on_amendment(source="chatgpt", request_key="again", amends="dt_k1",
                                 text="- picker must be searchable")
    assert again["criteria"] == out["criteria"]
    assert [c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"])] == out["criteria"]


# =============================================================================
# Independent review round 4 (Codex) regressions
# =============================================================================

def test_r4_json_quoted_credentials_are_redacted():
    for text in ('{"password":"hunter22"}', "{'pin': 4321}", 'token="abcd1234efgh"', '"api_key": "zzzsecret"'):
        out = S.redact(text)
        for needle in ("hunter22", "4321", "abcd1234efgh", "zzzsecret"):
            assert needle not in out, (text, out)


def test_r4_redaction_does_not_merge_distinct_criteria():
    got = S.extract_criteria("", ["Support token ab12cd34", "Support token ef56gh78"])
    assert len(got) == 2 and all("ab12cd34" not in g and "ef56gh78" not in g for g in got)
    # r24: a plain word after a credential noun is prose, not a secret
    assert S.extract_criteria("", ["Support token refresh", "Support token revocation"]) == [
        "Support token refresh", "Support token revocation"]


def test_r4_deeply_nested_muse_context_cannot_stall_the_scan(world):
    steward, muse = world["steward"], world["muse"]
    bad = muse.submit("x", title="bad", source="chatgpt", idempotency_key="m-deep",
                      context="[" * 1100 + "]" * 1100)
    good = muse.submit("Fix WGT-F003 albums", title="good", source="chatgpt", idempotency_key="m-ok")
    for _ in range(4):
        steward.run_cycle()
    assert steward.store.intent_by_task(good["id"]) is not None
    assert steward.store.intent_by_task(bad["id"]) is not None or "INTAKE_FAILED" in kinds(steward)


def test_r4_json_list_acceptance_strings_become_separate_criteria(world):
    steward = world["steward"]
    out = steward.on_intake(source="chatgpt->muse", request_key="m1", task_ref="muse_1", target="muse/1",
                            text="Fix WGT-F003", title=None,
                            metadata={"acceptance": '["Preserve albums", "Preserve favorites"]'})
    texts = sorted(c["text"] for c in steward.store.criteria_of(out["intent_id"]))
    assert texts == ["Preserve albums", "Preserve favorites"]


def test_r4_nested_context_trace_acceptance_is_merged_with_a_top_level_trace(world):
    steward = world["steward"]
    out = steward.on_intake(source="chatgpt->muse", request_key="m2", task_ref="muse_2", target="muse/2",
                            text="Fix WGT-F003", title=None,
                            metadata={"trace": {"repo": REPO},
                                      "context": json.dumps({"trace": {"acceptance": ["Preserve albums"]}})})
    assert [c["text"] for c in steward.store.criteria_of(out["intent_id"])] == ["Preserve albums"]


def test_r4_outer_pipes_are_optional_in_the_matrix():
    a = S.parse_feature_matrix("| WGT-F001 Picker | VERIFIED |\n", "WGT-F")
    b = S.parse_feature_matrix("WGT-F001 Picker | VERIFIED\n", "WGT-F")
    assert a["WGT-F001"].status_text == b["WGT-F001"].status_text == "VERIFIED"
    assert S.parse_feature_matrix("WGT-F001 is mentioned in prose\n", "WGT-F") == {}


def test_r4_lookback_pages_through_a_busy_window(world):
    steward = world["steward"]
    add_direct(world, "seed", "seed")
    steward.run_cycle()
    cursor_ts = steward.store.cursor("scan:direct")["ts"]
    late = [add_direct(world, f"late{n}", f"thing {n}") for n in range(260)]
    connection = sqlite3.connect(world["direct"].path)
    for n, task_id in enumerate(late):          # committed behind the cursor
        connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?",
                           (cursor_ts - 100 + n * 0.01, task_id))
    connection.commit()
    connection.close()
    steward.config.budget_seconds = 300
    steward.run_cycle()
    untraced = {f["task_ref"] for f in steward.store.findings(limit=1000) if f["kind"] == "UNTRACED_TASK"}
    assert set(late) <= untraced


def test_r4_daily_sweep_traces_a_row_far_behind_the_cursor(world):
    steward, muse = world["steward"], world["muse"]
    muse.submit("seed", title="s", source="chatgpt", idempotency_key="seed2")
    steward.run_cycle()
    late = muse.submit("Fix WGT-F002 picker", title="late", source="chatgpt", idempotency_key="far")
    connection = sqlite3.connect(muse.path)
    connection.execute("UPDATE muse_tasks SET updated_at = ? WHERE id = ?",
                       (steward.store.cursor("scan:muse")["ts"] - 86400, late["id"]))
    connection.commit()
    connection.close()
    steward.run_cycle()
    assert steward.store.intent_by_task(late["id"]) is None          # outside the look-back window
    steward.run_cycle(kind="daily")
    assert steward.store.intent_by_task(late["id"]) is not None


def test_r4_real_supervise_call_passes_every_step_to_specguard(world):
    from tests.test_issue118_durable_start import build
    tools, controller, _ = build(world["tmp"] / "ingress-steps")
    controller.statuses["codex"] = [{"state": "IDLE", "agent_type": "codex", "exists": True, "node_id": "macbook"}]
    controller.tails["codex"] = "› "
    controller.send_result = {"delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                              "agent_type": "codex", "enter_count": 1, "submission_id": "sub-1"}
    tools.spec_steward = world["steward"]
    out = tools.turn(action="supervise", target="codex", text="Fix WGT-F002 picker", idempotency_key="steps1",
                     args={"steps": ["- the picker must scroll on mobile"], "trace": {"repo": REPO}})
    texts = [c["text"] for c in world["steward"].store.criteria_of(out["steward"]["intent_id"])]
    assert any("scroll on mobile" in t for t in texts)


def test_r4_a_real_takeover_stops_the_slow_run(world):
    import threading
    steward, gh, clock = world["steward"], world["gh"], world["clock"]
    tid = add_direct(world, "slow", "WGT-F002 picker", reason="TMCP-DONE #41")
    intake(steward, key="slow", text="WGT-F002 picker", task_ref=tid)
    gh.prs[41] = merged_pr(41, ["app/routes/picker.js", "docs/REQUIREMENTS.md"])
    entered, release = threading.Event(), threading.Event()
    real = gh.__call__

    def slow(repo, number):
        entered.set()
        release.wait(5)
        return real(repo, number)
    steward.pr_resolver = slow
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("a", steward.run_cycle()))
    worker.start()
    assert entered.wait(5)
    clock.now += steward._lease_ttl() + 1           # run A's lease expires while it waits on GitHub
    other = S.SpecSteward(steward.store, steward.config, direct_db=steward.direct_db, muse_db=steward.muse_db,
                          pr_resolver=real, clock=clock)
    assert other.run_cycle()["status"] == "ok"      # B takes over and finishes
    cursor_b = steward.store.cursor("scan:direct")
    release.set()
    worker.join(10)
    assert result["a"]["status"] in ("lease_lost", "ok")
    assert steward.store.cursor("scan:direct") == cursor_b   # A never moved B's progress back


# =============================================================================
# Independent review round 5 (Codex) regressions
# =============================================================================

def test_r5_more_credential_spellings_are_redacted():
    for text, needle in (('{"client_secret":"hunter22"}', "hunter22"), ('{"password":"abc\\"hunter22"}', "hunter22"),
                         ('{"db_password": "pw9x"}', "pw9x"), ("github_token=ghx1234", "ghx1234")):
        assert needle not in S.redact(text), text


def test_r5_both_trace_acceptance_lists_reach_specguard(world):
    from tests.test_issue118_durable_start import build
    tools, controller, _ = build(world["tmp"] / "ingress-acc")
    controller.statuses["codex"] = [{"state": "IDLE", "agent_type": "codex", "exists": True, "node_id": "macbook"}]
    controller.tails["codex"] = "› "
    controller.send_result = {"delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                              "agent_type": "codex", "enter_count": 1, "submission_id": "sub-1"}
    tools.spec_steward = world["steward"]
    out = tools.turn(action="supervise", target="codex", text="Fix WGT-F003", idempotency_key="acc1",
                     metadata={"trace": {"acceptance": ["Preserve albums"]}},
                     args={"trace": {"repo": REPO, "acceptance": ["Preserve favorites"]}})
    texts = sorted(c["text"] for c in world["steward"].store.criteria_of(out["steward"]["intent_id"]))
    assert texts == ["Preserve albums", "Preserve favorites"]


def test_r5_indented_tables_parse():
    got = S.parse_feature_matrix("  | WGT-F001 Picker | VERIFIED |\n", "WGT-F")
    assert got["WGT-F001"].status_text == "VERIFIED"


def test_r5_sweep_keeps_cycling_under_heavy_inflow(world):
    steward = world["steward"]
    steward.config.daily_batch_limit = 5
    base = time.time() - 14 * 3600
    seeds = [add_direct(world, f"seed{n}", f"seed {n}") for n in range(12)]
    connection = sqlite3.connect(world["direct"].path)
    for n, ref in enumerate(seeds):
        connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + n * 3600, ref))
    connection.commit()
    steward.run_cycle()
    steward.run_cycle(kind="daily")
    late = add_direct(world, "late", "late thing")        # committed far behind every cursor
    connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + 2 * 3600 + 1, late))
    connection.commit()
    connection.close()
    for day in range(3):                      # every day more new rows than one sweep batch
        for n in range(12):
            add_direct(world, f"d{day}-{n}", f"new {day} {n}")
        steward.run_cycle()
        steward.run_cycle(kind="daily")
    untraced = {f["task_ref"] for f in steward.store.findings(limit=5000) if f["kind"] == "UNTRACED_TASK"}
    assert late in untraced


def test_r5_redaction_stays_linear_on_long_words():
    import time
    start = time.monotonic()
    S.redact("a" * 200_000 + " passwordish" + "b" * 100_000)
    assert time.monotonic() - start < LINEAR_BUDGET_S


# =============================================================================
# Independent review round 6 (Codex) regressions
# =============================================================================

def test_r6_long_prefixed_token_keys_are_redacted():
    assert "hunter22" not in S.redact('{"production_service_account_token":"hunter22"}')


def test_r6_an_empty_args_acceptance_never_drops_metadata_acceptance(world):
    from tests.test_issue118_durable_start import build
    tools, controller, _ = build(world["tmp"] / "ingress-acc2")
    controller.statuses["codex"] = [{"state": "IDLE", "agent_type": "codex", "exists": True, "node_id": "macbook"}]
    controller.tails["codex"] = "› "
    controller.send_result = {"delivery_state": "SUBMIT_CONFIRMED", "enter_sent": True,
                              "agent_type": "codex", "enter_count": 1, "submission_id": "sub-1"}
    tools.spec_steward = world["steward"]
    out = tools.turn(action="supervise", target="codex", text="Fix WGT-F003", idempotency_key="acc2",
                     metadata={"trace": {"acceptance": ["Preserve albums"]}},
                     args={"trace": {"repo": REPO, "acceptance": []}})
    texts = [c["text"] for c in world["steward"].store.criteria_of(out["steward"]["intent_id"])]
    assert texts == ["Preserve albums"]


def test_r6_bracket_prefixed_criteria_are_plain_text(world):
    assert S._merge_acceptance(["[UI] Preserve albums"]) == ["[UI] Preserve albums"]
    assert S._merge_acceptance("[UI] Preserve albums") == ["[UI] Preserve albums"]
    out = world["steward"].on_intake(source="chatgpt", request_key="br", task_ref="dt_br", target="hp/x",
                                     text="Fix WGT-F003", title=None,
                                     metadata={"trace": {"repo": REPO, "acceptance": ["[UI] Preserve albums"]}})
    assert out["recorded"] is True


def test_r6_a_failing_sweep_row_cannot_starve_an_older_one(world, monkeypatch):
    steward = world["steward"]
    steward.config.daily_batch_limit = 1
    base = time.time() - 14 * 3600
    seeds = [add_direct(world, f"s{n}", f"seed {n}") for n in range(6)]
    connection = sqlite3.connect(world["direct"].path)
    for n, ref in enumerate(seeds):
        connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + n * 3600, ref))
    connection.commit()
    steward.run_cycle()
    older = add_direct(world, "older", "older late")
    newer = add_direct(world, "newer", "newer late, always fails")
    connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + 3600 + 1, older))
    connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + 2 * 3600 + 1, newer))
    connection.commit()
    connection.close()
    real = steward._process_row

    def flaky(source, item, id_col, holder):
        if item[id_col] == newer:
            raise RuntimeError("bad row")
        return real(source, item, id_col, holder)
    monkeypatch.setattr(steward, "_process_row", flaky)
    for _ in range(6):
        steward.run_cycle(kind="daily")
    untraced = {f["task_ref"] for f in steward.store.findings(limit=1000) if f["kind"] == "UNTRACED_TASK"}
    assert older in untraced
    assert "INTAKE_FAILED" in kinds(steward)


def test_r6_feature_matrix_parsing_is_linear():
    line = "| AB-F001" + " " * 50_000 + "x"
    start = time.monotonic()
    S.parse_feature_matrix(line + "\n" + "AB-F002" + " " * 50_000 + "|" + " " * 50_000 + "y\n", "AB-F")
    assert time.monotonic() - start < LINEAR_BUDGET_S
    got = S.parse_feature_matrix("| AB-F001 Title | Notes | VERIFIED |\n| AB-F0012 x | y |\n", "AB-F")
    assert got["AB-F001"].title == "Title" and got["AB-F001"].status_text == "VERIFIED"


# =============================================================================
# Independent review round 7 (Codex) regressions
# =============================================================================

def test_r7_any_length_quoted_token_key_is_redacted():
    assert "hunter22" not in S.redact('{"' + "a" * 65 + 'token":"hunter22"}')
    assert S.redact('{"title": "Album fix"}') == '{"title": "Album fix"}'


@pytest.mark.parametrize("text", ["a." * 50_000, "a.a." * 20_000 + "@", "1 " * 50_000 + "x", "x@" * 30_000])
def test_r7_redaction_is_linear(text):
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S


def test_r7_redaction_still_catches_emails_and_numbers():
    out = S.redact("mail a.b+c@shop.example.vn or call 0903 123 456, ref 12345")
    assert "a.b+c@" not in out and "0903 123 456" not in out and "12345" in out


def test_r7_acceptance_section_bullets_and_short_obligations_are_kept():
    got = S.extract_criteria("Acceptance criteria:\n- Album attachments arrive whole\n- Original timestamps\n\n"
                             "Context:\n- see PR 12\n")
    assert got == ["Album attachments arrive whole", "Original timestamps"]
    assert S.extract_criteria("- Preserve all album attachments\n- Keep original timestamps") == [
        "Preserve all album attachments", "Keep original timestamps"]
    assert S.extract_criteria("Must log.") == ["Must log."]


def test_r7_sweep_serves_the_oldest_unseen_row_first(world):
    steward = world["steward"]
    steward.config.daily_batch_limit = 1
    base = time.time() - 30 * 3600
    seeds = [add_direct(world, f"s{n}", f"seed {n}") for n in range(4)]
    connection = sqlite3.connect(world["direct"].path)
    for n, ref in enumerate(seeds):
        connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + n * 7200, ref))
    connection.commit()
    steward.run_cycle()
    older = add_direct(world, "older", "older late")
    connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?", (base + 1, older))
    connection.commit()
    for day in range(3):                       # a newer late row arrives before every sweep
        newer = add_direct(world, f"newer{day}", "newer late")
        connection.execute("UPDATE direct_tasks SET updated_at = ? WHERE task_id = ?",
                           (base + 3 * 7200 - 3600 + day, newer))
        connection.commit()
        steward.run_cycle(kind="daily")
    connection.close()
    untraced = {f["task_ref"] for f in steward.store.findings(limit=1000) if f["kind"] == "UNTRACED_TASK"}
    assert older in untraced


# =============================================================================
# Independent review round 8 (Codex) regressions
# =============================================================================

def test_r8_quoted_keys_of_any_length_are_redacted():
    assert "hunter22" not in S.redact('{"' + "a" * 513 + 'token":"hunter22"}')
    start = time.monotonic()
    S.redact('"' + "a" * 200_000 + '": 1')
    assert time.monotonic() - start < LINEAR_BUDGET_S


@pytest.mark.parametrize("text", ["1 " * 50_000 + "1x", "1." * 50_000 + "a", "+1-" * 30_000 + "z"])
def test_r8_spaced_number_redaction_is_linear(text):
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S


@pytest.mark.parametrize("text,gone,kept", [
    ("call 0903 123 456, ref 12345", "0903 123 456", "12345"),
    ("tel +84 903 123 456.", "903 123 456", "tel"),
    ("x0903 123 456 789", "123 456 789", "x0903"),
    ("short 12 34 56", None, "12 34 56"),
])
def test_r8_spaced_number_semantics_are_kept(text, gone, kept):
    out = S.redact(text)
    assert (gone is None or gone not in out) and kept in out


def test_r8_a_secret_is_never_split_from_its_key_by_sentence_splitting():
    got = S.extract_criteria('Must use {"password":"hello. hunter22 must work"}')
    assert got and all("hunter22" not in g for g in got)


def test_r8_acceptance_sections_survive_blank_lines_and_inline_criteria():
    assert S.extract_criteria("Acceptance criteria:\n\n- Export CSV") == ["Export CSV"]
    assert S.extract_criteria("Acceptance criteria: Must log.") == ["Must log."]
    assert S.extract_criteria("Acceptance of the gift is optional.\n- see notes") == []


# =============================================================================
# Independent review round 9 (Codex) regressions
# =============================================================================

def test_r9_nested_json_credentials_are_redacted():
    assert "hunter22" not in S.redact('{"auth":{"' + "a" * 513 + 'token":"hunter22"}}')
    assert "hunter22" not in S.redact('{"auth": {"password": "hunter22"}, "list": [{"pin": "hunter22"}]}')


def test_r9_multiline_json_secrets_never_reach_criteria():
    got = S.extract_criteria('Must use {"password":\n"hunter22 must work"}')
    assert got and all("hunter22" not in g for g in got)


@pytest.mark.parametrize("text", ["AC" + " " * 60_000 + "x", "password=x. " + "Must log. " * 20_000,
                                  " ".join(f"ZGH-F{n:04d}" for n in range(9000))])
def test_r9_criteria_and_feature_extraction_are_linear(text):
    start = time.monotonic()
    S.extract_criteria(text, limit=10**9)
    S.extract_feature_ids(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S


def test_r9_short_and_long_numbered_acceptance_bullets_are_kept():
    assert S.extract_criteria("Acceptance criteria:\n- OK\n- Export CSV") == ["OK", "Export CSV"]
    assert S.extract_criteria("Acceptance criteria:\n100. Export CSV\n-\n101. Import CSV") == ["Export CSV",
                                                                                              "Import CSV"]


def test_r9_redacted_distinct_criteria_still_stay_apart():
    got = S.extract_criteria("- must support token refresh\n- must support token revocation")
    assert len(got) == 2


# =============================================================================
# Independent review round 10 (Codex) regressions
# =============================================================================

def test_r10_a_credential_word_never_swallows_the_next_bullet():
    got = S.extract_criteria("Acceptance criteria:\n- Refresh token\n- Export CSV\n- Import TSV")
    assert got == ["Refresh token", "Export CSV", "Import TSV"]


def test_r10_apostrophes_inside_json_keys_do_not_hide_credentials():
    assert "hunter22" not in S.redact('{"auth":{"user\'s_token_key":"hunter22"}}')
    assert "hunter22" not in S.redact("{'it\"s_password': 'hunter22'}")


def test_r10_credential_values_never_become_feature_ids(world):
    out = world["steward"].on_intake(source="chatgpt", request_key="pw", task_ref="dt_pw", target="hp/x",
                                     text='Use {"password":"WGT-F123"} to log in', title=None,
                                     metadata={"trace": {"repo": REPO}})
    assert "WGT-F123" not in out["feature_ids"]


def test_r10_unterminated_private_key_markers_are_linear_and_redacted():
    text = "-----BEGIN PRIVATE KEY-----\nAAAA\n" * 20_000
    start = time.monotonic()
    out = S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S
    assert "AAAA" not in out
    full = "x -----BEGIN RSA PRIVATE KEY-----\nSECRETKEY\n-----END RSA PRIVATE KEY----- y"
    assert "SECRETKEY" not in S.redact(full) and S.redact(full).endswith(" y")


# =============================================================================
# Independent review round 11 (Codex) regressions
# =============================================================================

def test_r11_a_trailing_colon_never_swallows_the_next_bullet():
    got = S.extract_criteria("Acceptance criteria:\n- Refresh token:\n- Export CSV\n- Import TSV")
    assert got[1:] == ["Export CSV", "Import TSV"] and len(got) == 3
    got = S.extract_criteria('Acceptance criteria:\n- "Refresh token":\n- Export CSV')
    assert "Export CSV" in got


def test_r11_escaped_quotes_inside_json_keys_do_not_hide_credentials():
    assert "hunter22" not in S.redact('{"token\\"label":"hunter22"}')
    assert "hunter22" not in S.redact('{"password":\n  "hunter22"}')


def test_r11_redaction_happens_before_clipping(world):
    secret = '{"password":"alpha hunter22 ' + "z" * 600 + '"}'
    out = world["steward"].on_intake(source="chatgpt", request_key="clip", task_ref="dt_clip", target="hp/x",
                                     text=secret, title=None, metadata={"trace": {"repo": REPO}})
    raw = b"".join(p.read_bytes() for p in world["tmp"].glob("steward.db*"))
    assert out["recorded"] and b"hunter22" not in raw


def test_r11_test_source_lookup_is_linear():
    text = "def test_album():\n    assert 1\n" + "\n" * 40_000 + "x = 1\n"     # no following test
    start = time.monotonic()
    block = S._test_block(text, "test_album")
    assert time.monotonic() - start < LINEAR_BUDGET_S and "assert 1" in block
    deco = "@d\n" * 150_000 + "def test_x():\n    pass\n"
    start = time.monotonic()
    block = S._test_block(deco, "test_x")
    assert time.monotonic() - start < LINEAR_BUDGET_S and block.startswith("@d\n@d")


# =============================================================================
# Independent review round 12 (Codex) regressions + scanner hardening
# =============================================================================

@pytest.mark.parametrize("text,secret", [
    ('{"password"\n: "hunter22"}', "hunter22"),
    ('{"pin":\n1234}', "1234"),
    ('{"auth": {"api_key":   "hunter22"}}', "hunter22"),
    ('payload "{\\"password\\":\\"hunter22\\"}"', "hunter22"),
    ("don't send {\"password\":\"hunter22\"} it's secret", "hunter22"),
    ("{'session_id': 'hunter22'}", "hunter22"),
    ('{"token": "unterminated hunter22', "hunter22"),
])
def test_r12_json_credentials_in_legal_layouts_are_redacted(text, secret):
    assert secret not in S.redact(text)


def test_r12_ordinary_json_and_bullets_survive():
    assert S.redact('{"title": "Album fix", "count": 3}') == '{"title": "Album fix", "count": 3}'
    assert "Export CSV" in S.extract_criteria('Acceptance criteria:\n- "Refresh token":\n- Export CSV')


@pytest.mark.parametrize("text", ['\\"' * 60_000, '"' * 60_000, "'" * 60_000, '"a": ' * 30_000,
                                  '"token"' * 30_000, '"token":\n' * 30_000, 'x "' * 50_000 + "\n" * 5])
def test_r12_quote_scanning_is_linear(text):
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S


def test_r12_plus_bullets_and_wrapped_bullets_are_criteria():
    assert S.extract_criteria("Acceptance criteria:\n+ Export CSV\n+ Import TSV") == ["Export CSV", "Import TSV"]
    assert S.extract_criteria("Acceptance criteria:\n- Export CSV\n  with headers\n- Import TSV") == [
        "Export CSV with headers", "Import TSV"]
    wrapped = "\n".join(["- must keep albums"] + ["  more"] * 50_000)
    start = time.monotonic()
    S.extract_criteria(wrapped, limit=10**9)
    assert time.monotonic() - start < LINEAR_BUDGET_S


# =============================================================================
# Independent review round 13 (Codex) regressions
# =============================================================================

@pytest.mark.parametrize("text", ['{"p\\u0061ssword":"hunter22"}', '{"\\u0074oken": "hunter22"}',
                                  "{'p\\x61ss': 'hunter22'}"])
def test_r13_escaped_json_keys_are_decoded_before_the_cue_check(text):
    assert "hunter22" not in S.redact(text)


def test_r13_approval_refs_carrying_secrets_are_never_stored(world):
    assert S.approval_refs(["approval:password:hunter22", "owner:pin:1234", "dlg_owner_42"]) == ["dlg_owner_42"]
    world["steward"].on_intake(source="chatgpt", request_key="ap", task_ref="dt_ap", target="hp/x", text="x",
                               title=None, metadata={"trace": {"approvals": ["approval:password:hunter22"]}})
    raw = b"".join(p.read_bytes() for p in world["tmp"].glob("steward.db*"))
    assert b"hunter22" not in raw


def test_r13_nested_and_multi_paragraph_acceptance_bullets_are_kept():
    assert S.extract_criteria("- Background\n  ## Acceptance criteria\n  - Export CSV\n  - Import TSV") == [
        "Export CSV", "Import TSV"]
    assert S.extract_criteria("Acceptance criteria:\n- Export CSV\n\n  with headers\n- Import TSV") == [
        "Export CSV with headers", "Import TSV"]
    assert S.extract_criteria("Acceptance criteria:\n- Export CSV\n\nContext: see PR 12\n- not a criterion") == [
        "Export CSV"]


# =============================================================================
# Independent review round 14 (Codex) regressions
# =============================================================================

PY_TESTS = '''import pytest


def test_orphan_is_never_dropped():
    assert keep() == 1
    assert len(store()) == 2


def test_next_one():
    assert True
'''


@pytest.fixture
def pyrepo(tmp_path):
    root = tmp_path / "py"
    (root / ".projectflow").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "tests").mkdir()
    (root / ".projectflow/traceability.json").write_text(json.dumps({
        "schema": S.MANIFEST_SCHEMA, "repo": "acme/py", "feature_prefix": "PY-F", "spec": "docs/SPEC.md",
        "inventory": ".projectflow/feature_inventory.json"}))
    (root / ".projectflow/feature_inventory.json").write_text(json.dumps({
        "schema": S.INVENTORY_SCHEMA, "features": {
            "PY-F001": {"owner": "muse:py", "expected": "orphans kept",
                        "tests": [{"path": "tests/test_orphans.py", "name": "test_orphan_is_never_dropped"}],
                        "markers": [{"path": "tests/test_orphans.py", "contains": "def keep",
                                     "disabled_if": [f"FLAG_{n} = False" for n in range(21)]}]}}}))
    (root / "docs/SPEC.md").write_text("| Feature | Status |\n|---|---|\n| PY-F001 Orphans kept | VERIFIED |\n")
    (root / "tests/test_orphans.py").write_text(PY_TESTS + "\n\ndef keep():\n    return 1\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "release")
    git(root, "tag", "rel")
    steward = S.SpecSteward(S.StewardStore(tmp_path / "py.db"),
                            S.StewardConfig(enabled=True, repos={"acme/py": str(root)}), clock=Clock())
    steward.accept_release("acme/py", "rel", "release-owner")
    return root, steward


def py_candidate(root, name, text):
    git(root, "checkout", "-q", "-B", name, "rel")
    (root / "tests/test_orphans.py").write_text(text + "\n\ndef keep():\n    return 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", name)
    return git(root, "rev-parse", "HEAD")


def py_kinds(steward, head):
    return {f["kind"] for f in steward.check_release("acme/py", head)["findings"]}


def test_r14_an_unchanged_release_is_clean(pyrepo):
    root, steward = pyrepo
    assert py_kinds(steward, py_candidate(root, "same", PY_TESTS)) == set()


def test_r14_renaming_a_test_so_the_runner_ignores_it_is_a_removal(pyrepo):
    root, steward = pyrepo
    head = py_candidate(root, "renamed", PY_TESTS.replace("def test_orphan_is", "def disabled_test_orphan_is"))
    assert "TEST_REMOVED" in py_kinds(steward, head)
    head = py_candidate(root, "renamed2", PY_TESTS.replace("test_orphan_is_never_dropped",
                                                           "test_orphan_is_never_dropped_old"))
    assert "TEST_REMOVED" in py_kinds(steward, head)


@pytest.mark.parametrize("skip", ['@unittest.skip("later")', "@pytest.mark.skipif(True, reason='x')",
                                  "@unittest.expectedFailure"])
def test_r14_unittest_and_skipif_decorators_are_skips(pyrepo, skip):
    root, steward = pyrepo
    head = py_candidate(root, "skip", PY_TESTS.replace("def test_orphan_is", f"{skip}\ndef test_orphan_is"))
    assert "TEST_SKIPPED" in py_kinds(steward, head)


def test_r14_module_level_skip_disables_the_inventoried_test(pyrepo):
    root, steward = pyrepo
    head = py_candidate(root, "modskip", PY_TESTS.replace("import pytest\n",
                                                           "import pytest\npytestmark = pytest.mark.skip\n"))
    assert "TEST_SKIPPED" in py_kinds(steward, head)


def test_r14_skipping_the_next_test_does_not_implicate_this_one(pyrepo):
    root, steward = pyrepo
    head = py_candidate(root, "adjacent", PY_TESTS.replace("def test_next_one", "@pytest.mark.skip\ndef test_next_one"))
    assert "TEST_SKIPPED" not in py_kinds(steward, head)


def test_r14_the_twenty_first_disabling_condition_still_counts(pyrepo):
    root, steward = pyrepo
    head = py_candidate(root, "flag20", PY_TESTS + "\nFLAG_20 = False\n")
    assert "BEHAVIOR_DISABLED" in py_kinds(steward, head)


def test_r14_a_duplicate_handoff_carries_the_inherited_parent_criteria(world):
    steward = world["steward"]
    parent = intake(steward, key="p", text="Plan WGT-F003 albums.\n- albums must keep favourites")
    root = intake(steward, key="r", text="Fix WGT-F002 picker search.\n- search must be fast",
                  impact={"module": ["picker"]})
    child = steward.on_intake(source="muse", request_key="c", task_ref="dt_child", target="hp/wgt-claude",
                              text="Fix WGT-F002 picker search.\n- search must be fast", title=None,
                              metadata={"trace": {"repo": REPO, "parent": "dt_p", "impact": {"module": ["picker"]}}})
    assert child.get("duplicate_of") == root["intent_id"]
    texts = [c["text"] for c in steward.store.criteria_of(root["intent_id"])]
    assert any("keep favourites" in t for t in texts) and parent["intent_id"] != root["intent_id"]


# =============================================================================
# Independent review round 15 (Codex) regressions
# =============================================================================

PY_PAIR = '''import pytest
import unittest


def test_a():
    assert one() == 1


def test_b():
    assert two() == 2
'''


def test_r15_a_multiline_skip_belongs_to_the_test_below_it():
    text = PY_PAIR.replace("def test_b", "@pytest.mark.skipif(\n    True,\n    reason='later',\n)\ndef test_b")
    assert S._SKIP.search(S._test_block(text, "test_b"))
    assert not S._SKIP.search(S._test_block(text, "test_a"))


def test_r15_a_commented_out_test_is_removed():
    text = PY_PAIR.replace("def test_a():\n    assert one() == 1", "# def test_a():\n#     assert one() == 1")
    text += "\n\ndef helper():\n    '''see test_a'''\n"
    assert S._test_block(text, "test_a") is None


def test_r15_class_level_and_describe_skips_count():
    text = ('@unittest.skip("later")\nclass TestAlbums(unittest.TestCase):\n'
            '    def test_album(self):\n        self.assertTrue(ok())\n')
    assert S._SKIP.search(S._test_block(text, "test_album"))
    js = "describe.skip('albums', () => {\n  test('album stays', () => {\n    expect(x).toBe(1);\n  });\n});\n"
    assert S._SKIP.search(S._test_block(js, "album stays"))


def test_r15_one_skipped_js_test_does_not_implicate_its_neighbours():
    js = ("test('album', () => {\n  expect(a).toBe(1);\n});\n"
          "test.skip('other', () => {\n  expect(b).toBe(2);\n});\n")
    block = S._test_block(js, "album")
    assert not S._SKIP.search(block) and not S._FILE_SKIP.search(js)
    assert "expect(a)" in block and "expect(b)" not in block


def test_r15_no_length_cutoff_hides_a_late_assertion():
    body = "def test_last():\n" + "    x = 1\n" * 2000 + "    assert x == 1\n"
    assert len(S._ASSERT.findall(S._test_block(body, "test_last"))) == 1


def test_r15_multiline_python_signatures_keep_their_body():
    text = "def test_sig(\n    a,\n    b,\n):\n    assert a == b\n\n\ndef test_other():\n    pass\n"
    block = S._test_block(text, "test_sig")
    assert "assert a == b" in block and "test_other" not in block


def test_r15_the_zgh_and_py_release_checks_still_hold(pyrepo):
    root, steward = pyrepo
    head = py_candidate(root, "skipclass", PY_TESTS)
    assert py_kinds(steward, head) == set()


# =============================================================================
# Independent review round 16 (Codex) regressions
# =============================================================================

@pytest.mark.parametrize("heading", ["## **Acceptance criteria**", "### __Acceptance criteria__:", "*Done when*",
                                     "## **Tiêu chí nghiệm thu**"])
def test_r16_markdown_headings_with_emphasis_open_a_section(heading):
    assert S.extract_criteria(f"{heading}\n- Export CSV\n- Import TSV") == ["Export CSV", "Import TSV"]


def test_r16_a_duplicate_tasks_evidence_reaches_the_root(world):
    steward, gh = world["steward"], world["gh"]
    tid_a = add_direct(world, "dupA", "WGT-F002 picker", state="RUNNING", reason=None)
    a = intake(steward, key="dupA", text="Fix WGT-F002 picker search.\n- search must be fast", task_ref=tid_a,
               impact={"module": ["picker"]})
    tid_b = add_direct(world, "dupB", "WGT-F002 picker", reason="TMCP-DONE #77 covers ac2")
    b = steward.on_intake(source="muse", request_key="dupB", task_ref=tid_b, target="hp/wgt-claude",
                          text="Fix WGT-F002 picker search.\n- search must be fast\n- search must keep favourites",
                          title=None, metadata={"trace": {"repo": REPO, "impact": {"module": ["picker"]}}})
    assert b.get("duplicate_of") == a["intent_id"]
    settled = {s["task_ref"] for s in steward.store.settlements_of(a["intent_id"])}
    steward.on_task_settled(tid_b, outcome="DONE", completed_at=world["clock"](), reason="TMCP-DONE #77 covers ac2")
    settled = {s["task_ref"] for s in steward.store.settlements_of(a["intent_id"])}
    assert tid_b in settled


PY_SKIPS = '''import pytest


def test_a():
    assert one() == 1


def test_b():
    assert two() == 2
'''


def test_r16_commented_out_assertions_and_skip_comments_count_for_nothing():
    text = PY_SKIPS.replace("    assert one() == 1", "    # assert one() == 1\n    pass")
    assert len(S._ASSERT.findall(S._code_lines(S._test_block(text, "test_a")))) == 0
    text = PY_SKIPS.replace("def test_b", "# @pytest.mark.skip(reason='old note')\ndef test_b")
    assert not S._SKIP.search(S._code_lines(S._test_block(text, "test_a")))


@pytest.mark.parametrize("variant", [
    lambda t: t.replace("import pytest\n", "import pytest\npytestmark = [\n    pytest.mark.skip(reason='x'),\n]\n"),
    lambda t: t.replace("def test_a", "@pytest.mark.skip(reason='x')\n# flaky on CI\ndef test_a"),
])
def test_r16_ordinary_pytest_skip_layouts_are_caught(variant):
    text = variant(PY_SKIPS)
    assert S._SKIP.search(S._code_lines(S._test_block(text, "test_a"))) or S._module_skipped(text)


def test_r16_class_level_pytestmark_is_caught():
    text = ("import pytest\n\n\nclass TestAlbums:\n    pytestmark = pytest.mark.skip(reason='x')\n\n"
            "    def test_album(self):\n        assert ok()\n")
    assert S._SKIP.search(S._code_lines(S._test_block(text, "test_album")))


def test_r16_unchanged_multiline_js_test_is_found():
    js = 'test(\n  "album",\n  () => {\n    expect(a).toBe(1);\n  }\n);\n'
    block = S._test_block(js, "album")
    assert block is not None and "expect(a)" in block


# =============================================================================
# Independent review round 17 (Codex) regressions: exact Python (AST) checks
# =============================================================================

def info(text, name, path="tests/test_x.py"):
    return S._test_info(text, path, name)


def test_r17_setext_headings_and_lazy_continuations_keep_criteria():
    assert S.extract_criteria("Acceptance criteria\n-------------------\n- Export CSV\n- Import TSV") == [
        "Export CSV", "Import TSV"]
    assert S.extract_criteria("Acceptance criteria:\n- Export CSV\nwith headers\n- Import TSV") == [
        "Export CSV with headers", "Import TSV"]


def test_r17_a_js_assertion_string_is_not_the_removed_test():
    js = "test('other', () => {\n  expect('album').toBe('album');\n});\n"
    assert not info(js, "album", "tests/x.test.cjs")["found"]
    js_ok = "test('album', () => {\n  expect(a).toBe(1);\n});\n"
    assert info(js_ok, "album", "tests/x.test.cjs")["found"]


@pytest.mark.parametrize("text", [
    'import pytest\npytest.skip(\n    "disabled",\n    allow_module_level=True,\n)\n\n\ndef test_a():\n    assert 1\n',
    'import pytest\n\n\nclass TestA:\n    def test_a(self):\n        assert 1\n\n    pytestmark = pytest.mark.skip(reason="broken")\n',
    'import pytest\npytestmark = [\n    pytest.mark.skip(reason="x"),\n]\n\n\ndef test_a():\n    assert 1\n',
    'import unittest\n\n\n@unittest.skip("later")\nclass TestA(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(1)\n',
    'def test_a():\n    pytest.skip("not now")\n    assert 1\n',
])
def test_r17_python_skips_in_any_layout_are_found(text):
    assert info(text, "test_a")["skipped"]


def test_r17_commented_skips_and_inline_commented_asserts_are_ignored():
    text = ('import pytest\npytestmark = [\n    pytest.mark.integration,\n    # pytest.mark.skip(reason="old"),\n]\n\n\n'
            'def test_a():\n    pass  # assert ok\n')
    got = info(text, "test_a")
    assert not got["skipped"] and got["asserts"] == 0
    base = "def test_a():\n    assert ok\n"
    assert info(base, "test_a")["asserts"] == 1


def test_r17_an_entry_the_accepted_release_cannot_resolve_is_an_inventory_error_not_a_removal(pyrepo):
    root, steward = pyrepo
    inv = json.loads((root / ".projectflow/feature_inventory.json").read_text())
    git(root, "checkout", "-q", "-B", "badinv", "rel")
    inv["features"]["PY-F001"]["tests"].append({"path": "tests/test_orphans.py", "name": "test_never_existed"})
    (root / ".projectflow/feature_inventory.json").write_text(json.dumps(inv))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "bad inventory")
    git(root, "tag", "rel2")
    steward.accept_release("acme/py", "rel2", "release-owner")
    result = steward.check_release("acme/py", git(root, "rev-parse", "HEAD"))
    kinds_found = {(f["kind"], f["item"].rsplit("::", 1)[-1]) for f in result["findings"]}
    assert ("INVENTORY_ITEM_UNRESOLVED", "test_never_existed") in kinds_found
    assert not any(k == "TEST_REMOVED" for k, _ in kinds_found)


def test_r17_the_latest_acceptance_is_current_even_in_the_same_clock_tick(pyrepo):
    root, steward = pyrepo
    first = git(root, "rev-parse", "rel")
    git(root, "commit", "-q", "--allow-empty", "-m", "next")
    git(root, "tag", "rel-next")
    second = steward.accept_release("acme/py", "rel-next", "release-owner")
    assert steward.store.last_release("acme/py") == second != first
    assert steward.accept_release("acme/py", "rel", "release-owner") == first      # re-accepting an older one
    assert steward.store.last_release("acme/py") == first


def test_r17_js_titles_named_by_prefix_and_skip_forms_are_found():
    base = "test('one native permit, then one click; replay never clicks', () => {\n  expect(a).toBe(1);\n});\n"
    got = info(base, "one native permit, then one click", "tests/x.test.cjs")
    assert got["found"] and not got["skipped"] and got["asserts"] == 1
    for form in ("test.skip(", "it.skip(", "xit(", "test.todo("):
        head = base.replace("test(", form, 1)
        got = info(head, "one native permit, then one click", "tests/x.test.cjs")
        assert got["found"] and got["skipped"], form
    exact = "test('album forward', () => { expect(b).toBe(2); });\ntest('album', () => { expect(a).toBe(1); });\n"
    assert "expect(a)" in S._test_block(exact, "album")


def test_r17_kotlin_backtick_test_names_are_found():
    kt = "@Test\nfun `album stays in group`() {\n    assertEquals(1, a)\n}\n"
    got = info(kt, "album stays in group", "app/src/test/AlbumTest.kt")
    assert got["found"] and got["asserts"] == 1


# =============================================================================
# Independent review round 18 (Codex) regressions
# =============================================================================

def test_r18_a_one_line_js_mention_is_not_the_removed_test():
    js = 'test("other", () => { expect("album").toBe("album") })\n'
    assert not info(js, "album", "tests/x.test.cjs")["found"]


def test_r18_intro_prose_and_closing_hashes_keep_the_section():
    assert S.extract_criteria("## Acceptance criteria\nAll of the following:\n- Export CSV\n- Import TSV") == [
        "Export CSV", "Import TSV"]
    assert S.extract_criteria("## Acceptance criteria ##\n- Export CSV\n- Import TSV") == ["Export CSV", "Import TSV"]


@pytest.mark.parametrize("tail", ["\ntest_a.__test__ = False\n", "\n\ndef test_a():\n    pass\n",
                                  "\ntest_a = pytest.mark.skip(test_a)\n"])
def test_r18_python_rebinding_or_disabling_after_the_definition_counts(tail):
    base = "import pytest\n\n\ndef test_a():\n    assert one() == 1\n"
    got = info(base + tail, "test_a")
    assert got["skipped"] or got["asserts"] < info(base, "test_a")["asserts"]


def test_r18_conditional_module_skip_counts_and_parameter_values_do_not():
    cond = ('import pytest\nif not HAS_DATABASE:\n    pytest.skip("disabled", allow_module_level=True)\n\n\n'
            'def test_a():\n    assert 1\n')
    assert info(cond, "test_a")["skipped"]
    param = ('import pytest\n\n\n@pytest.mark.parametrize("action", ["skip", "run"])\n'
             'def test_a(action):\n    assert action\n')
    assert not info(param, "test_a")["skipped"]


# =============================================================================
# Independent review round 19 (Codex) regressions
# =============================================================================

def test_r19_any_intro_prose_before_the_first_bullet_keeps_the_section():
    assert S.extract_criteria("## Acceptance criteria\nAll of the following apply.\n- Export CSV\n- Import TSV") == [
        "Export CSV", "Import TSV"]


def test_r19_an_unquoted_mention_on_another_test_line_is_not_the_test():
    js = 'test("other", () => { expect(album).toBeDefined() })\n'
    assert not info(js, "album", "tests/x.test.cjs")["found"]


@pytest.mark.parametrize("text,skipped", [
    ('import pytest\n\n\n@pytest.mark.parametrize("action", [Action.skip, Action.run])\n'
     'def test_a(action):\n    assert action\n', False),
    ("class TestA:\n    def test_a(self):\n        assert 1\n\n\nTestA.__test__ = False\n", True),
    ("import unittest\n\n\ndef test_a():\n    raise unittest.SkipTest('offline')\n    assert 1\n", True),
    ("def test_a():\n    assert 1\n\n\ntest_a.__test__ = True\n", False),
])
def test_r19_python_skip_semantics(text, skipped):
    assert info(text, "test_a")["skipped"] is skipped


def test_r19_python_traversal_is_linear():
    text = "x = 1\n" * 80_000 + "def test_a():\n    assert 1\n"
    start = time.monotonic()
    assert info(text, "test_a")["found"]
    assert time.monotonic() - start < LINEAR_BUDGET_S


# =============================================================================
# Independent review round 20 (Codex) regressions
# =============================================================================

def test_r20_sub_headings_inside_an_acceptance_section_keep_it_open():
    text = "## Acceptance criteria\n### Export\n- CSV output\n### Import\n- TSV input\n## Notes\n- not a criterion"
    assert S.extract_criteria(text) == ["CSV output", "TSV input"]


@pytest.mark.parametrize("text,skipped,found", [
    ('import pytest\n\n\n@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip)])\n'
     'def test_a(n):\n    assert n\n', True, True),
    ("class TestA:\n    def test_a(self):\n        assert 1\n\n\nclass TestA:\n    pass\n", False, False),
    ("def test_a():\n    rows = cursor.skip(2)\n    assert rows\n", False, True),
    ("from pytest import skip\n\n\ndef test_a():\n    skip('later')\n    assert 1\n", True, True),
])
def test_r20_python_param_marks_class_replacement_and_app_skip_methods(text, skipped, found):
    got = info(text, "test_a")
    assert got["found"] is found and (not found or got["skipped"] is skipped)


def test_r20_class_traversal_is_linear():
    text = "".join(f"class C{n}:\n    pass\n" for n in range(6000)) + "class TestA:\n    def test_a(self):\n        assert 1\n"
    start = time.monotonic()
    assert info(text, "test_a")["found"]
    assert time.monotonic() - start < LINEAR_BUDGET_S / 5


def test_r20_a_skip_the_accepted_release_already_had_is_not_new(pyrepo):
    root, steward = pyrepo
    git(root, "checkout", "-q", "-B", "skipbase", "rel")
    (root / "tests/test_orphans.py").write_text(PY_TESTS.replace(
        "def test_orphan_is", "@pytest.mark.skipif(True, reason='win32')\ndef test_orphan_is") + "\n\ndef keep():\n    return 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "accepted with a platform skip")
    git(root, "tag", "rel-skip")
    steward.accept_release("acme/py", "rel-skip", "release-owner")
    assert "TEST_SKIPPED" not in py_kinds(steward, git(root, "rev-parse", "HEAD"))


# =============================================================================
# Independent review round 21 (Codex) regressions
# =============================================================================

def test_r21_each_sub_heading_may_have_intro_prose():
    text = ("## Acceptance criteria\n### Export\n- CSV output\n### Import\nSupported formats include\n"
            "- TSV input\n")
    assert S.extract_criteria(text) == ["CSV output", "TSV input"]


def test_r21_a_widened_skip_is_new(pyrepo):
    root, steward = pyrepo
    git(root, "checkout", "-q", "-B", "skipbase2", "rel")
    (root / "tests/test_orphans.py").write_text(PY_TESTS.replace(
        "def test_orphan_is", "@pytest.mark.skipif(sys.platform == 'win32', reason='Windows')\ndef test_orphan_is"))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "accepted: windows skip")
    git(root, "tag", "rel-win")
    steward.accept_release("acme/py", "rel-win", "release-owner")
    (root / "tests/test_orphans.py").write_text(PY_TESTS.replace(
        "def test_orphan_is", "@pytest.mark.skip(reason='later')\ndef test_orphan_is"))
    git(root, "commit", "-qam", "skip everywhere")
    assert "TEST_SKIPPED" in py_kinds(steward, git(root, "rev-parse", "HEAD"))


@pytest.mark.parametrize("text,skipped", [
    ("class ExportHelper:\n    def test_a(self):\n        assert 1\n", True),
    ("class TestExport:\n    def test_a(self):\n        assert 1\n", False),
    ("import unittest\n\n\nclass Export(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(1)\n", False),
    ('import pytest\nCASES = [pytest.param(1, marks=pytest.mark.skip)]\n\n\n'
     '@pytest.mark.parametrize("n", CASES)\ndef test_a(n):\n    assert n\n', True),
    ('import pytest\nif sys.platform == "win32":\n    pytest.skip("win", allow_module_level=True)\n\n\n'
     'def test_a():\n    assert 1\n', True),
])
def test_r21_class_collection_and_named_case_lists(text, skipped):
    assert info(text, "test_a")["skipped"] is skipped


def test_r21_a_skip_moved_out_of_its_guard_is_a_different_skip():
    guarded = 'import pytest\nif WIN:\n    pytest.skip("x", allow_module_level=True)\n\n\ndef test_a():\n    assert 1\n'
    bare = 'import pytest\npytest.skip("x", allow_module_level=True)\n\n\ndef test_a():\n    assert 1\n'
    assert set(info(bare, "test_a")["skip_sig"]) - set(info(guarded, "test_a")["skip_sig"])


@pytest.mark.parametrize("raw,leak", [
    ("call (212) 555-0123 now", "555"), ("call +1 (212) 555-0123 now", "555"),
    ('password is "alpha beta"', "beta"), ("PIN: 12 34, then", "34"),
])
def test_r21_parenthesised_phones_and_multiword_credentials_are_redacted(raw, leak):
    assert leak not in S.redact(raw)


def test_r21_phone_pattern_stays_linear():
    text = "(1) " * 50_000 + "(" * 50_000
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S


# =============================================================================
# Independent review round 22 (Codex) regressions
# =============================================================================

def test_r22_prose_between_lists_keeps_the_section_and_a_new_label_closes_it():
    text = "## Acceptance criteria\n- CSV output\n\nFor import, all of the following apply.\n\n- TSV input\n"
    assert S.extract_criteria(text) == ["CSV output", "TSV input"]
    assert S.extract_criteria("Acceptance criteria:\n- CSV output\n\nFor import:\n- TSV input\n\nContext:\n- see PR 12\n") \
        == ["CSV output", "TSV input"]
    assert S.extract_criteria("## Acceptance criteria\n- CSV output\n\n**Notes:**\n- see PR 12\n") == ["CSV output"]


def test_r22_a_body_skip_moved_out_of_its_condition_is_new():
    guarded = 'import sys, pytest\n\n\ndef test_a():\n    if sys.platform == "win32":\n        pytest.skip("unsupported")\n    assert 1\n'
    bare = 'import sys, pytest\n\n\ndef test_a():\n    pytest.skip("unsupported")\n    assert 1\n'
    assert set(info(bare, "test_a")["skip_sig"]) - set(info(guarded, "test_a")["skip_sig"])


@pytest.mark.parametrize("text,skipped", [
    ('import pytest\n\n\n@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip)])\n'
     'class TestExport:\n    def test_a(self, n):\n        assert n\n', True),
    ("class TestExport:\n    def __init__(self):\n        pass\n\n    def test_a(self):\n        assert 1\n", True),
    ('import pytest\n\n\n@pytest.mark.parametrize("n", [])\ndef test_a(n):\n    assert n\n', True),
    ('import pytest\n\n\n@pytest.mark.parametrize("n", [1])\ndef test_a(n):\n    assert n\n', False),
])
def test_r22_class_params_constructors_and_empty_case_lists(text, skipped):
    assert info(text, "test_a")["skipped"] is skipped


@pytest.mark.parametrize("raw,leak", [("password is 123-secret", "secret"), ("password is 123!abc", "abc")])
def test_r22_numeric_prefix_credentials_are_fully_redacted(raw, leak):
    assert leak not in S.redact(raw)


def test_r22_body_guard_walk_is_linear():
    depth = 90
    body = "".join("    " * (n + 1) + "if x:\n" for n in range(depth)) + "    " * (depth + 1) + "pytest.skip('x')\n"
    text = "import pytest\n\n\ndef test_a():\n" + body + "    assert 1\n"
    start = time.monotonic()
    assert info(text, "test_a")["skipped"]
    assert time.monotonic() - start < LINEAR_BUDGET_S


# =============================================================================
# Independent review round 23 (Codex) regressions
# =============================================================================

def test_r23_an_issue_reference_is_not_a_heading():
    assert S.extract_criteria("## Acceptance criteria\n- CSV\n\n#123 tracks imports\n- TSV\n") == ["CSV", "TSV"]


def test_r23_a_widened_guard_changes_the_skip_signature():
    narrow = 'import pytest\n\n\ndef test_a():\n    if win:\n        pytest.skip("x")\n    assert 1\n'
    wide = 'import pytest\n\n\ndef test_a():\n    if win or linux:\n        pytest.skip("x")\n    assert 1\n'
    assert set(info(wide, "test_a")["skip_sig"]) - set(info(narrow, "test_a")["skip_sig"])
    assert info(narrow, "test_a")["skip_sig"] == info(narrow, "test_a")["skip_sig"]


@pytest.mark.parametrize("text,expect", [
    ('import pytest\npytestmark = pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip)])\n\n\n'
     'def test_a(n):\n    assert n\n', "skipped"),
    ("def test_a():\n    assert 1\n\n\ndel test_a\n", "missing"),
    ("class TestA:\n    def test_a(self):\n        assert 1\n\n\ndel TestA\n", "missing"),
])
def test_r23_module_param_marks_and_del(text, expect):
    got = info(text, "test_a")
    assert (got["skipped"] if expect == "skipped" else not got["found"])


def test_r23_spaced_pin_before_punctuation_is_redacted():
    assert "34" not in S.redact("PIN: 12 34.")
    assert "34" not in S.redact("my pin is 12 34!")


def test_r23_shared_case_lists_are_read_once():
    n = 1500
    text = ("import pytest\nCASES = [" + ", ".join(str(i) for i in range(n)) + "]\n\n\n"
            '@pytest.mark.parametrize("n", [' + ", ".join(["*CASES"] * n) + "])\ndef test_a(n):\n    assert n\n")
    start = time.monotonic()
    info(text, "test_a")
    assert time.monotonic() - start < 1.0


# =============================================================================
# Independent review round 24 (Codex) regressions
# =============================================================================

def test_r24_obligations_about_credentials_survive_redaction():
    assert S.extract_criteria("- Password must expire after 30 days.\n- Token must rotate daily.") == [
        "Password must expire after 30 days.", "Token must rotate daily."]
    for leak, raw in (("hunter2", "password hunter2"), ("abc123def", "token abc123def"), ("1234", "PIN 1234"),
                      ("letmein", "password: letmein"), ("letmein", "password is letmein"),
                      ("34", "(PIN: 12 34)")):
        assert leak not in S.redact(raw), raw


def test_r24_widened_boolean_skip_fixture_and_member_deletion():
    narrow = 'import pytest\n\n\ndef test_a():\n    win and pytest.skip("x")\n    assert 1\n'
    wide = 'import pytest\n\n\ndef test_a():\n    (win or linux) and pytest.skip("x")\n    assert 1\n'
    assert set(info(wide, "test_a")["skip_sig"]) - set(info(narrow, "test_a")["skip_sig"])
    assert info("import pytest\n\n\n@pytest.fixture\ndef test_a():\n    assert 1\n", "test_a")["skipped"]
    assert not info("class TestA:\n    def test_a(self):\n        assert 1\n\n\ndel TestA.test_a\n", "test_a")["found"]
    assert info("class TestA:\n    def test_a(self):\n        assert 1\n\n\nTestA.other = 1\n", "test_a")["found"]


def test_r24_chained_case_lists_are_read_once():
    n = 1500
    names = [f"a{i}" for i in range(n)]
    text = ("import pytest\n" + " = ".join(names) + " = [" + ", ".join(str(i) for i in range(n)) + "]\n\n\n"
            '@pytest.mark.parametrize("n", [' + ", ".join("*" + x for x in names) + "])\ndef test_a(n):\n    assert n\n")
    start = time.monotonic()
    info(text, "test_a")
    assert time.monotonic() - start < 1.0


# =============================================================================
# Independent review round 25 (Codex) regressions
# =============================================================================

def test_r25_uppercase_obligations_survive_and_wrapped_pins_are_redacted():
    assert S.extract_criteria("- Password MUST expire daily.\n- Token MUST rotate.") == [
        "Password MUST expire daily.", "Token MUST rotate."]
    assert "ABCDEFGHIJKLMNOPQR" not in S.redact("token ABCDEFGHIJKLMNOPQR")
    assert "AbCdEfGh" not in S.redact("token AbCdEfGh")
    assert "34" not in S.redact("**PIN: 12 34**")


def test_r25_widened_comparison_and_method_test_flag():
    old = 'import sys, pytest\n\n\ndef test_a():\n    sys.version_info < (3, 9) and pytest.skip("old")\n    assert 1\n'
    new = old.replace("(3, 9)", "(3, 12)")
    assert set(info(new, "test_a")["skip_sig"]) - set(info(old, "test_a")["skip_sig"])
    method_off = "class TestA:\n    def test_a(self):\n        assert 1\n\n\nTestA.test_a.__test__ = False\n"
    assert info(method_off, "test_a")["skipped"]


def test_r25_shared_skipped_case_lists_merge_once():
    n = 3000
    names = [f"a{i}" for i in range(n)]
    cases = ", ".join(f"pytest.param({i}, marks=pytest.mark.skip)" for i in range(n))
    text = ("import pytest\n" + " = ".join(names) + f" = [{cases}]\n\n\n"
            '@pytest.mark.parametrize("n", [' + ", ".join("*" + x for x in names) + "])\ndef test_a(n):\n    assert n\n")
    start = time.monotonic()
    assert info(text, "test_a")["skipped"]
    assert time.monotonic() - start < 1.5


# =============================================================================
# Independent review round 26 (Codex) regressions
# =============================================================================

def test_r26_uppercase_required_obligations_survive():
    assert S.extract_criteria("- Token REQUIRED for every request.\n- Password REQUIRED on login.") == [
        "Token REQUIRED for every request.", "Password REQUIRED on login."]


def test_r26_moving_a_skip_to_the_else_branch_is_new():
    body = 'import sys, pytest\n\n\ndef test_a():\n    if sys.platform == "win32":\n        {a}\n    else:\n        {b}\n    assert 1\n'
    old = body.format(a='pytest.skip("unsupported")', b="pass")
    new = body.format(a="pass", b='pytest.skip("unsupported")')
    assert set(info(new, "test_a")["skip_sig"]) - set(info(old, "test_a")["skip_sig"])
    mod = 'import sys, pytest\nif WIN:\n    {a}\nelse:\n    {b}\n\n\ndef test_a():\n    assert 1\n'
    old = mod.format(a='pytest.skip("x", allow_module_level=True)', b="pass")
    new = mod.format(a="pass", b='pytest.skip("x", allow_module_level=True)')
    assert set(info(new, "test_a")["skip_sig"]) - set(info(old, "test_a")["skip_sig"])


def test_r26_rebinding_a_test_to_a_non_wrapper_removes_it():
    assert not info("def test_a():\n    exercise_export()\n\n\ntest_a = None\n", "test_a")["found"]
    assert info("def test_a():\n    exercise_export()\n\n\ntest_a = retry(test_a)\n", "test_a")["found"]


def test_r26_spaced_pins_before_any_punctuation_are_redacted():
    for raw in ("- Must use PIN: 12 34…", "PIN: 12 34”", "pin: 12 34-x"):
        assert "34" not in S.redact(raw), raw


def test_r26_shared_skipped_lists_across_classes_stay_linear():
    n = 4000
    cases = ", ".join(f"pytest.param({i}, marks=pytest.mark.skip)" for i in range(n))
    classes = "".join(f'@pytest.mark.parametrize("x", CASES)\nclass TestC{i}:\n    pass\n\n\n' for i in range(n))
    text = f"import pytest\nCASES = [{cases}]\n\n\n" + classes + \
        '@pytest.mark.parametrize("x", CASES)\nclass TestA:\n    def test_a(self, x):\n        assert x\n'
    start = time.monotonic()
    assert info(text, "test_a")["skipped"]
    assert time.monotonic() - start < LINEAR_BUDGET_S / 2


# =============================================================================
# Independent review round 27 (Codex) regressions
# =============================================================================

def test_r27_a_password_is_required_stays_a_criterion_and_typographic_quotes_redact():
    assert S.extract_criteria("- A password is required for login.") == ["A password is required for login."]
    assert "beta" not in S.redact("- Must use password: “alpha beta”")
    assert "letmein" not in S.redact("password is letmein1")


def test_r27_a_reused_case_list_name_is_resolved_at_the_decorator():
    text = ('import pytest\nCASES = [pytest.param(1, marks=pytest.mark.skip)]\n\n\n'
            '@pytest.mark.parametrize("n", CASES)\ndef test_export(n):\n    assert n\n\n\n'
            'CASES = [2]\n\n\n@pytest.mark.parametrize("n", CASES)\ndef test_other(n):\n    assert n\n')
    assert info(text, "test_export")["skipped"]
    assert not info(text, "test_other")["skipped"]


def test_r27_match_statements_guard_module_skips():
    text = ('import sys, pytest\nmatch sys.platform:\n    case "win32":\n'
            '        pytest.skip("unsupported", allow_module_level=True)\n\n\ndef test_a():\n    assert 1\n')
    got = info(text, "test_a")
    assert got["skipped"] and any("case" in s for s in got["skip_sig"])


def test_r27_re_enabling_a_case_is_not_a_new_skip(pyrepo):
    root, steward = pyrepo
    two = PY_TESTS.replace("def test_orphan_is", '@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.skip), '
                           'pytest.param(2, marks=pytest.mark.skip), 3])\ndef test_orphan_is')
    git(root, "checkout", "-q", "-B", "cases", "rel")
    (root / "tests/test_orphans.py").write_text(two)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "accepted: two skipped cases")
    git(root, "tag", "rel-cases")
    steward.accept_release("acme/py", "rel-cases", "release-owner")
    (root / "tests/test_orphans.py").write_text(two.replace("pytest.param(2, marks=pytest.mark.skip)", "2"))
    git(root, "commit", "-qam", "re-enable case 2")
    assert "TEST_SKIPPED" not in py_kinds(steward, git(root, "rev-parse", "HEAD"))
    (root / "tests/test_orphans.py").write_text(two.replace(", 3]", ", pytest.param(3, marks=pytest.mark.skip)]"))
    git(root, "commit", "-qam", "skip case 3 too")
    assert "TEST_SKIPPED" in py_kinds(steward, git(root, "rev-parse", "HEAD"))


def test_r27_module_skips_and_many_classes_stay_linear():
    n = 4000
    skips = "".join(f'if P == {i}:\n    pytest.skip("p{i}", allow_module_level=True)\n' for i in range(n))
    classes = "".join(f"class Helper{i}:\n    pass\n\n\n" for i in range(n))
    text = "import pytest\n" + skips + classes + "class TestA:\n    def test_a(self):\n        assert 1\n"
    start = time.monotonic()
    assert info(text, "test_a")["skipped"]
    assert time.monotonic() - start < LINEAR_BUDGET_S / 2


@pytest.mark.parametrize("value,expected", [(False, False), (True, True), ("false", False), ("False", False),
                                            ("no", False), ("true", True), ("yes", True)])
def test_r27_specguard_enabled_is_a_strict_boolean(value, expected):
    from terminal_mcp.config import _load_spec_steward_config
    assert _load_spec_steward_config({"enabled": value}).enabled is expected


def test_r27_an_unknown_enabled_value_is_a_config_error():
    from terminal_mcp.config import _load_spec_steward_config
    with pytest.raises(ValueError):
        _load_spec_steward_config({"enabled": "sometimes"})


# =============================================================================
# Independent review round 28 (Codex) regressions
# =============================================================================

def test_r28_state_words_before_punctuation_and_compound_typographic_keys():
    assert S.extract_criteria("- A password is required.") == ["A password is required."]
    assert "beta" not in S.redact('- Must use "client_secret": “alpha beta”')
    assert "honeyseed" not in S.redact("- Must use password is honeyseed")
    assert "x" in S.redact("note: “x”")          # a non-credential key keeps its quote


@pytest.mark.parametrize("text,skipped", [
    ('import pytest\npd = pytest.importorskip("pandas")\n\n\ndef test_a():\n    assert 1\n', True),
    ("import pytest\n\n\nclass TestExport:\n    CASES = []\n\n    @pytest.mark.parametrize(\"x\", CASES)\n"
     "    def test_a(self, x):\n        assert x\n", True),
    ("import pytest\n\n\nclass TestExport:\n    CASES = [1]\n\n    @pytest.mark.parametrize(\"x\", CASES)\n"
     "    def test_a(self, x):\n        assert x\n", False),
])
def test_r28_assigned_module_skips_and_class_local_case_lists(text, skipped):
    assert info(text, "test_a")["skipped"] is skipped


def test_r28_stacked_parametrize_skips_are_told_apart():
    one = ('import pytest\n\n\n@pytest.mark.parametrize("x", [pytest.param(1, marks=pytest.mark.skip), 2])\n'
           '@pytest.mark.parametrize("y", [1, 2])\ndef test_a(x, y):\n    assert x\n')
    two = one.replace('"y", [1, 2]', '"y", [pytest.param(1, marks=pytest.mark.skip), 2]')
    assert info(two, "test_a")["skip_cases"] != info(one, "test_a")["skip_cases"]
    head = {c for g in info(two, "test_a")["skip_cases"].values() for c in g}
    base = {c for g in info(one, "test_a")["skip_cases"].values() for c in g}
    assert head - base


def test_r28_binding_lookup_stays_linear():
    n = 4000
    pairs = "".join('CASES = [1]\npytestmark = pytest.mark.parametrize("x", CASES)\n' for _ in range(n))
    text = "import pytest\n" + pairs + "def test_a(x):\n    assert x\n"
    start = time.monotonic()
    info(text, "test_a")
    assert time.monotonic() - start < LINEAR_BUDGET_S / 2


# =============================================================================
# Independent review round 29 (Codex) regressions
# =============================================================================

def test_r29_keyword_stacked_parametrize_and_class_pytestmark_lists():
    one = ('import pytest\n\n\n@pytest.mark.parametrize(argnames="x", argvalues=[pytest.param(1, marks=pytest.mark.skip), 2])\n'
           '@pytest.mark.parametrize(argnames="y", argvalues=[1, 2])\ndef test_a(x, y):\n    assert x\n')
    two = one.replace('argvalues=[1, 2]', 'argvalues=[pytest.param(1, marks=pytest.mark.skip), 2]')
    head = {c for g in info(two, "test_a")["skip_cases"].values() for c in g}
    base = {c for g in info(one, "test_a")["skip_cases"].values() for c in g}
    assert head - base
    cls = ('import pytest\n\n\nclass TestExport:\n    CASES = []\n    pytestmark = pytest.mark.parametrize("x", CASES)\n\n'
           '    def test_a(self, x):\n        assert x\n')
    assert info(cls, "test_a")["skipped"]


def test_r29_module_level_skiptest_raise():
    text = 'import unittest\nraise unittest.SkipTest("requires Linux")\n\n\ndef test_a():\n    assert 1\n'
    assert info(text, "test_a")["skipped"]


def test_r29_spaced_keys_trailing_symbols_and_unterminated_quotes():
    assert "beta" not in S.redact("- Must use api key: “alpha beta”")
    assert "hunter_" not in S.redact("- Must use password hunter_")
    assert "secret" not in S.redact("password: “secret words to the end")
    text = "password: “abc " * 6000
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S / 5


def test_r29_shared_lists_are_traversed_once_per_label_set():
    n = 1000
    cases = ", ".join(f"pytest.param({i}, marks=pytest.mark.skip)" for i in range(n))
    decorators = "".join(f'@pytest.mark.parametrize("a{i}", CASES)\n' for i in range(n))
    text = f"import pytest\nCASES = [{cases}]\n\n\n" + decorators + "def test_a(**k):\n    assert k\n"
    start = time.monotonic()
    assert info(text, "test_a")["skipped"]
    assert time.monotonic() - start < LINEAR_BUDGET_S


# =============================================================================
# Independent review round 30 (Codex) regressions
# =============================================================================

def test_r30_punctuated_values_and_separatorless_unterminated_quotes():
    assert "Hunter!" not in S.redact("- Must use password Hunter! for login")
    assert S.extract_criteria("- A password is required!") == ["A password is required!"]
    text = "password “abc " * 6000
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S / 5


def test_r30_importorskip_attribute_chain_and_widened_except():
    chain = 'import pytest\nClient = pytest.importorskip("fast").Client\n\n\ndef test_a():\n    assert 1\n'
    assert info(chain, "test_a")["skipped"]
    narrow = ('import pytest\n\n\ndef test_a():\n    try:\n        import fast\n    except ImportError:\n'
              '        pytest.skip("no fast")\n    assert fast\n')
    wide = narrow.replace("except ImportError", "except Exception")
    assert set(info(wide, "test_a")["skip_sig"]) - set(info(narrow, "test_a")["skip_sig"])
    mod = 'import pytest\ntry:\n    import fast\nexcept ImportError:\n    pytest.skip("x", allow_module_level=True)\n\n\ndef test_a():\n    assert 1\n'
    assert set(info(mod.replace("except ImportError", "except Exception"), "test_a")["skip_sig"]) - \
        set(info(mod, "test_a")["skip_sig"])


def test_r30_long_parameter_values_stay_distinct():
    a, b = "x" * 300 + "A", "x" * 300 + "B"
    one = (f'import pytest\n\n\n@pytest.mark.parametrize("p", [pytest.param("{a}", marks=pytest.mark.skip), "{b}"])\n'
           'def test_a(p):\n    assert p\n')
    two = one.replace(f'"{b}"', f'pytest.param("{b}", marks=pytest.mark.skip)')
    head = {c for g in info(two, "test_a")["skip_cases"].values() for c in g}
    base = {c for g in info(one, "test_a")["skip_cases"].values() for c in g}
    assert head - base


# =============================================================================
# Independent review round 31 (Codex) regressions
# =============================================================================

def test_r31_period_after_a_capitalised_value_keeps_it_secret():
    assert "Hunter." not in S.redact("- Must use password Hunter. for login")
    assert S.extract_criteria("- Password must expire.") == ["Password must expire."]


def test_r31_setext_acceptance_heading_with_sub_headings():
    text = "Acceptance criteria\n===\n\n## Export\n- CSV available\n## Import\n- TSV accepted\n"
    assert S.extract_criteria(text) == ["CSV available", "TSV accepted"]


@pytest.mark.parametrize("text", [
    'from pytest import importorskip\nfast = importorskip("fast")\n\n\ndef test_a():\n    assert 1\n',
    'import sys\nif sys.version_info >= (3, 12):\n    def test_a():\n        assert 1\n',
    'import sys\nif sys.version_info >= (3, 12):\n    class TestA:\n        def test_a(self):\n            assert 1\n',
    'import sys, pytest\nsys.platform == "win32" and pytest.skip("unsupported", allow_module_level=True)\n\n\n'
    'def test_a():\n    assert 1\n',
])
def test_r31_direct_importorskip_conditional_definitions_and_short_circuit(text):
    assert info(text, "test_a")["skipped"]


# =============================================================================
# Independent review round 32 (Codex) regressions
# =============================================================================

def test_r32_only_modal_words_are_prose_after_a_credential_noun():
    assert "Reset." not in S.redact("- Must use password Reset. for login")
    assert "rEsEt" not in S.redact("- Must use password rEsEt for login")
    assert S.extract_criteria("- Password must expire.") == ["Password must expire."]


def test_r32_an_obligation_in_a_sub_heading_is_a_criterion():
    got = S.extract_criteria("## Acceptance criteria\n### Must preserve CSV headers\n- CSV available\n")
    assert got == ["Must preserve CSV headers", "CSV available"]


@pytest.mark.parametrize("text", [
    'import sys, pytest\npytestmark = pytest.mark.skip(reason="unsupported") if sys.platform == "win32" else []\n\n\n'
    'def test_a():\n    assert 1\n',
    'import pytest\npytestmark = [pytest.mark.integration]\npytestmark.append(pytest.mark.skip(reason="maintenance"))\n\n\n'
    'def test_a():\n    assert 1\n',
])
def test_r32_conditional_and_appended_module_marks(text):
    assert info(text, "test_a")["skipped"]


def test_r32_long_skip_signatures_keep_a_full_digest():
    reason = "r" * 300
    base = f'import sys, pytest\npytestmark = [pytest.mark.skipif(sys.platform == "win32", reason="{reason}")]\n\n\ndef test_a():\n    assert 1\n'
    head = base.replace(")]\n", "), pytest.mark.skip]\n")
    assert set(info(head, "test_a")["skip_sig"]) - set(info(base, "test_a")["skip_sig"])


# =============================================================================
# Independent review round 33 (Codex) regressions
# =============================================================================

def test_r33_secrets_between_the_noun_and_the_separator_and_is_colon():
    assert "Hunter2" not in S.redact("- Must use password Hunter2 is invalid")
    assert "Hunter2" not in S.redact("password is: Hunter2")
    assert S.extract_criteria("- A password is required.") == ["A password is required."]


def test_r33_sub_headings_directly_under_a_plain_label():
    assert S.extract_criteria("Acceptance criteria:\n### Export\n- CSV available\n### Import\n- TSV accepted\n") == [
        "CSV available", "TSV accepted"]


def test_r33_nested_boolean_guards_keep_their_comparisons():
    old = ('import sys, pytest\n\n\ndef test_a():\n    (sys.platform == "win32" or sys.platform == "darwin") '
           'and pytest.skip("unsupported")\n    assert 1\n')
    new = old.replace('sys.platform == "win32"', 'sys.platform != "linux"')
    assert set(info(new, "test_a")["skip_sig"]) - set(info(old, "test_a")["skip_sig"])


def test_r33_deep_boolean_guards_stay_linear():
    expr = " and ".join(f"(a{i} or b{i})" for i in range(3000))
    text = f"import pytest\n\n\ndef test_a():\n    {expr} and pytest.skip('x')\n    assert 1\n"
    start = time.monotonic()
    assert info(text, "test_a")["skipped"]
    assert time.monotonic() - start < LINEAR_BUDGET_S


def test_r33_pr_reference_dedupe_is_linear():
    text = " ".join(f"#{n}" for n in range(1, 40001))
    start = time.monotonic()
    assert len(S.extract_pr_refs(text, "acme/x")) == 10
    assert time.monotonic() - start < 1.0


# =============================================================================
# Independent review round 34 (Codex) regressions
# =============================================================================

def test_r34_padded_credentials_and_attached_separators():
    for raw in ("- Must use password Hunter2==", "token abc123==", "password Hunter2: x"):
        assert "Hunter2" not in S.redact(raw) and "abc123" not in S.redact(raw), raw


def test_r34_sub_headings_after_bullets_under_a_plain_label_and_closing_titles():
    text = "Acceptance criteria:\n- Login works\n### Export\n- CSV available\n### Notes\n- see PR 12\n"
    assert S.extract_criteria(text) == ["Login works", "CSV available"]


def test_r34_long_if_guards_keep_a_full_digest():
    plats = ", ".join(f'"p{i:03d}"' for i in range(40))
    old = f'import sys, pytest\n\n\ndef test_a():\n    if sys.platform in [{plats}]:\n        pytest.skip("unsupported")\n    assert 1\n'
    new = old.replace('"p039"]', '"p039", "linux"]')
    assert set(info(new, "test_a")["skip_sig"]) - set(info(old, "test_a")["skip_sig"])


def test_r34_an_import_rebinding_the_test_name_removes_it():
    text = "def test_export():\n    assert result\n\n\nfrom app import test_export\n"
    assert not info(text, "test_export")["found"]
    cls = "class TestA:\n    def test_a(self):\n        assert 1\n\n\nfrom app import TestA\n"
    assert not info(cls, "test_a")["found"]


# =============================================================================
# Independent review round 35 (Codex) regressions
# =============================================================================

def test_r35_a_value_with_an_embedded_equals_is_redacted_whole():
    assert "summer" not in S.redact("password summer=2026")


def test_r35_an_inline_criterion_in_a_sub_heading_is_kept():
    text = "## Acceptance criteria\n- Login works\n### Acceptance criteria: CSV available\n"
    assert S.extract_criteria(text) == ["Login works", "CSV available"]


def test_r35_class_pytestmark_set_after_the_class():
    text = ('import pytest\n\n\nclass TestExport:\n    def test_a(self):\n        assert 1\n\n\n'
            'TestExport.pytestmark = pytest.mark.skip(reason="offline")\n')
    assert info(text, "test_a")["skipped"]


def test_r35_match_subjects_are_rendered_once():
    subject = "[" + ", ".join(str(i) for i in range(2000)) + "]"
    cases = "".join(f"    case {i}:\n        pass\n" for i in range(2000))
    text = f"import pytest\nmatch {subject}:\n{cases}\n\ndef test_a():\n    assert 1\n"
    start = time.monotonic()
    info(text, "test_a")
    assert time.monotonic() - start < LINEAR_BUDGET_S / 2


@pytest.mark.parametrize("status", ["**RETIRED**", "_Deprecated_", "`REMOVED`"])
def test_r35_a_markdown_formatted_retirement_is_caught(zgh, status):
    root, steward = zgh
    head = candidate(root, f"retire-{status.strip('*_`').lower()}", {"docs/SPEC.md": ZGH_SPEC.replace(
        "| ZGH-F004 Test2 same-group album forward | VERIFIED |", f"| ZGH-F004 Test2 same-group album forward | {status} |")})
    assert "FEATURE_REMOVED_UNAPPROVED" in {f["kind"] for f in steward.check_release("acme/zgh", head)["findings"]}


# =============================================================================
# Independent review round 36 (Codex) regressions
# =============================================================================

def test_r36_glued_separators_stay_inside_a_secret():
    assert "2026" not in S.redact("password summer;2026") and "summer" not in S.redact("password summer;2026")
    assert "CD!23" not in S.redact("password: ab;CD!23")
    assert S.redact("password: abc, then login") .endswith(", then login")


def test_r36_a_bullet_whose_text_starts_on_the_next_line():
    assert S.extract_criteria("Acceptance criteria:\n- Login works\n-\n  CSV available") == ["Login works", "CSV available"]


def test_r36_function_pytestmark_and_chained_class_marks():
    text = ('import pytest\n\n\ndef test_export():\n    assert 1\n\n\n'
            'test_export.pytestmark = [pytest.mark.skip(reason="offline")]\n')
    assert info(text, "test_export")["skipped"]
    names = [f"T{i}" for i in range(3000)]
    chained = ("import pytest\n" + "".join(f"class {n}:\n    pass\n" for n in names)
               + " = ".join(f"{n}.pytestmark" for n in names) + ' = pytest.mark.skip(reason="offline")\n'
               + "def test_a():\n    assert 1\n")
    start = time.monotonic()
    info(chained, "test_a")
    assert time.monotonic() - start < LINEAR_BUDGET_S / 2


# =============================================================================
# Independent review round 37 (Codex) regressions
# =============================================================================

def test_r37_leading_doubled_punctuation_and_escaped_quotes_stay_secret():
    assert "abc123" not in S.redact("password: ,abc123")
    assert "CD!23" not in S.redact("password: ab;;CD!23")
    assert "def567" not in S.redact('password is "abc\\"def567"')


def test_r37_ac_labels_with_text_on_the_next_line():
    assert S.extract_criteria("Acceptance criteria:\nAC1:\n  Login works\nAC2:\n  CSV available") == [
        "Login works", "CSV available"]


def test_r37_method_pytestmark_and_chained_mark_lists():
    text = ('import pytest\n\n\nclass TestExport:\n    def test_export(self):\n        assert 1\n\n\n'
            'TestExport.test_export.pytestmark = [pytest.mark.skip(reason="offline")]\n')
    assert info(text, "test_export")["skipped"]
    n = 6000
    marks = "[" + ", ".join("pytest.mark.integration" for _ in range(n)) + "]"
    chained = ("import pytest\n" + " = ".join(f"T{i}.pytestmark" for i in range(n)) + f" = {marks}\n"
               + "def test_a():\n    assert 1\n")
    start = time.monotonic()
    info(chained, "test_a")
    assert time.monotonic() - start < LINEAR_BUDGET_S / 2


# =============================================================================
# Independent review round 38 (Codex) regressions
# =============================================================================

def test_r38_escaped_single_quotes_stay_secret():
    assert "def567" not in S.redact("password is 'abc\\'def567'")


def test_r38_widened_method_pytestmark_and_dataclass_test_classes():
    base = ('import sys, pytest\n\n\nclass TestExport:\n    def test_export(self):\n        assert 1\n\n\n'
            'TestExport.test_export.pytestmark = [pytest.mark.skipif(sys.platform == "win32", reason="w")]\n')
    head = base.replace('pytest.mark.skipif(sys.platform == "win32", reason="w")', 'pytest.mark.skip(reason="w")')
    assert set(info(head, "test_export")["skip_sig"]) - set(info(base, "test_export")["skip_sig"])
    dc = ("from dataclasses import dataclass\n\n\n@dataclass\nclass TestExport:\n    def test_export(self):\n"
          "        assert 1\n")
    assert info(dc, "test_export")["skipped"]


# =============================================================================
# Independent review round 39 (Codex) regressions
# =============================================================================

def test_r39_yaml_doubled_quotes_stay_secret():
    assert "secret567" not in S.redact("password: 'it''s secret567'")


def test_r39_dataclass_without_init_and_annotation_only_declarations():
    keep = ("from dataclasses import dataclass\n\n\n@dataclass(init=False, eq=False)\nclass TestExport:\n"
            "    def test_export(self):\n        assert 1\n")
    assert not info(keep, "test_export")["skipped"]
    gen = keep.replace("init=False", "init=True")
    assert info(gen, "test_export")["skipped"]
    ann = "from typing import Callable\n\n\ndef test_export():\n    assert 1\n\n\ntest_export: Callable[[], None]\n"
    got = info(ann, "test_export")
    assert got["found"] and not got["skipped"] and got["asserts"] == 1


def test_r39_doubled_quote_pre_pass_is_linear():
    text = "password: 'a'' " * 8000
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S / 5


# =============================================================================
# Independent review round 40 (Codex) regressions
# =============================================================================

@pytest.mark.parametrize("raw", ["session_id: 'it''s abc567'", "mật khẩu là 'it''s abc567'",
                                 "password: 'it\\'s abc567' and label: ''"])
def test_r40_doubled_and_escaped_quotes_in_all_credential_forms(raw):
    assert "abc567" not in S.redact(raw)


def test_r40_explicit_collection_and_qualified_acceptance_headings():
    on = "class ExportChecks:\n    __test__ = True\n\n    def test_export(self):\n        assert 1\n"
    assert not info(on, "test_export")["skipped"]
    off = on.replace("    __test__ = True\n\n", "")
    assert info(off, "test_export")["skipped"]
    assert S.extract_criteria("## Acceptance criteria (required)\n- CSV available\n- PDF available") == [
        "CSV available", "PDF available"]


# =============================================================================
# Independent review round 41 (Codex) regressions
# =============================================================================

@pytest.mark.parametrize("raw,leak", [('password:\n  "alpha beta"', "beta"), ("password 'it''s abc567'", "abc567"),
                                      ('access_token "alpha beta"', "beta")])
def test_r41_next_line_unseparated_and_compound_quoted_credentials(raw, leak):
    assert leak not in S.redact(raw)


def test_r41_loose_quoted_pass_is_linear():
    text = 'password "a ' * 8000
    start = time.monotonic()
    S.redact(text)
    assert time.monotonic() - start < LINEAR_BUDGET_S / 5


@pytest.mark.parametrize("text,skipped", [
    ("class ExportChecks:\n    __test__ = True\n\n    def __init__(self):\n        pass\n\n"
     "    def test_export(self):\n        assert 1\n", True),
    ("class ExportChecks:\n    __test__: bool = True\n\n    def test_export(self):\n        assert 1\n", False),
    ("class ExportChecks:\n    def test_export(self):\n        assert 1\n", True),
])
def test_r41_collection_flags(text, skipped):
    assert info(text, "test_export")["skipped"] is skipped


def test_r41_formatted_qualified_acceptance_label():
    assert S.extract_criteria("**Acceptance criteria** (required):\n- CSV available\n- PDF available") == [
        "CSV available", "PDF available"]


# --- Owner Requirement First (dt_5154d07db24346eb) ----------------------------
# The owner's explicit words and amendments are the requirement. SpecGuard
# reports both sides: a requirement left uncovered (CRITERION_UNCOVERED, as
# before) and user-visible behavior an executor added beyond the request
# (UNAPPROVED_ADDED_BEHAVIOR, advisory: routed like SCOPE_DRIFT, never a block).

PIN_REQUEST = ("WGT-F002 owner request: login is PIN only, one simple flow, no extra phone confirmation.\n"
               "Acceptance criteria:\n- Login asks for the PIN only\n"
               "- An upgrade keeps the existing PIN and all customer data")


def added_findings(steward, state=None):
    return [f for f in steward.store.findings(state=state) if f["kind"] == "UNAPPROVED_ADDED_BEHAVIOR"]


def test_orf_extract_added_behavior_forms_and_false_positives():
    text = ("Summary of the change.\n"
            "Added behavior: mandatory PIN rotation every 90 days\n"
            "- **Added user-visible behavior:**\n  - phone confirmation on a new device\n  - a lockout banner\n"
            "Hành vi thêm: yêu cầu xác nhận qua điện thoại\n"
            "Added behavior: none\n"
            "Hành vi thêm: không có\n"
            "We documented the Added behavior: label in the README.\n"     # a mention, not a report
            "on a line starting 'Added behavior:', anything user-visible\n"  # the echoed contract
            "Risk: a 4-digit PIN is guessable; reported, not changed\n")
    assert S.extract_added_behavior(text) == [
        "mandatory PIN rotation every 90 days", "phone confirmation on a new device", "a lockout banner",
        "yêu cầu xác nhận qua điện thoại"]
    assert S.extract_added_behavior("Added behavior: none.\nAdded behavior: N/A") == []
    assert S.extract_added_behavior(None) == []


def test_orf_pin_only_owner_regression_flags_invented_rotation_and_phone_confirmation(world):
    """The ZGH owner example: PIN-only login, upgrade keeps PIN and data. An
    executor may report a risk, but a silently added mandatory rotation or
    phone confirmation is flagged to the existing owner route (not blocked)."""
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[50] = {**merged_pr(50, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} and {ac2}.\n"
                          "Added behavior:\n- mandatory PIN rotation every 90 days\n"
                          "- phone confirmation before the first login\n"
                          "Risk: a 4-digit PIN is guessable (reported for the owner, nothing added)"}
    complete(steward, "dt_pin", "TMCP-DONE: #50")
    added = added_findings(steward)
    assert sorted(f["detail"]["added"] for f in added) == ["mandatory PIN rotation every 90 days",
                                                          "phone confirmation before the first login"]
    assert {f["action"] for f in added} == {"ask_muse"} and {f["severity"] for f in added} == {"medium"}
    assert "CRITERION_UNCOVERED" not in kinds(steward)        # both owner requirements are covered
    assert "Risk" not in json.dumps([f["detail"] for f in added])   # a risk report is not a finding
    assert all(f["kind"] != "UNAPPROVED_ADDED_BEHAVIOR" for f in
               steward.store.findings() if f["finding_key"] in steward.withheld("WGT-F002"))
    assert steward.withheld("WGT-F002") == []                 # advisory: verified status not withheld


def test_orf_uncovered_owner_requirement_is_still_flagged(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1 = steward.store.criteria_of(out["intent_id"])[0]["criterion_id"]
    gh.prs[51] = {**merged_pr(51, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1}.\nAdded behavior: none"}
    complete(steward, "dt_pin", "TMCP-DONE: #51")
    uncovered = [f for f in steward.store.findings() if f["kind"] == "CRITERION_UNCOVERED"]
    assert [f["detail"]["text"] for f in uncovered] == ["An upgrade keeps the existing PIN and all customer data"]
    assert added_findings(steward) == []


def test_orf_owner_amendment_makes_the_added_behavior_requested(world):
    """An explicit owner amendment is the requirement too: once the owner asks
    for it, a report citing the amendment's criterion is not flagged. The
    earlier flag is not cleared automatically (it was already routed)."""
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[52] = {**merged_pr(52, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior: lock the app after 5 wrong PINs"}
    complete(steward, "dt_pin", "TMCP-DONE: #52")
    assert len(added_findings(steward, state="proposed")) == 1
    amend = steward.on_intake(source="chatgpt", request_key="pin-amend", task_ref=None,
                              target="hp/wgt-claude",
                              text="Also: the app must lock after 5 wrong PINs",
                              metadata={"trace": {"amends": "dt_pin"}})
    ac3 = steward.store.criteria_of(out["intent_id"])[-1]["criterion_id"]
    assert amend["version"] == 2 and ac3.endswith(".ac3")
    gh.prs[52]["body"] = (f"Covers {ac1} {ac2}.\nAdded behavior: lock the app after 5 wrong PINs ({ac3})\n"
                          f"Added behavior: lockout message on the PIN screen ({ac3})")
    result = complete(steward, "dt_pin", "TMCP-DONE: #52, re-verified after the owner amendment")
    assert not any(k.startswith("UNAPPROVED_ADDED_BEHAVIOR") for k in result.get("new_findings") or [])
    assert len(added_findings(steward)) == 1


def test_orf_recorded_approval_ref_covers_an_addition_but_is_never_inferred(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]},
           approvals=["owner:2026-12-23/lockout"])
    gh.prs[53] = {**merged_pr(53, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": "Added behavior: wrong-PIN lockout (owner:2026-12-23/lockout).\n"
                          "Added behavior: SMS code (approved by the owner)\n"           # words, no ref
                          "Added behavior: PIN expiry (owner:2026-12-23/lockout-v2)"}  # another ref
    complete(steward, "dt_pin", "TMCP-DONE: #53")
    assert sorted(f["detail"]["added"] for f in added_findings(steward)) == [
        "PIN expiry (owner:2026-12-23/lockout-v2)", "SMS code (approved by the owner)"]


def test_orf_legitimate_bug_fix_in_scope_is_neither_drift_nor_added_behavior(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="bug", text="Bug: WGT-F002 route picker loses the selected route after save",
           impact={"module": ["routes"]}, change_class=["bug"])
    gh.prs[54] = {**merged_pr(54, ["app/routes/picker.js", "docs/REQUIREMENTS.md"]),
                  "body": "Root cause: the save handler reset the selection.\nAdded behavior: none"}
    complete(steward, "dt_bug", "TMCP-DONE: #54")
    assert not {"SCOPE_DRIFT", "UNAPPROVED_ADDED_BEHAVIOR", "CHANGE_CLASS_MISMATCH"} & set(kinds(steward))


def test_orf_drift_outside_scope_is_still_reported_alongside(world):
    steward, gh = world["steward"], world["gh"]
    intake(steward, key="bug", text="Bug: WGT-F002 route picker loses the selected route after save",
           impact={"module": ["routes"]}, change_class=["bug"])
    gh.prs[55] = {**merged_pr(55, ["app/routes/picker.js", "app/forward/album.js", "docs/REQUIREMENTS.md"]),
                  "body": "Added behavior: albums now need a confirmation tap"}
    complete(steward, "dt_bug", "TMCP-DONE: #55")
    assert {"SCOPE_DRIFT", "UNAPPROVED_ADDED_BEHAVIOR"} <= set(kinds(steward))


def test_orf_report_only_mode_records_without_dispatch_and_propose_routes_once(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[56] = {**merged_pr(56, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior: mandatory PIN rotation"}
    complete(steward, "dt_pin", "TMCP-DONE: #56")
    steward.run_cycle()
    assert world["submitted"] == [] and len(added_findings(steward)) == 1      # dry_run: report only
    proposing = world["build"](mode="propose")
    proposing.run_cycle()
    proposing.run_cycle()
    keys = [s["idempotency_key"] for s in world["submitted"]]
    assert sum(k.startswith("steward:UNAPPROVED_ADDED_BEHAVIOR:") for k in keys) == 1


def test_orf_owner_simplification_never_suppresses_an_existing_safety_check(tmp_path):
    """"Simple PIN-only" is not an approval to drop an existing protection:
    removing the release's wrong-PIN lockout is still BEHAVIOR_REMOVED."""
    root = tmp_path / "pin"
    (root / ".projectflow").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "app").mkdir()
    (root / ".projectflow/traceability.json").write_text(json.dumps({
        "schema": S.MANIFEST_SCHEMA, "repo": "acme/pin", "feature_prefix": "PIN-F", "spec": "docs/SPEC.md",
        "inventory": ".projectflow/feature_inventory.json"}))
    (root / ".projectflow/feature_inventory.json").write_text(json.dumps({
        "schema": S.INVENTORY_SCHEMA, "features": {"PIN-F002": {
            "owner": "muse:release", "expected": "wrong PINs lock the login",
            "markers": [{"path": "app/Login.java", "contains": "lockAfterWrongPins("}]}}}))
    (root / "docs/SPEC.md").write_text("| Feature | Status |\n|---|---|\n| PIN-F002 Wrong-PIN lockout | VERIFIED |\n")
    login = "class Login {\n  void check(String pin) { lockAfterWrongPins(); }\n}\n"
    (root / "app/Login.java").write_text(login)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "release")
    git(root, "tag", "rel")
    steward = S.SpecSteward(S.StewardStore(tmp_path / "p.db"),
                            S.StewardConfig(enabled=True, repos={"acme/pin": str(root)}), clock=Clock())
    steward.accept_release("acme/pin", "rel", "release-owner")
    (root / "app/Login.java").write_text(login.replace(" lockAfterWrongPins(); ", " "))
    git(root, "commit", "-qam", "simplify login: PIN only")
    result = steward.check_release("acme/pin", git(root, "rev-parse", "HEAD"))
    assert [(f["kind"], f["feature_id"]) for f in result["findings"]] == [("BEHAVIOR_REMOVED", "PIN-F002")]


def test_orf_agents_receive_the_rule_through_existing_channels():
    from terminal_mcp import orchestration_policy as op
    from terminal_mcp import work_policy as wp
    from terminal_mcp.direct_task import completion_instruction, find_marker
    assert op.OWNER_REQUIREMENT_FIRST in op.SERVER_INSTRUCTIONS            # ChatGPT, on initialize
    assert op.OWNER_REQUIREMENT_FIRST in wp.CANONICAL_POLICY               # -work executors
    text = completion_instruction("dt_0123456789abcdef")                    # every supervised task
    assert op.EXECUTOR_OWNER_REQUIREMENT_FIRST in text
    assert "TMCP-DONE:" not in text and find_marker(text, "dt_0123456789abcdef") is None
    assert S.extract_added_behavior(text) == []                            # the echo is not a report
    assert op.ORCHESTRATION_POLICY_VERSION == "1.7.1" and wp.WORK_POLICY_VERSION == "1.1.1"


def test_orf_offline_re_evaluation_never_clears_an_open_addition(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[57] = {**merged_pr(57, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior: mandatory PIN rotation"}
    complete(steward, "dt_pin", "TMCP-DONE: #57")
    assert len(added_findings(steward, state="proposed")) == 1
    gh.offline = True
    complete(steward, "dt_pin", "TMCP-DONE: #57 (re-check)")
    for _ in range(10):
        steward.run_cycle()
    assert steward.store.intent_by_task("dt_pin")["evidence"]["evidence_unavailable"] is True
    assert len(added_findings(steward, state="proposed")) == 1       # unknown never resolves a finding


# --- Owner Requirement First: independent review round 1 (codex-review-orf-1) --

def test_orf_r1_executor_is_told_to_report_in_the_pr_description():
    """A bare DONE marker carries no detail, so a report line printed before
    it never reaches SpecGuard; the PR description does."""
    from terminal_mcp import orchestration_policy as op
    assert "In the PR description" in op.EXECUTOR_OWNER_REQUIREMENT_FIRST
    assert "best effort" not in op.EXECUTOR_OWNER_REQUIREMENT_FIRST.lower()   # optional hint, no new format
    assert len(op.SERVER_INSTRUCTIONS.split()) <= 1300                       # original budget kept


def test_orf_r1_negated_citation_is_never_coverage(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]},
                 approvals=["owner:2026-12-23/lockout"])
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[60] = {**merged_pr(60, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\n"
                          "Added behavior: mandatory SMS confirmation (not authorized by owner:2026-12-23/lockout)\n"
                          f"Added behavior: PIN expiry, not part of {ac1}"}
    complete(steward, "dt_pin", "TMCP-DONE: #60")
    assert len(added_findings(steward, state="proposed")) == 2


def test_orf_r1_truncated_report_never_resolves_an_open_addition(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[61] = {**merged_pr(61, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior: mandatory PIN rotation"}
    complete(steward, "dt_pin", "TMCP-DONE: #61")
    gh.prs[61]["body"] = (f"Covers {ac1} {ac2}.\nAdded behavior:\n"
                          + "".join(f"- extra item {n}\n" for n in range(S.MAX_ADDED_ITEMS))
                          + "- mandatory PIN rotation\n")
    complete(steward, "dt_pin", "TMCP-DONE: #61 (updated)")
    rotation = [f for f in added_findings(steward) if f["detail"]["added"] == "mandatory PIN rotation"]
    assert [f["state"] for f in rotation] == ["proposed"]


def test_orf_r1_blank_line_and_numbered_lists_are_read():
    assert S.extract_added_behavior("Added behavior:\n\n1. Mandatory PIN rotation\n2) Phone confirmation\n\n"
                                    "Next paragraph\n- not part of the list") == ["Mandatory PIN rotation",
                                                                                 "Phone confirmation"]
    assert S.extract_added_behavior("Added behavior:\n\nSome later paragraph\n- a bullet elsewhere") == []


def test_orf_r1_cosmetic_edit_keeps_the_same_finding(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[62] = {**merged_pr(62, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior: Mandatory PIN rotation"}
    complete(steward, "dt_pin", "TMCP-DONE: #62")
    gh.prs[62]["body"] = f"Covers {ac1} {ac2}.\nAdded behavior:  Mandatory  PIN rotation."
    result = complete(steward, "dt_pin", "TMCP-DONE: #62 (typo fixed)")
    assert len(added_findings(steward)) == 1 and added_findings(steward)[0]["state"] == "proposed"
    assert not any(k.startswith("UNAPPROVED_ADDED_BEHAVIOR") for k in result.get("new_findings") or [])


# --- Owner Requirement First: independent review round 2 (codex-review-orf-2) --

def _pin_world(world, number, body):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]},
                 approvals=["owner:2026-12-23/lockout"])
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[number] = {**merged_pr(number, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                      "body": f"Covers {ac1} {ac2}.\n" + body.format(ac1=ac1)}
    complete(steward, "dt_pin", f"TMCP-DONE: #{number}")
    return steward, gh, ac1


def test_orf_r2_partial_citation_tokens_are_not_coverage(world):
    steward, _, ac1 = _pin_world(world, 70, "Added behavior: phone confirmation ({ac1}-obsolete)\n"
                                            "Added behavior: PIN expiry ({ac1}0)\n"
                                            "Added behavior: SMS code (owner:2026-12-23/lockoutX)")
    assert len(added_findings(steward, state="proposed")) == 3


def test_orf_r2_negation_elsewhere_does_not_cancel_an_explicit_approval(world):
    steward, _, ac1 = _pin_world(world, 71, "Added behavior: PIN login without phone confirmation "
                                            "(approved by owner:2026-12-23/lockout)\n"
                                            "Added behavior: no-reuse rule for old PINs, per {ac1}.\n"
                                            "Added behavior: lockout banner (not approved: owner:2026-12-23/lockout)")
    assert [f["detail"]["added"] for f in added_findings(steward, state="proposed")] == [
        "lockout banner (not approved: owner:2026-12-23/lockout)"]


def test_orf_r2_missing_clipped_or_cited_later_never_clears(world):
    steward, gh, _ = _pin_world(world, 72, "Added behavior: mandatory PIN rotation")
    del gh.prs[72]["body"]                                   # resolver omitted the field
    complete(steward, "dt_pin", "TMCP-DONE: #72 (re-check)")
    assert len(added_findings(steward, state="proposed")) == 1
    gh.prs[72]["body"] = "x" * 20000                 # clipped at the resolver limit
    complete(steward, "dt_pin", "TMCP-DONE: #72 (re-check 2)")
    assert len(added_findings(steward, state="proposed")) == 1
    gh.prs[72]["body"] = "Added behavior: mandatory PIN rotation (owner:2026-12-23/lockout)"
    complete(steward, "dt_pin", "TMCP-DONE: #72 (re-check 3)")    # a later claim never clears a flag
    assert len(added_findings(steward, state="proposed")) == 1


def test_orf_r2_a_list_never_crosses_from_one_pr_body_into_the_next(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[73] = {**merged_pr(73, ["app/routes/login.js"]), "body": f"Covers {ac1}.\nAdded behavior:"}
    gh.prs[74] = {**merged_pr(74, ["docs/REQUIREMENTS.md"]),
                  "body": f"- Preserve existing PIN and user data ({ac2})\n- keeps the lockout"}
    complete(steward, "dt_pin", "TMCP-DONE: #73 #74")
    assert added_findings(steward) == []


# --- Owner Requirement First: independent review round 3 (codex-review-orf-3) --

def test_orf_r3_pr_reference_overflow_never_resolves(world):
    steward, gh, _ = _pin_world(world, 80, "Added behavior: mandatory PIN rotation")
    for n in range(1, S.MAX_PR_REFS + 1):
        gh.prs[n] = {**merged_pr(n, ["docs/REQUIREMENTS.md"]), "body": "Added behavior: none"}
    complete(steward, "dt_pin", "TMCP-DONE: " + " ".join(f"#{n}" for n in range(1, S.MAX_PR_REFS + 1)) + " #80")
    assert len(added_findings(steward, state="proposed")) == 1      # #80 is past the cap: not read


def test_orf_r3_clipped_completion_reason_never_resolves(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]})
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[81] = {**merged_pr(81, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}."}
    complete(steward, "dt_pin", "TMCP-DONE #81\nAdded behavior: mandatory phone confirmation")
    assert len(added_findings(steward, state="proposed")) == 1
    steward.store.update_intent(out["intent_id"], evaluated_at=None)
    with steward.store._tx() as c:      # the only settlement now holds a reason clipped at the limit
        c.execute("UPDATE settlements SET reason = ?", ("v" * 2000,))
    steward.evaluate(out["intent_id"])
    assert len(added_findings(steward, state="proposed")) == 1


def test_orf_r3_coverage_is_decided_per_key_regardless_of_source_order(world):
    for first, second in (("owner:2026-12-23/LOCKOUT", "owner:2026-12-23/lockout"),
                          ("owner:2026-12-23/lockout", "owner:2026-12-23/LOCKOUT")):
        steward, gh = world["build"](store_path=world["tmp"] / f"k-{first[-1]}.db"), world["gh"]
        out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]},
                     approvals=["owner:2026-12-23/lockout"])
        ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
        gh.prs[82] = {**merged_pr(82, ["app/routes/login.js"]),
                      "body": f"Covers {ac1}.\nAdded behavior: mandatory SMS ({first})"}
        gh.prs[83] = {**merged_pr(83, ["docs/REQUIREMENTS.md"]),
                      "body": f"Covers {ac2}.\nAdded behavior: mandatory SMS ({second})"}
        complete(steward, "dt_pin", "TMCP-DONE: #82 #83")
        assert len(added_findings(steward, state="proposed")) == 1


# --- Owner Requirement First: independent review round 4 (codex-review-orf-4) --

def test_orf_r4_covered_report_never_resolves_on_partial_evidence(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]},
                 approvals=["owner:2026-12-23/lockout"])
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[90] = {**merged_pr(90, ["app/routes/login.js"]),
                  "body": f"Covers {ac1}.\nAdded behavior: mandatory SMS (owner:2026-12-23/LOCKOUT)"}
    gh.prs[91] = {**merged_pr(91, ["docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac2}.\nAdded behavior: mandatory SMS (owner:2026-12-23/lockout)"}
    complete(steward, "dt_pin", "TMCP-DONE: #90 #91")
    assert len(added_findings(steward, state="proposed")) == 1
    gh.prs.pop(90)                                   # #90 now unreadable, #91 still says "covered"
    for _ in range(10):
        steward.store.update_intent(out["intent_id"], evaluated_at=None)
        steward.evaluate(out["intent_id"])
    assert len(added_findings(steward, state="proposed")) == 1


def test_orf_r4_loose_list_items_are_all_read():
    assert S.extract_added_behavior("Added behavior:\n- Mandatory PIN rotation\n\n- Mandatory phone confirmation\n"
                                    "\nNext section") == ["Mandatory PIN rotation", "Mandatory phone confirmation"]


# --- Owner Requirement First: independent review round 5 (codex-review-orf-5) --

def test_orf_r5_wrapped_items_are_joined_and_a_vanished_report_never_clears(world):
    assert S.extract_added_behavior("Added behavior:\n- Mandatory PIN rotation every 90 days\n"
                                    "  for all existing accounts.\n- Mandatory phone confirmation\n") == [
        "Mandatory PIN rotation every 90 days for all existing accounts.", "Mandatory phone confirmation"]
    steward, gh, _ = _pin_world(world, 95, "Added behavior:\n- mandatory PIN rotation\n- mandatory phone confirmation")
    assert len(added_findings(steward, state="proposed")) == 2
    gh.prs[95]["body"] = "Added behavior: none"          # whatever the reason, absence is not approval
    complete(steward, "dt_pin", "TMCP-DONE: #95 (re-check)")
    assert len(added_findings(steward, state="proposed")) == 2


def test_orf_r5_key_ignores_spacing_and_a_final_period_only():
    assert S._added_key("Lock the app after 5 wrong PINs") == S._added_key("  Lock the  app after 5 wrong PINs.")
    assert S._added_key("Lock the app after 5 wrong PINs") != S._added_key("Lock the app after 3 wrong PINs")
    assert S._added_key("Lock the app") != S._added_key("lock the app")


# --- Owner Requirement First: independent review round 6 (codex-review-orf-6) --

def test_orf_r6_identifiers_and_plain_remarks_keep_behaviors_distinct(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]},
                 approvals=["owner:public-name"])
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[96] = {**merged_pr(96, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior:\n- Expose owner_email in public profiles\n"
                          "- Show customer data (emails)"}
    complete(steward, "dt_pin", "TMCP-DONE: #96")
    assert len(added_findings(steward, state="proposed")) == 2
    gh.prs[96]["body"] = (f"Covers {ac1} {ac2}.\nAdded behavior:\n- Expose owner_name in public profiles "
                          "(owner:public-name)\n- Show customer data (names) (owner:public-name)")
    complete(steward, "dt_pin", "TMCP-DONE: #96 (re-check)")
    assert sorted(f["detail"]["added"] for f in added_findings(steward, state="proposed")) == [
        "Expose owner_email in public profiles", "Show customer data (emails)"]


# --- Owner Requirement First: independent review round 7 (codex-review-orf-7) --

def test_orf_r7_huge_item_is_bounded_and_linear():
    start = time.monotonic()
    S._added_key("SMS" + " " * 19000 + "confirmation")
    S.extract_added_behavior("Added behavior: SMS" + " " * 19000 + "confirmation")
    assert time.monotonic() - start < LINEAR_BUDGET_S
    assert all(len(x) <= S.MAX_ADDED_ITEM_CHARS for x in S.extract_added_behavior("Added behavior: " + "x" * 5000))


def test_orf_r7_key_keeps_the_behavior_text():
    assert S._added_key("Expose /users/") != S._added_key("Expose /users/by owner:export")


# --- Owner Requirement First: independent review round 8 (codex-review-orf-8) --

def test_orf_r8_a_clipped_item_never_yields_a_citation_or_resolves(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]}, approvals=["owner:export"])
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[97] = {**merged_pr(97, ["app/routes/login.js", "docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac1} {ac2}.\nAdded behavior: mandatory SMS"}
    complete(steward, "dt_pin", "TMCP-DONE: #97")
    gh.prs[97]["body"] = (f"Covers {ac1} {ac2}.\nAdded behavior: "
                          + "mandatory SMS".ljust(S.MAX_ADDED_ITEM_CHARS - 12) + "owner:export-v2")
    complete(steward, "dt_pin", "TMCP-DONE: #97 (re-check)")
    added = [f["detail"]["added"] for f in added_findings(steward, state="proposed")]
    assert "mandatory SMS" in added and len(added) == 2          # the clipped item is not "cited"


def test_orf_r8_case_distinct_paths_stay_distinct(world):
    steward, gh, _ = _pin_world(world, 98, "Added behavior: Expose /Admin")
    gh.prs[98]["body"] = "Added behavior: Expose /admin (owner:2026-12-23/lockout)"
    complete(steward, "dt_pin", "TMCP-DONE: #98 (re-check)")
    assert [f["detail"]["added"] for f in added_findings(steward, state="proposed")] == ["Expose /Admin"]


# --- Owner Requirement First: independent review round 9 (codex-review-orf-9) --
# Rounds 1-9 kept finding ways an automatic clear could hide a flag. Design:
# a flag is raised once and never cleared here; its route decides.

def test_orf_r9_punctuation_only_behaviors_stay_distinct(world):
    steward, gh, _ = _pin_world(world, 99, "Added behavior: Allow usernames starting with -")
    gh.prs[99]["body"] = "Added behavior: Allow usernames starting with ."
    complete(steward, "dt_pin", "TMCP-DONE: #99 (re-check)")
    assert len(added_findings(steward, state="proposed")) == 2


def test_orf_r9_a_narrower_re_settlement_never_clears(world):
    steward, gh = world["steward"], world["gh"]
    out = intake(steward, key="pin", text=PIN_REQUEST, impact={"module": ["routes"]}, approvals=["owner:sms"])
    ac1, ac2 = (c["criterion_id"] for c in steward.store.criteria_of(out["intent_id"]))
    gh.prs[41] = {**merged_pr(41, ["app/routes/login.js"]), "body": f"Covers {ac1}.\nAdded behavior: mandatory SMS"}
    gh.prs[42] = {**merged_pr(42, ["docs/REQUIREMENTS.md"]),
                  "body": f"Covers {ac2}.\nAdded behavior: mandatory SMS (owner:sms)"}
    complete(steward, "dt_pin", "TMCP-DONE: #41 #42")
    complete(steward, "dt_pin", "TMCP-DONE: #42 (rechecked)")
    assert [f["detail"]["added"] for f in added_findings(steward, state="proposed")] == ["mandatory SMS"]


# --- Owner Requirement First: independent review round 10 (codex-review-orf-10)

def test_orf_r10_a_resolved_flag_is_never_reopened_or_resent(world):
    steward, gh, _ = _pin_world(world, 100, "Added behavior: mandatory phone confirmation")
    flag = added_findings(steward)[0]
    steward.store.resolve_finding(flag["finding_key"], steward.clock())     # decided on its route
    complete(steward, "dt_pin", "TMCP-DONE: #100 (re-check)")
    assert [f["state"] for f in added_findings(steward)] == ["resolved"]


def test_orf_r10_a_bulleted_label_owns_only_its_nested_items():
    text = ("- Added behavior:\n  - None\n- Upgrade verification: existing PIN and data preserved\n"
            "- Tests: all passed\n")
    assert S.extract_added_behavior(text) == []
    assert S.extract_added_behavior("- Added behavior:\n  - Mandatory PIN rotation\n- Tests: all passed") == [
        "Mandatory PIN rotation"]
    assert S.extract_added_behavior("Added behavior:\n- Mandatory PIN rotation\n- Phone confirmation") == [
        "Mandatory PIN rotation", "Phone confirmation"]


# --- Owner Requirement First: independent review round 11 (codex-review-orf-11)

def test_orf_r11_resolution_is_respected_inside_the_upsert(world):
    steward, _, _ = _pin_world(world, 101, "Added behavior: mandatory PIN rotation")
    flag = added_findings(steward)[0]
    steward.store.resolve_finding(flag["finding_key"], steward.clock())   # resolved between read and write
    assert steward.store.upsert_finding(flag["finding_key"], "UNAPPROVED_ADDED_BEHAVIOR", intent_id=flag["intent_id"],
                                        task_ref=flag["task_ref"], feature_id=None, repo=REPO,
                                        detail={"added": "mandatory PIN rotation"}, now=steward.clock()) is False
    assert [f["state"] for f in added_findings(steward)] == ["resolved"]
    # regression kinds keep their reopen-on-recurrence semantics
    steward.store.upsert_finding("TEST_REMOVED:x", "TEST_REMOVED", intent_id=None, task_ref=None, feature_id=None,
                                 repo=REPO, detail={}, now=steward.clock())
    steward.store.resolve_finding("TEST_REMOVED:x", steward.clock())
    assert steward.store.upsert_finding("TEST_REMOVED:x", "TEST_REMOVED", intent_id=None, task_ref=None,
                                        feature_id=None, repo=REPO, detail={}, now=steward.clock()) is True


# --- Owner Requirement First: independent review round 12 (codex-review-orf-12)

def test_orf_r12_final_period_after_a_bracket_or_quote_is_cosmetic(world):
    assert S._added_key("phone confirmation (new devices only)") == \
        S._added_key("phone confirmation (new devices only).") == S._added_key("phone confirmation (new devices only)")
    assert S._added_key('banner "Locked"') == S._added_key('banner "Locked".')
    assert S._added_key("usernames starting with .") != S._added_key("usernames starting with")
    steward, gh, _ = _pin_world(world, 102, "Added behavior: mandatory phone confirmation (new devices only)")
    steward.store.resolve_finding(added_findings(steward)[0]["finding_key"], steward.clock())
    gh.prs[102]["body"] = "Added behavior: mandatory phone confirmation (new devices only)."
    complete(steward, "dt_pin", "TMCP-DONE: #102 (re-check)")
    assert [f["state"] for f in added_findings(steward)] == ["resolved"]
