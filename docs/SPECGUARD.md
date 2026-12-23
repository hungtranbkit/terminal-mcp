# Terminal MCP – SpecGuard V1 (TMCP-F066)

Official name (owner-approved 2026-12-23). Earlier names, which keep the same
feature ID, tables and history: **Spec & Task Steward**, **Living Spec &
Task Traceability**. Code keeps the `spec_steward` spelling
(`terminal_mcp/spec_steward.py`, `spec_steward.db`). Config key is
`specguard:` (alias `spec_steward:`), CLI is `terminal-mcp-specguard`
(alias `terminal-mcp-steward`). `health()` / `report()` / the per-task
`specguard` view in `supervise_status` all carry the name and aliases.

The owner delegates work only through ChatGPT or Muse and never edits a
spec by hand. The steward keeps each repo's **existing** living spec honest
without a resident LLM session:

- **at delegation** it records what was asked (intent + provenance + impact
  map) and matches it against active work;
- **at completion** it compares what actually changed (PR diff, CI) with
  what was declared;
- **every 15 minutes** (fallback) and **once a day** (audit) it finds what
  the event path missed.

It proposes; it never edits a spec, never changes an approved expected
behavior, never marks a task DONE, never touches `main`, and never assumes
a device or live PASS. Status: IMPLEMENTED_NOT_LIVE_VERIFIED, off by
default, `dry_run` by default.

## 1. Per-repo standard (reuse, no second spec)

Each repo keeps its own canonical files and points at them from one small
manifest, `.projectflow/traceability.json` (the ProjectFlow directory the
repo already uses):

| key | meaning | terminal-mcp |
|---|---|---|
| `repo` | `owner/name` | `hungtranbkit/terminal-mcp` |
| `feature_prefix` | stable feature-ID prefix | `TMCP-F` |
| `spec` | the ONE canonical requirement/feature matrix | `docs/REQUIREMENTS.md` |
| `also_update` | files that also count as a spec update | `docs/CHATGPT_USAGE.md` |
| `changelog` | change history | REQUIREMENTS.md §19 |
| `context` / `handoff` | current context / handoff | `PROJECT_CONTEXT.md`, `HANDOFF-work-v1.md` |
| `test_matrix` | acceptance / test inventory | REQUIREMENTS.md §17 |
| `knowledge` | module → paths map (impact) | `.projectflow/knowledge/KNOWLEDGE_STATE.json` |
| `impact_markers` | path markers for api/data/config/ux | see file |

Feature rows: the first cell of a matrix row starts with the ID
(`| TMCP-F066 Spec & Task Steward … | STATUS |`). IDs are never reused.
Status words map onto one lifecycle — requested → approved → in_progress →
implemented → verified_live → deployed — see the legend in
`docs/REQUIREMENTS.md`. The steward never proposes more than the evidence
proves: merged + CI green ⇒ implemented at most.

**Convention (REQUIREMENTS.md "How agents should work" 3a):** new features
or behavior changes carry their intent (feature ID + intended behavior)
before or with the task; spec + test evidence are updated before verified
closure. Pure chore/refactor/read-only tasks are exempt (`docs_exempt`).
Normal in-scope completion needs no extra approval.

## 2. Delegation records and ingress audit

Intake fields (table `intents`): `source`, `request_key` (idempotency),
`task_ref`, `parent_ref`, `owner` (writer / target), `target`, `repo`,
`feature_ids`, `intended_behavior` (redacted, ≤600 chars), `impact`
{module, api, data, config, ux, dependencies, testcases — each a list or
`unknown`}, `change_kind` (behavior / refactor / chore / read_only /
behavior_change_of_approved / unknown), `approvals` (existing scope /
delegation IDs only — the steward never creates an approval),
`request_sha256`, `request_preview` (redacted, ≤240 chars), `started_at`,
`completed_at`, `outcome`, `evidence`. Every request that maps to an intent
is kept in `intent_requests`, so a deduplicated request is never lost.

Callers pass the declared part as `trace` metadata, e.g.

```json
{"trace": {"repo": "owner/name", "feature": ["TMCP-F066"], "parent": "muse:muse_…",
           "intended_behavior": "…", "impact": {"module": ["direct_task"], "api": "unknown"},
           "docs_exempt": "", "approvals": []}}
```

Anything not given is recorded as `unknown`. Historical rows are never
back-filled by guesswork.

| ingress path | durable task record | steward intake |
|---|---|---|
| ChatGPT → Claude/Codex `terminal_turn action=start` | `direct_tasks` (dt_, request key) | event-driven, `source=mcp:start` |
| ChatGPT → Claude/Codex `terminal_turn action=supervise` | `direct_tasks` | event-driven, `source=mcp:supervise` |
| ChatGPT → Muse (`enqueue_task target=muse`, `muse_task`) | `muse_tasks` (source forced by surface) | event-driven, `source=<surface>->muse` |
| Muse CLI submit / autonomy engine → Muse | `muse_tasks` (`cli` / `autonomy`) | timer scan, `source=<source>->muse` |
| Muse → Claude/Codex (Muse calls `terminal_turn`) | `direct_tasks` | event-driven; parent only when Muse passes `trace.parent` |
| plain `send` / `send_wait`, dashboard session input | none (audit `input_audit` hash + preview only) | not traced — no task exists; documented gap |
| dashboard task create (legacy queue) | `queue_tasks` | not in V1 (legacy queue has its own REQUIREMENTS gate) |
| manual records (handoff docs, PR text) | none | referenced as evidence only |

Redaction: `redaction.redact_text` plus a SpecGuard pass for credentials
typed in words (password / PIN / OTP / mật khẩu / token …, including
"PIN code: 1234"), emails, and long or spaced digit runs (phones,
accounts). Sensitive idempotency keys are stored as a hash. Free-form
customer names or addresses cannot be detected reliably. That is a known
limitation: delegations should not carry customer data. No secret, PIN or customer text is stored; only hashes, clipped
redacted previews and IDs.

## 2a. Never lose an instruction: versions, receipts, criteria

- Every request bound to an intent gets a **receipt** (`rcp_…`) in
  `intent_requests` with its version, kind (`intake` / `amendment` /
  `duplicate`), redacted preview and sha256.
- A follow-up message or Muse handoff note is an **amendment**
  (`trace.amends = <task id | intent id>`, or `on_amendment`): version +1,
  its own receipt, its criteria appended. Replays are idempotent.
- **Acceptance criteria** (table `criteria`) get stable IDs
  `<intent>.acN`. They are the union of `trace.acceptance`, every bullet
  under an acceptance heading (`Acceptance criteria:`, `Done when`,
  `Tiêu chí nghiệm thu` …), and bullets or sentences that state an
  obligation (must, never, keep, preserve, ensure, phải, không được, giữ,
  đảm bảo …). Criteria are distinct by normalised wording, and a
  retirement needs an explicit approval reference. Plain context bullets
  outside an acceptance section are not criteria, so declare them in
  `trace.acceptance` when in doubt. An acceptance section stays open across
  intro prose, sub-headings and prose between lists. It closes at a heading
  of the same or higher level, or at a label for a different kind of
  section (`Context:`, `Notes:`, `Out of scope:`, `Ghi chú:` …). When unsure,
  the steward keeps a line rather than drop it.
- **Dedupe keeps every distinct criterion.** A duplicate request becomes
  an amendment of the root intent, so its extra criteria survive.
- **Handoffs inherit.** A child whose `trace.parent` names a recorded
  intent or task carries the parent's active criteria.
- **Settlements.** Every settled task, whether the original or one that
  amended the intent, is a row in `settlements`. The intent completes only
  with its original task. Every settlement report counts as evidence, and
  a new or changed settlement re-opens evaluation.
- **Orphans.** A follow-up for an unrecorded intent (kept whole in the
  `orphans` table with all its criteria), or an intent whose
  task never appears in any registry (daily audit, after 1 h), becomes
  `ORPHAN_REQUEST`. It is kept and routed, never dropped. All of this lives
  in the durable store, so it survives restart, compaction and handoff.
- **Exact citation.** `int_x.ac1` is not satisfied by `int_x.ac10`. A
  later task that amended the intent contributes its own completion report
  as evidence.
- **Coverage.** At completion, every active criterion of a behavior change
  must be cited by ID (`int_….acN`) or short hash (`ac:<8 hex>`) in the
  completion report or PR body. Otherwise `CRITERION_UNCOVERED` is routed
  to the task owner with the receipt and evidence. A late amendment
  re-opens the evaluation.

## 2b. Change classification (multi-label)

Labels at intake: `bug`, `feature`, `upgrade`, `refactor`, `security`,
`data`, `release`, `chore`, `docs`, `read_only`. A declared
`trace.change_class` (string or list) wins. Otherwise deterministic EN/VI
cues are used, else `unknown`. At completion the actual diff is classified
by path (data / security / release / upgrade / behavior). Undeclared
data/security/release/upgrade, or a "refactor/chore/docs" that changes
behavior, is `CHANGE_CLASS_MISMATCH` (ask Muse). Bug vs feature cannot be
told from paths and is never inferred from the diff.

## 2c. Release feature inventory (independent of candidate tests)

`.projectflow/feature_inventory.json` (`tmcp-feature-inventory/1`) lists the
protected behavior per feature: owner, expected behavior, tests (path +
name), code markers (`contains`, plus optional `disabled_if`: a literal
substring or list of substrings, never a regex), and `qa_required`. At most
200 tests, markers or `disabled_if` conditions per feature; a larger
inventory is refused, not truncated. `check-candidate` compares a candidate with the **last
accepted release's own inventory** (`accept-release`, by the release
owner, stored as the resolved commit SHA so a moving branch can never
become its own baseline), not with what the candidate says about itself.
All reads use resolved SHAs; a ref that does not resolve, or any git read
failure (timeout, oversize > 4 MiB, bad object), is an error and never a
"removed" verdict. Bounded: ≤500 features, ≤200 items each, 120 s.

For Python test files the check is exact: it reads the syntax tree (`ast`)
to find the function (top level or in a class), its decorators, the
enclosing classes' decorators and `pytestmark`, the module's `pytestmark`,
`__test__ = False` and `pytest.skip(..., allow_module_level=True)` in any
layout, and skip calls in its body. Assertions are counted on the tree, so
comments never count. If an inventory entry cannot be resolved even in the
accepted release, the finding is INVENTORY_ITEM_UNRESOLVED (fix the
inventory), never TEST_REMOVED. A skip counts as new (TEST_SKIPPED) when
the candidate disables the test in a way the accepted release did not:
an added skip, a widened one (`skipif(win32)` becomes `skip`), a module skip
moved out of its `if`, a `pytest.param(..., marks=skip)` case (also through a
module-level case list), or a class pytest would no longer collect
(`TestExport` renamed to `ExportHelper`). Skips the accepted release already
had are not reported again. For other languages, a named test is found by
exact identity: the name must start at a word
boundary, and an identifier name must also end at one. So
`disabled_test_x` or `test_x_old` counts as the removal of `test_x`, and a
declaration line wins over a mere mention. A title only counts as the
first argument of a test call (`test("album", …)`, also as a multi-line
call), never inside an assertion. Its block ends before the next
test's decorators. Skips that count: pytest `skip`/`skipif`/`xfail`,
`unittest.skip*`/`expectedFailure`/`skipTest`, JS `.skip`/`.todo`/`x…`,
JUnit `@Disabled`/`@Ignore`, and file-level skips (`pytestmark = …skip`,
`__test__ = False`, `pytest.skip(…, allow_module_level=True)`). These
checks are lexical heuristics over the named tests and markers, not a test
runner. A skip spelled some other way, or a deliberately obfuscated
disable, needs a marker or a `disabled_if` condition in the inventory:

| finding | trigger |
|---|---|
| INVENTORY_ENTRY_REMOVED | candidate dropped the feature's entry |
| FEATURE_REMOVED_UNAPPROVED | spec row gone or marked deprecated/retired/removed |
| TEST_REMOVED / TEST_SKIPPED / TEST_WEAKENED | named test missing / skip-marked / fewer assertions |
| BEHAVIOR_REMOVED / BEHAVIOR_DISABLED | marker gone / `disabled_if` matches |
| MISSING_QA_EVIDENCE | `qa_required` and no QA ref for this exact code (the ref is the candidate, or differs from it only by the inventory file) |

Any of these keeps the feature in `withheld_features`: no PROPOSED_STATUS
toward verified, until a later check no longer finds it (auto-resolved) or
the **release owner records the retirement explicitly**:
`terminal-mcp-specguard retire --repo owner/name --feature ID --approval
REF --by WHO`, where REF must look like an existing approval
(`dlg_…`, `delegation:…`, `scope:…`, `approval:…`, `owner:…`, `grant:…`).
SpecGuard cannot look approvals up, so a delegated intent with
`change_kind: retire` never exempts anything on its own. It becomes a
RETIREMENT_REQUESTED owner decision, and the feature stays protected.
Criterion retirement follows the same rule. A finding that is detected
again after it was resolved re-opens. An unresolvable ref is an error, never a
verdict.

## 3. Matching, dedup and coordination

Deterministic, no LLM:

- **DUPLICATE** (same intent, any wording, any source): same repo and the
  same feature IDs with shared vocabulary or the same impact; or strong
  vocabulary overlap (Vietnamese folded to ASCII, stop words removed) with
  shared or undeclared impact. The new intent is marked `duplicate`, linked
  to the root intent, and the caller is told `attach_to` the existing task.
  A second writer on a different target is a `DUPLICATE_WRITER` finding.
- **OVERLAP** (same scope, different intent): shared feature or impacted
  module/api/data/config. Linked and reported; never merged, never blocked.

Intake is advisory: it never refuses, delays or rewrites a delegation, and
a steward fault never costs one.

## 4. Completion and reconciliation

Primary (event-driven): intake inside the ingress call (store busy timeout
1.5 s; a fault only drops the advisory); completion through the
supervisor's `on_settled` hook, which only enqueues (O(1)). Evidence is
fetched on SpecGuard's own single worker thread, never inside the tick; a
full queue or a crash is covered by the timer scan. An evaluation commits
only if no amendment arrived while it ran (version check); otherwise it
stays pending for the next sweep. Fallback (timer, `SpecStewardLoop`):

- every `interval_seconds` (default **900**): incremental scan of
  `direct_tasks` and `muse_tasks` by `(updated_at, id)` from a persisted
  cursor (only changed rows; restart-safe; no replay), retry of evidence
  that was unavailable (bounded by `max_eval_attempts`), within
  `batch_limit` rows and `budget_seconds`;
- once a day at/after `daily_audit_hour`: the same plus a bounded integrity
  audit (stale open intents, unreadable specs);
- a per-run store lease (no re-entry, renewed per batch; every cursor
  write checks ownership) prevents two passes overlapping or a stale pass
  overwriting progress; the scan does not advance past a row whose intake
  or settlement failed, up to 3 attempts. After that the row is reported as
  `INTAKE_FAILED`, routed to its owner and skipped, so one malformed row
  cannot block later delegations;
- rows whose `updated_at` was stamped before their commit (and so landed
  behind the cursor) are re-read from a 10-minute look-back window each
  cycle. The daily audit also traces every row of the last 7 days that
  SpecGuard has not yet seen at its current version (a `seen` ledger), so
  heavy inflow can never hide an old row. Processing is idempotent.
  Failures back off 60 s →
  doubling → capped at the interval; health = last OK run, lag, recent
  errors, cursors, counts.

Evidence: PR state/files through read-only `gh api` GETs (allowlist
`TERMINAL_MCP_CI_REPOS`, truncated diffs are "unknown"), CI through
`ci_resolver`. Offline or unknown evidence is retried, never judged.

| finding | meaning | action |
|---|---|---|
| MISSED_SPEC_UPDATE | behavior diff without a spec/also_update touch | ask Muse (propose mode) |
| SCOPE_DRIFT | diff touched modules outside the declared impact | ask Muse |
| UNAPPROVED_ADDED_BEHAVIOR | an `Added behavior:` line (or list) in the PR description or completion reason names user-visible behavior beyond the owner's request, citing no criterion (amendments included) and no recorded approval ref, or citing one only in a negation; advisory and best effort (unlabelled prose is not read, a citation is the executor's claim), never withholds a feature; cleared only by the same behavior re-reported with a valid citation on complete evidence, or by review, never by the report disappearing (Owner Requirement First) | ask Muse |
| DUPLICATE_WRITER | same intent running on two writers | ask Muse |
| MISSING_FEATURE_LINK | behavior diff with no feature ID | ask Muse |
| CI_FAILED / FALSE_DONE_RISK / EVIDENCE_MISSING / STATUS_AHEAD_OF_EVIDENCE | evidence contradicts DONE or the spec | ask Muse |
| CONFLICTING_SPEC | changes approved behavior without an approval ref | owner decision |
| OVERLAP, UNKNOWN_FEATURE, UNTRACED_TASK, IMPACT_UNDECLARED, PR_NOT_MERGED, PROPOSED_STATUS, SPEC_UNAVAILABLE, STALE_INTENT | facts for the report | none |

`dry_run` (default) only records and reports. `propose` submits one Muse
task per real gap (idempotency key `steward:<finding>`), which then goes
through the normal docs-PR path with review and CI. Nothing is dispatched
for informational findings, so read-only and unrelated tasks gain no
blocker.

## 5. Configuration

```yaml
specguard:               # alias: spec_steward
  enabled: false          # default; a YAML boolean ("false" as a string is also off; anything else is a config error)
  mode: dry_run           # dry_run | propose
  interval_seconds: 900
  batch_limit: 200
  budget_seconds: 20
  daily_audit_hour: 3
  daily_batch_limit: 1000
  max_eval_attempts: 6
  trace_since: 0          # epoch; older tasks are counted, not judged
  repos: {"owner/name": "/abs/path/to/checkout"}
  target_repos: {"session-prefix-": "owner/name"}
```

Store: `~/.local/state/terminal-mcp/spec_steward.db` (0600), override
`TERMINAL_MCP_STEWARD_DB`. Manual runs:
`terminal-mcp-specguard reconcile --db … --direct-db … --muse-db … --repo
owner/name=/abs/checkout` (always dry_run, task DBs opened read-only),
`terminal-mcp-specguard report|health --db …`; `terminal-mcp-specguard
accept-release --repo owner/name --ref R --by WHO` and `check-candidate
--repo owner/name=/abs/checkout --head REF`.

## 6. Pilots (2026-12-23)

- **Zalo Hub** (private repo, docs branch
  `docs/spec-traceability-pilot-20261223`): feature IDs ZGH-F001…F011,
  manifest, inventory for F001 (text forward) and F011 (Test2 same-group
  album), reconciliation of PROJECT_CONTEXT (V369 draft, unmerged),
  CHANGELOG (V201, stale) and PRs #333–#348 (only #335 merged). Negative
  pilot on a scratch clone: dropping the album code was caught while
  Forward still passed (35/35); deleting its test, so the suite was green,
  was caught; hiding it by also dropping the inventory entry and spec row
  was caught; skipping the test (suite 39/39 green) was caught; a typo'd
  ref was refused. Recovery: restoring the code and tests left only
  MISSING_QA_EVIDENCE, and a QA ref for exactly the fix cleared it (the QA
  receipt in the pilot is synthetic and labelled so). Lost follow-up: the
  agent cited 1 of 4 criteria. The 3 uncovered ones (two from a Muse
  duplicate in Vietnamese, one late follow-up) were routed to the owner,
  and citing them cleared the gap on the next sweep.
- **terminal-mcp**: dry-run reconcile against a read-only view of the
  controller registry (see the PR for numbers).

## 7. Known limitations

- **Heuristic parts and how far they were reviewed.** Credential redaction
  and the static test inspection (Python AST, lexical for other languages)
  are best-effort heuristics. 41 rounds of independent review fixed each
  reported form, but every round still found new, rarer forms:
  - unusual quoting or delimiters inside secrets;
  - new ways to disable a pytest test without a skip mark.

  Treat both parts as a safety net, not a proof. The gates stay:
  - QA evidence for the exact candidate (`qa_required`);
  - the release owner's review.

- Dedup and criterion matching are lexical, not semantic. A criterion
  restated in another language is kept twice (over-retention, never loss).
- Admin chat history that never reached a durable task row (older chats,
  plain `send`) cannot be backfilled. It is reported as a gap, not
  guessed.
- Markers and test names are only as good as the inventory the feature
  owner writes. Uninventoried features show as UNCOVERED_FEATURES.
- Test checks read source code; they do not run the tests. Python is exact
  for static code: the syntax tree covers definitions, rebinding,
  decorators and module/class skips. Other languages use heuristics. A
  dynamic disable cannot be seen: `exec`, a `conftest.py` collection hook,
  a runner config that excludes a path, or a monkeypatched runner. A
  feature that needs protection against those needs a code marker or a
  `disabled_if` condition (for example the config line that would exclude
  it). Real QA evidence for the exact candidate (`qa_required`) is the
  final guard.
- Redaction covers the known shapes: key=value, quoted JSON keys
  (`password`, `client_secret`, `*token*`, `pin` …), emails, phone-like
  numbers and long digit runs. Free-form customer names cannot be detected.
  A credential written with a separator (`password: x`, `pin = x`,
  `token is x`, `mật khẩu là x`) is always redacted, and so is a quoted or
  spaced value (`"alpha beta"`, `12 34`). Without a separator, only a value
  that looks like a secret is redacted: one with a digit or a symbol, mixed
  case, or 16 or more letters. That keeps obligations such as "Password
  must expire after 30 days" readable. A plain word (one case) written right
  after the noun with no separator (`password hunter`, `token REQUIRED`) is
  not redacted. After `is` / `là`, a state word (`required`, `expired`,
  `missing`, `optional` …) is prose; any other value is redacted.
  Caller-supplied labels
  (`source`, `change_kind`) are stored only if they are plain labels;
  otherwise only their hash is kept.
- When redaction would make two criteria identical, each keeps a salted
  digest of its original text, so both survive. The secret itself is never
  stored.
- More than 5000 criteria in one request is refused loudly. Criteria are
  never cut silently.

## 8. Rollout

V1 ships disabled. Order: isolated tests → dry-run canary against a
read-only view of a live registry with its own steward DB (two cycles) →
owner/release-owner decision to enable `dry_run` on the controller → later
`propose`. No production enablement without the existing deploy gates.
