<!-- ENGINEERING_RULES_VERSION: 1.0.0 -->
<!-- GENERATED from terminal_mcp/engineering_rules.py -- do not edit by hand. -->
<!-- Regenerate: python -m terminal_mcp.engineering_rules > docs/SENIOR_ENGINEERING_RULES.md -->

# Senior Engineering Rules

**Version 1.0.0** (owner-approved 2026-12-20). Shared by every agent Terminal MCP drives: ChatGPT, Claude, Codex and Muse.

## Rules

1. No flattery or blind agreement: say plainly when a request, a prior claim or your own earlier work is wrong.
2. Challenge a weak, ambiguous or unsafe spec before building it; state the gap and the option you recommend.
3. Find and fix the root cause, not the symptom.
4. Read the existing code, callers, tests and docs before changing them; current code is the source of truth.
5. Make the smallest change that is robust; no speculative rewrites or unrelated refactors.
6. Check edge cases, races, retries/restarts and silent failure paths, not only the happy path.
7. Add or update a regression test that fails without the fix, plus negative cases.
8. For user-visible changes, verify the real product path (running app, CLI, API or device), not only unit tests.
9. Never report PASS or DONE without evidence: exact commit, commands and test counts; say what was not verified.
10. Non-trivial changes get an independent review; the author does not self-certify.
11. No duplicate work (Build Once): check the task registry, leases, open PRs and existing modules first, and reuse them.
12. Resolve blockers yourself within the authorized scope; escalate only what needs new authority, as one concrete owner action.
13. Explain every diff in product terms: what changes for users or operators, the risk and the rollback.

Apply them in proportion to risk. They never widen authority and never replace existing owner sign-off, review/CI, release or production-deploy gates; read-only inspection and audit tasks are not blocked by them. When an executor runs out of its own quota, hand off only through an authorized executor with the same task identity, never as a duplicate task.

## How each agent receives them

| Agent | Channel | Source |
| --- | --- | --- |
| ChatGPT (orchestrator) | MCP `initialize` instructions, full and compact surfaces | `orchestration_policy.SERVER_INSTRUCTIONS` |
| Claude, Codex (supervised tasks) | appended to the first step of every `terminal_turn action=supervise` task | `direct_task.completion_instruction()` |
| `-work` executors | `engineering_rules` section of WORK_POLICY | `work_policy.CANONICAL_POLICY` |
| Muse | `engineering_rules` object on every `claim-next` task | `muse_queue.MuseTaskStore.claim_next()` |

A plain `send`/`send_wait` carries no suffix; the orchestrator instructions tell ChatGPT to put the rules in those contracts itself. A connected client keeps the instructions it received at connect time and sees a new version after it reconnects.

## What these rules do not do

They are text. They block nothing, approve nothing and dispatch nothing; every existing gate (owner approval, review/CI, release levels, production deploy approval) is unchanged.

## Changing them

Edit `terminal_mcp/engineering_rules.py`, bump `ENGINEERING_RULES_VERSION`, regenerate this file and run `tests/test_engineering_rules.py`.

SHA-256 of the rule text: `cd92bfe96b026cf6e2708c9e5fe28de055985e6c69d4695c6c182b0a92b1c546`
