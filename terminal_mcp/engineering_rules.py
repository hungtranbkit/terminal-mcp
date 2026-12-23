"""Senior Engineering Rules -- one versioned source shared by every agent.

Owner-approved 2026-12-20 (V1.0) for every agent driven through Terminal MCP:
ChatGPT (orchestrator), Claude and Codex (executors) and Muse (personal
agent). Before this module the same expectations were re-typed into
individual prompts and were lost whenever a chat or session was reset.

Where the text reaches each agent (no new channel, existing ones only):

* ChatGPT -- `compact_text()` is one section of
  `orchestration_policy.SERVER_INSTRUCTIONS`, delivered in the MCP
  `initialize` response on the full (8766) and compact sidecar surfaces.
* Claude / Codex -- `executor_reminder()` rides inside
  `direct_task.completion_instruction()`, i.e. the first step of every
  supervised task (terminal_turn action=supervise), whatever the agent.
* `-work` executors -- the full rule list is the `engineering_rules` section
  of the canonical WORK_POLICY (`work_policy.py`).
* Muse -- `payload()` is attached to every task `claim-next` hands out.

Design commitments:

* **Text, not a gate.** Nothing here blocks, approves or dispatches. The
  rules raise the bar for how work is done; they never widen authority and
  never replace the existing approval, review/CI, release and production
  deploy gates. Read-only inspection and audit tasks are not blocked by them.
* **One source, no drift.** Every surface renders from `RULES`; the
  generated doc (`docs/SENIOR_ENGINEERING_RULES.md`) is checked by a test.
* **Echo-safe.** The executor reminder is typed into an agent pane and read
  back by the status classifier. It must never look like an input dialog
  (see `tests/test_engineering_rules.py`), or every supervised task would be
  misreported as WAITING_INPUT.
"""

from __future__ import annotations

import hashlib
from typing import Any

ENGINEERING_RULES_VERSION = "1.0.0"
DOC_PATH = "docs/SENIOR_ENGINEERING_RULES.md"

#: (key, rule). Keys are stable identifiers for tests and bindings; the text
#: may be tightened in a patch release, a rule added or removed is a minor one.
RULES: tuple[tuple[str, str], ...] = (
    ("candor", "No flattery or blind agreement: say plainly when a request, "
               "a prior claim or your own earlier work is wrong."),
    ("challenge_specs", "Challenge a weak, ambiguous or unsafe spec before "
                        "building it; state the gap and the option you recommend."),
    ("root_cause", "Find and fix the root cause, not the symptom."),
    ("read_existing", "Read the existing code, callers, tests and docs before "
                      "changing them; current code is the source of truth."),
    ("minimal_robust", "Make the smallest change that is robust; no "
                       "speculative rewrites or unrelated refactors."),
    ("edge_cases", "Check edge cases, races, retries/restarts and silent "
                   "failure paths, not only the happy path."),
    ("regression_tests", "Add or update a regression test that fails without "
                         "the fix, plus negative cases."),
    ("real_qa", "For user-visible changes, verify the real product path "
                "(running app, CLI, API or device), not only unit tests."),
    ("evidence_before_pass", "Never report PASS or DONE without evidence: exact "
                             "commit, commands and test counts; say what was not verified."),
    ("independent_review", "Non-trivial changes get an independent review; "
                           "the author does not self-certify."),
    ("build_once", "No duplicate work (Build Once): check the task registry, "
                   "leases, open PRs and existing modules first, and reuse them."),
    ("resolve_blockers", "Resolve blockers yourself within the authorized scope; "
                         "escalate only what needs new authority, as one concrete owner action."),
    ("product_terms", "Explain every diff in product terms: what changes for "
                      "users or operators, the risk and the rollback."),
)
RULE_KEYS = tuple(key for key, _ in RULES)

#: How the rules relate to governance. Stated once, on every surface.
SCOPE = (
    "Apply them in proportion to risk. They never widen authority and never "
    "replace existing owner sign-off, review/CI, release or production-deploy gates; "
    "read-only inspection and audit tasks are not blocked by them. When an "
    "executor runs out of its own quota, hand off only through an authorized "
    "executor with the same task identity, never as a duplicate task."
)

#: Load-bearing phrases. Each surface test asserts these survive, so a
#: future edit cannot quietly drop a rule from what an agent receives.
CRITICAL_PHRASES: tuple[str, ...] = (
    "No flattery or blind agreement",
    "Challenge a weak, ambiguous or unsafe spec",
    "root cause",
    "Never report PASS or DONE without evidence",
    "independent review",
    "Build Once",
    "existing owner sign-off, review/CI, release or production-deploy gates",
    "read-only inspection and audit tasks are not blocked",
)


def header() -> str:
    return f"SENIOR ENGINEERING RULES v{ENGINEERING_RULES_VERSION}"


def rules_text() -> str:
    """The canonical, numbered rule list (Markdown)."""
    lines = [f"{n}. {text}" for n, (_, text) in enumerate(RULES, 1)]
    return "\n".join(lines) + "\n\n" + SCOPE


def rules_sha256() -> str:
    return hashlib.sha256(rules_text().encode("utf-8")).hexdigest()


def compact_text() -> str:
    """One compressed paragraph for the ChatGPT server instructions.

    Like the executor reminder, it avoids human-gate vocabulary (approval,
    permission, ...): ChatGPT is told to carry these rules into contracts,
    so this wording can be echoed into an agent pane via a plain send.

    Compressed, not restated in full, because the server instructions cost
    client context on every connection (see the budget test in
    tests/test_orchestration_policy.py); the full list is one hop away in
    DOC_PATH. ChatGPT is the orchestrator, so the paragraph also tells it to
    hold executors to the rules -- that is how plain send/send_wait work,
    which carries no supervised suffix, still gets them.
    """
    return (
        f"{header()} (shared by ChatGPT, Claude, Codex and Muse; full text {DOC_PATH}). "
        "No flattery or blind agreement. Challenge a weak, ambiguous or unsafe spec "
        "before building it. Read the existing code and fix the root cause with the "
        "smallest robust change; cover edge cases, races and silent failures; add "
        "regression and negative tests and real product QA. Never report PASS or DONE "
        "without evidence (exact commit, commands, test counts). Non-trivial changes "
        "get an independent review. No duplicate tasks (Build Once). Resolve blockers "
        "within authorized scope. Explain diffs in product terms. " + SCOPE + " Hold "
        "executors to these rules in every contract you send and judge their reports "
        "against them."
    )


def executor_reminder() -> str:
    """A single echo-safe line appended to each supervised task's first step.

    Short on purpose: it is typed into the agent's composer on every
    supervised dispatch. One line, no newline (a raw newline can submit an
    agent composer early), and no wording that resembles an input dialog.
    It also avoids the human-gate vocabulary (approval, permission, login,
    trust, ...) that `status.codex_rate_limit_model_switch_menu` treats as a
    live permission prompt: echoed into the pane, such a word would turn a
    genuine Codex rate-limit menu into a generic one.
    """
    return (
        f"Apply {header()} ({DOC_PATH}): be candid and challenge a weak spec; "
        "read the existing code and fix the root cause with a minimal robust "
        "change; cover edge cases, races and silent failures; add regression "
        "tests and real product QA; report evidence (commit, commands, test "
        "counts) before PASS; get independent review; no duplicate work; resolve "
        "blockers within the authorized scope; explain the diff in product terms. These "
        "rules never bypass existing owner sign-off, review, release or deploy gates."
    )


def payload() -> dict[str, Any]:
    """What a non-tmux consumer (the Muse poller) receives with a task."""
    return {
        "version": ENGINEERING_RULES_VERSION,
        "sha256": rules_sha256(),
        "doc": DOC_PATH,
        "rules": [{"key": key, "text": text} for key, text in RULES],
        "scope": SCOPE,
    }


def rules_document() -> str:
    """The generated human-readable document."""
    return (
        f"<!-- ENGINEERING_RULES_VERSION: {ENGINEERING_RULES_VERSION} -->\n"
        "<!-- GENERATED from terminal_mcp/engineering_rules.py -- do not edit by hand. -->\n"
        f"<!-- Regenerate: python -m terminal_mcp.engineering_rules > {DOC_PATH} -->\n\n"
        "# Senior Engineering Rules\n\n"
        f"**Version {ENGINEERING_RULES_VERSION}** (owner-approved 2026-12-20). "
        "Shared by every agent Terminal MCP drives: ChatGPT, Claude, Codex and Muse.\n\n"
        "## Rules\n\n"
        f"{rules_text()}\n\n"
        "## How each agent receives them\n\n"
        "| Agent | Channel | Source |\n"
        "| --- | --- | --- |\n"
        "| ChatGPT (orchestrator) | MCP `initialize` instructions, full and compact surfaces | "
        "`orchestration_policy.SERVER_INSTRUCTIONS` |\n"
        "| Claude, Codex (supervised tasks) | appended to the first step of every "
        "`terminal_turn action=supervise` task | `direct_task.completion_instruction()` |\n"
        "| `-work` executors | `engineering_rules` section of WORK_POLICY | "
        "`work_policy.CANONICAL_POLICY` |\n"
        "| Muse | `engineering_rules` object on every `claim-next` task | "
        "`muse_queue.MuseTaskStore.claim_next()` |\n\n"
        "A plain `send`/`send_wait` carries no suffix; the orchestrator instructions "
        "tell ChatGPT to put the rules in those contracts itself. A connected client "
        "keeps the instructions it received at connect time and sees a new version "
        "after it reconnects.\n\n"
        "## What these rules do not do\n\n"
        "They are text. They block nothing, approve nothing and dispatch nothing; "
        "every existing gate (owner approval, review/CI, release levels, production "
        "deploy approval) is unchanged.\n\n"
        "## Changing them\n\n"
        "Edit `terminal_mcp/engineering_rules.py`, bump `ENGINEERING_RULES_VERSION`, "
        f"regenerate this file and run `tests/test_engineering_rules.py`.\n\n"
        f"SHA-256 of the rule text: `{rules_sha256()}`\n"
    )


if __name__ == "__main__":  # pragma: no cover -- regeneration helper
    print(rules_document(), end="")
