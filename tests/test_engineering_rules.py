"""Senior Engineering Rules V1.0 reach every agent surface, and break nothing.

Owner-approved 2026-12-20. One source (`terminal_mcp/engineering_rules.py`)
feeds ChatGPT (MCP instructions, full and compact surfaces), Claude/Codex
(supervised-task suffix), `-work` executors (WORK_POLICY) and Muse (claim
payload). These tests pin propagation per agent plus the negative cases that
would make the change harmful: a rules text that reads as an input dialog, a
completion marker, a newline that submits the composer early, a rewritten
project policy file, or a gate that the text appears to waive.
"""

from __future__ import annotations

import pathlib
import textwrap

import pytest

from terminal_mcp import adapters, chatgpt_sidecar
from terminal_mcp import engineering_rules as er
from terminal_mcp import orchestration_policy as op
from terminal_mcp import work_policy as wp
from terminal_mcp.direct_task import (DirectTaskStore, DirectTaskSupervisor,
                                      completion_instruction, continuation_prompt,
                                      find_marker)
from terminal_mcp.muse_queue import MuseTaskStore
from terminal_mcp.server import mcp
from terminal_mcp.status import codex_rate_limit_model_switch_menu, detect_waiting_input

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

#: The owner's rule list, verbatim intent -> the key that carries it.
OWNER_RULES = {
    "no flattery/blind agreement": "candor",
    "challenge weak specs": "challenge_specs",
    "root cause": "root_cause",
    "read existing code": "read_existing",
    "minimal robust changes": "minimal_robust",
    "edge cases/races/silent bugs": "edge_cases",
    "regression tests": "regression_tests",
    "real product QA": "real_qa",
    "evidence before PASS": "evidence_before_pass",
    "independent review": "independent_review",
    "no duplicate tasks/Build Once": "build_once",
    "resolve blockers within approved scope": "resolve_blockers",
    "explain diffs in product terms": "product_terms",
}


# --------------------------------------------------------------- the source


def test_every_owner_rule_is_present_once_and_versioned():
    assert er.ENGINEERING_RULES_VERSION == "1.0.0"
    assert set(OWNER_RULES.values()) == set(er.RULE_KEYS)
    assert len(er.RULE_KEYS) == len(set(er.RULE_KEYS)) == 13
    text = er.rules_text()
    for phrase in er.CRITICAL_PHRASES:
        assert phrase in text, phrase


def test_generated_doc_is_current():
    doc = (REPO_ROOT / er.DOC_PATH).read_text(encoding="utf-8")
    assert doc == er.rules_document(), "regenerate: python -m terminal_mcp.engineering_rules"
    assert er.rules_sha256() in doc


def test_scope_preserves_governance_and_does_not_block_read_only_work():
    # Negative case for the owner's constraint: the text must say it does
    # not replace gates nor block read-only tasks -- on every surface.
    for surface in (er.rules_text(), er.compact_text(), er.payload()["scope"]):
        assert "existing owner sign-off, review/CI, release or production-deploy gates" in surface
        assert "read-only inspection and audit tasks are not blocked" in surface
    assert "never bypass existing owner sign-off, review, release or deploy gates" in er.executor_reminder()


# ------------------------------------------------------------------ ChatGPT


def test_chatgpt_full_surface_receives_the_rules_on_initialize():
    instructions = mcp.instructions or ""
    assert er.compact_text() in instructions
    for phrase in er.CRITICAL_PHRASES:
        assert phrase in instructions, phrase
    # Existing gates are untouched by the new section.
    assert "review gate stays DISABLED by default" in instructions
    assert "PRODUCTION DEPLOYMENT AND RELEASE REMAIN A SEPARATE, EXPLICIT USER APPROVAL STEP" in instructions
    assert op.ORCHESTRATION_POLICY_VERSION == "1.8.0"


def test_chatgpt_compact_sidecar_receives_the_same_rules():
    assert er.compact_text() in chatgpt_sidecar.compact_instructions()


# ----------------------------------------------------------- Claude / Codex


def _echo_windows(text: str):
    """The echoed prompt as a pane shows it, hard-wrapped at common widths,
    yielding every bottom-6-line window the classifiers scan."""
    for width in (60, 80, 100, 120, 160, 240):
        rows = textwrap.wrap(f"> goal {text}", width=width)
        for end in range(1, len(rows) + 1):
            yield width, "\n".join(rows[max(0, end - 6):end])


def test_supervised_suffix_carries_the_rules_for_every_agent_once():
    suffix = completion_instruction("dt_abc123")
    assert er.executor_reminder() in suffix
    assert "\n" not in suffix, "a raw newline can submit an agent composer early"
    # The dispatch needle the supervisor confirms delivery with is intact.
    assert "supervised task dt_abc123]" in suffix
    # Continuations do not repeat the rules (once per task, token-cheap).
    assert er.header() not in continuation_prompt("dt_abc123", 1, 6)


def test_echoed_rules_never_complete_or_block_the_task():
    task_id = "dt_abc123"
    echoed = "> goal " + completion_instruction(task_id)
    assert find_marker(echoed, task_id) is None


def test_echoed_rules_never_read_as_an_input_dialog():
    """Regression guard for the #201 false-WAITING_INPUT class: the rules
    mention quota hand-off and approval; neither may trip a dialog pattern
    in the status classifier or in the adapters' send guard."""
    text = completion_instruction("dt_abc123")
    for command in ("claude", "codex"):
        waiting, why = detect_waiting_input(f"> goal {text}", command=command)
        assert not waiting, why
    for width, window in _echo_windows(text):
        for command in ("claude", "codex"):
            waiting, why = detect_waiting_input(window, command=command)
            assert not waiting, (width, why, window)
        assert not adapters._match_any(adapters._WAITING_PATTERNS, window), (width, window)


#: Codex's real rate-limit advisory (captured 2026-12, see
#: tests/test_direct_task_lifecycle.py) -- must stay recognisable below an
#: echoed supervised prompt.
_CODEX_ADVISORY = (
    "Approaching rate limits",
    "Switch to gpt-6-luna for lower credit usage?",
    "› 1. Switch to gpt-6-luna                   Fast and affordable model for easier",
    "   tasks.",
    "2. Keep current model",
    "3. Keep current model (never show again)  Hide future rate limit reminders",
    "   about switching models",
    "enter select · esc back",
)


def test_echoed_rules_do_not_mask_the_codex_rate_limit_menu():
    """Regression: the first draft said "approval"; the advisory recogniser
    treats that word in its 12-line window as a live permission prompt, so a
    real Codex rate-limit menu below the echoed task read as a generic menu."""
    for width in (80, 120, 240):
        rows = textwrap.wrap("> goal " + completion_instruction("dt_abc123"), width=width)
        output = "\n".join([*rows, "● TMCP-DONE:dt_abc123", *_CODEX_ADVISORY])
        assert codex_rate_limit_model_switch_menu(output), width
    gate_words = ("permission", "approval", "approve", "allow", "trust", "login",
                  "password", "credential", "authenticate", "do you want to",
                  "run this command")
    # Every surface whose text can be echoed into a pane: the reminder
    # directly, the compact/full text via ChatGPT-written contracts.
    for surface in (er.executor_reminder(), er.compact_text(), er.rules_text()):
        lowered = surface.lower()
        assert not [w for w in gate_words if w in lowered], surface[:60]


class _Pane:
    def __init__(self, agent):
        self.agent = agent
        self.sent: list[str] = []

    def send(self, target, text, key):
        self.sent.append(text)
        return {"status": "SUBMIT_CONFIRMED"}

    def status(self, target):
        # Idle at the composer, like a fresh session: admission dispatches.
        return {"state": "IDLE",
                "reason": f"{self.agent} is back at its composer; current command is {self.agent!r}"}

    def tail(self, target, lines):
        return {"output": "\n".join(f"> {t}" for t in self.sent)}


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_supervise_types_the_rules_into_claude_and_codex(tmp_path, agent):
    pane = _Pane(agent)
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=pane.send,
                               status=pane.status, tail=pane.tail, settle_seconds=5)
    started = sup.start(f"{agent}-session", mode="agent", text="Fix the sync bug")
    assert started["status"] == "OK"
    assert len(pane.sent) == 1
    assert pane.sent[0].startswith("Fix the sync bug ")
    assert er.executor_reminder() in pane.sent[0]


def test_shell_mode_tasks_get_no_rules_text(tmp_path):
    # A shell step is a command line; appending prose would break it.
    pane = _Pane("bash")
    sup = DirectTaskSupervisor(DirectTaskStore(tmp_path / "direct.db"), send=pane.send,
                               status=pane.status, tail=pane.tail, settle_seconds=5)
    sup.start("shell-session", mode="shell", text="make test")
    assert pane.sent and er.header() not in pane.sent[0]


# ---------------------------------------------------------------------- Muse


def test_muse_claim_carries_the_rules_without_storing_them(tmp_path):
    store = MuseTaskStore(tmp_path / "muse_tasks.db")
    queued = store.submit("review PR 1")
    claimed = store.claim_next()
    assert claimed["engineering_rules"] == er.payload()
    assert claimed["engineering_rules"]["version"] == er.ENGINEERING_RULES_VERSION
    assert [r["key"] for r in claimed["engineering_rules"]["rules"]] == list(er.RULE_KEYS)
    # Additive and not persisted: a plain status read is unchanged, so a
    # rollback leaves nothing behind in muse_tasks.db.
    assert "engineering_rules" not in store.get(queued["id"])
    assert store.claim_next() is None


# ----------------------------------------------------------------- -work


def test_canonical_work_policy_has_the_rules_section(tmp_path):
    section = wp.split_sections(wp.CANONICAL_POLICY)["engineering_rules"]
    assert er.rules_text() in section
    assert wp.WORK_POLICY_VERSION == "1.2.0"


@pytest.fixture()
def project(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return str(tmp_path)


def test_legacy_project_policy_gets_rules_in_memory_without_rewrite(project):
    legacy = ("<!-- WORK_POLICY_VERSION: 1.0.0 -->\n# Work Policy\n\n"
              "## Execution Modes\n\nproject-specific modes\n")
    path = wp.policy_dir(project) / wp.POLICY_FILENAME
    path.parent.mkdir(parents=True)
    path.write_text(legacy, encoding="utf-8")
    policy = wp.load_policy(project)
    assert er.rules_text() in policy.section("engineering_rules")
    assert policy.section("modes") == "## Execution Modes\n\nproject-specific modes"
    assert path.read_text(encoding="utf-8") == legacy, "project file must not be rewritten"
    assert any("Senior Engineering Rules" in d for d in policy.drift)
    # The binding hashes what the task can load, so it differs from the file.
    assert policy.binding().policy_hash != wp._hash(legacy)


def test_project_defined_rules_section_is_kept(project):
    own = ("<!-- WORK_POLICY_VERSION: 1.2.0-proj.1 -->\n# Work Policy\n\n"
           "## Senior Engineering Rules\n\nproject wording, stricter\n")
    path = wp.policy_dir(project) / wp.POLICY_FILENAME
    path.parent.mkdir(parents=True)
    path.write_text(own, encoding="utf-8")
    policy = wp.load_policy(project)
    assert policy.section("engineering_rules") == "## Senior Engineering Rules\n\nproject wording, stricter"
    assert not any("Senior Engineering Rules section added" in d for d in policy.drift)
    # Review P3: replacing the shared rules is allowed but never silent.
    assert any("defines its own Senior Engineering Rules" in d for d in policy.drift)


def test_subset_load_still_carries_the_rules(project):
    """Review P3: a -work task asking only for "modes" still loads the rules."""
    wp.ensure_policy_file(project)
    loaded = wp.policy_for_task(project, sections=["modes"])
    assert "engineering_rules" in loaded["binding"]["sections_loaded"]
    assert er.rules_text() in loaded["text"]


def test_canonical_file_reports_no_rules_drift(project):
    wp.ensure_policy_file(project)
    assert not any("Senior Engineering" in d for d in wp.load_policy(project).drift)
