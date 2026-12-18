## 2026-12-18 - PR #90 Add Node (Linux): pending→online status, one-time code hygiene, health check (main merged into branch for merge prep; NOT deployed)

- Summary of the PR's original 2026-10-24 note (branch `feat/add-node-linux-status-hygiene`, based on `4b9c44d`; `origin/main` `92c67b62` merged in 2026-12-18, PROJECT_CONTEXT conflict resolved to main per repo convention): Linux add-node now shows Pending → script stages (`starting → downloading → registering → installing_service → ready|failed`, via the existing `/dashboard/api/enroll/progress` route) → Online only when heartbeat is fresh AND the execution probe passes; degraded state shows `health_state` with a repair/diagnostics hint.
- One-time code hygiene: the pair command passes the code via `TMCP_PAIRING_CODE` env (never world-readable argv; legacy positional form still accepted), every curl payload goes on stdin (`--data-binary @-`), the dashboard purges the command/code from the DOM and `anGenerated` on expiry/consumption/close/Done, and the localStorage watch marker holds only enrollment id/node/os/timestamps. Failure output and `linux_diagnostic_commands()` are secret-free; the create response adds `diagnostic_commands`.
- Health check: after install, the pair script waits up to 60s for `systemctl --user is-active` plus `GET http://<ts-ip>:8790/v1/health`, exiting 6 otherwise. `deploy/install-node-agent.sh` renders the unit via `render_unit()` (quoted heredocs + printf, atomic `.new` + `mv`), byte-identical output incl. paths with spaces/`%`/`$`.
- Tests updated/added in `tests/test_windows_onboarding.py`, `tests/test_deploy_scripts.py`, `tests/test_node_agent_unit_generation.py`, `tests/test_linux_add_node_install_contract.py`, `tests/test_bootstrap_helper.py` (incl. end-to-end pasted-command run asserting the code appears in no curl argv, 0600 token, stage sequence; also fixes a stale installer runtime fixture that failed on main). Original verification: 792 passed, 6 skipped across 24 relevant files; no live run on a real Linux node through the production controller yet.
- Deployment: none. Installer changes reach nodes only after merge (pair script fetches installer from `origin/main`); dashboard/script changes need a controller rollout through the normal reviewed release, then pair one fresh Ubuntu node and confirm Pending → Online.

## 2026-12-05 - task-scoped runtime grants, flag OFF (PR #171)
- New terminal_mcp/task_grants.py + task_grant_hook.py. Grants bound to task/agent/repo/worktree/operations/expiry, revocable, audited. Claude PreToolUse allow/ask/deny; PermissionRequest observes/routes consent to work_approvals; Codex deny-only. No bypass flags, no prompt answering. Flag TERMINAL_MCP_TASK_GRANTS default OFF, not wired into launch. Policy/demo/rollback: docs/TASK_SCOPED_GRANTS.md; tests tests/test_task_grants.py.

## 2026-12-16: Consolidated PR audit & merge fast track (main deb4715); NOT deployed
- **Scope:** owner-approved consolidated audit of every open terminal-mcp PR.
  - At start there were 60 open PRs, with main at cfd58fd.
  - No competing owner: the HP direct-task registry (read-only) had one active task, Zalo dt_7121a07e. The 12-14/12-15 consolidation lanes covered ProjectFlow PRs, not this repo.
  - The full inventory has one row per PR with a decision and reason: `~/workspace/task-artifacts/tmcp-pr-audit-20261216/INVENTORY.md` (Dell).
- **Method, per PR:**
  1. Merge main into the PR branch (fast-forward push, never force). A `PROJECT_CONTEXT.md` conflict is resolved to main's file, and the PR's own notes are summarized here.
  2. Run targeted tests, plus an integration tree for each batch.
  3. Independent **Codex CLI** review of the exact head: an inline diff and an exported tree, plus inlined source when the sandbox cannot read files.
  4. CI on the exact head.
  5. `gh pr merge --merge --match-head-commit <reviewed head>`.
  6. Verify main after each merge. Each merged PR carries a receipt comment.
- **Merged: 13 of the 60, plus one new fix PR (#181) PRs.**

| PR | merged as | what | review |
|---|---|---|---|
| #166 | c898e68 | redaction test flake | Codex PASS |
| #155 | 52a27c3 | `required_tools` published and forwarded on terminal_turn | PASS, CI 5/5 |
| #163 | efab024 | a queued shell task FAILs with `SHELL_EXIT_NONZERO: rc=N` instead of timing out | R2 PASS; held tasks stay with the external verifier, as on main |
| #165 | 439a412 | `AGENT_EXITED`: an agent task never sends its next text into a shell | fixed in review: the pre-d744260 reason-only shell signal |
| #175 | f3d9ca0 | a stalled host is NODE_UNREACHABLE in the #142 volume probe; stale ownership/flapping/multinode fixtures repaired | main failed 25 of those tests, the PR 0 |
| #156 | d916e90 | heals a stale `route_collision` once the route is OpenSSH again | — |
| #161 | c821c69 | docs: native Shell audit | fixed in review: root/sudo/su are host-side controls, not blocked by the guards |
| #99 | 765642b | config-declared nodes boot with their ledger-ACTIVE token | — |
| #124 | c47dcec | authenticated AI-usage summary node route | — |
| #123 | 95a34c2 | authenticated node GET task-label | old agents answer 404, read as unavailable; 5 s label grace accepted as P2 |
| #69 | d662cf2 | tunnelctl runbook | fixed in review: a dry-run is not publication |
| #167 | 386cba3 | scoped, expiring, single-use `delete_session` `confirm_token` | R1–R5 CHANGES_REQUESTED, fixed in review; R6 PASS 9f931dd, R7 delta PASS 1bbb05d; CI 8/8 |

  - **#167 review fixes:** the scoped path re-checks session_id, created_epoch and pane_pid, then kills by the tmux `$N` id. Lifecycle tests wait for a quiet pane. R7 passed on 1bbb05d.
  - **#167 API change:** remote MCP deletes now need upgraded node agents. Old agents refuse with `scoped_confirmation: UNSUPPORTED_BY_NODE_AGENT`. The dashboard Kill and the reconciler keep unscoped confirm, now with RUNNING and active-child checks.
  - #120 merged as **fb1b769**. It names an old node's guarded-send 404 as `IDLE_GUARD_UNSUPPORTED` (#118).
    - The auditor merged main into it, keeping both sides: `send_guarded`/`require_idle` plus main's policy-1.6.0 `admit`/`repo_probe`/`expect_agent`, wired through `compact_tools.make_direct_task_supervisor`.
    - Codex PASS on 9ed3a31; CI 5/5.
    - P2 follow-up: the supervised path ends BLOCKED `IDLE_GUARD_REFUSED: …` without the dedicated upgrade hint that the direct path gives.
  - #181 merged as **deb4715**. #120 had dropped the pinned phrase from the `long_task` help; this restores it. Found by the Golden Baseline run; Codex PASS, CI 4/4.
- **Fixed during review** (pushed onto the PR branch, then re-reviewed): #161, #165, #167, #69, #120 (conflict resolution), plus the new #181.
- **Closed: 0.** Nothing was proven patch-equivalent. Supersession candidates are left to the owner, with evidence:
  - #102: opposite delete contract to #167; commented.
  - #105: orphan base; its symptom is fixed differently by #164.
  - #139: overlaps #158/#164/#176 but is not equivalent; it adds owner-hint routing and different restart semantics.
  - #75: needs a patch-equivalence check.
  - #147: #128 shipped via #157.
- **Remaining 47 open PRs** (INVENTORY.md has the reason for each):
  - **Owner decisions:**
    - #136: hard 20 GiB / 90 % spawn gate, overlapping #142;
    - #112: the Task Binding prerequisite, `session_generation`;
    - #177: draft, G5 CHANGES_REQUIRED, F06 candidate uncommitted in its lane's worktree. Do not touch;
    - #159: release-train hotfix on `release/live-591b411`;
    - #154 → #172 → #173 → #174: fence stack, F1-F5;
    - #94: automatic idle reclaim is a deletion policy;
    - #171: grants.
  - **FREEZE from G0** (owner decision to revive): #65 #68 #72 #74 #76 #78 #79 #89 #90 #91 #92 #95 #97 #101 #103 #107 #110 #111 #116 #121 #127 #132 #144 #145 #162 #168 #169.
  - **Stacked on frozen roots:** #98, #108, #122, #137, #140.
- **Golden Baseline (main deb4715):** full suite on fb1b769: **22 failed, 10238 passed**, 15 skipped, 30 min.
  - 21 of the 22 are also in the 234b800 baseline of 60: dashboard_nodes_connect 7, efficiency_benchmark 4, finish_gate_contracts 3, route_latency 2, and 1 each in work_planning, windows_onboarding, health, dogfood_work_v1 and dogfood_budget_gate.
  - The one new failure was the `long_task` schema contract test, fixed by #181 (deb4715).
  - 39 of the 60 baseline failures now pass. 25 are #175's ownership/multinode/flapping fixtures; 13 are send_reliability, which is timing- and environment-dependent.
  - Expected on deb4715: 21 pre-existing failures.
  - Real-tmux delete tests from #167 are load-sensitive at load ≥ 18.
- **Runtime gap:**
  - HP terminal-mcp-http still runs **591b411**, verified read-only. Nothing was deployed or restarted, and no node agent was upgraded.
  - The release packet, owned by `pf-owner-driven-v1-claude-20261209` / Admin Action Pack dt_27089fee, must be rebuilt for main ≥ deb4715.
  - Node-agent-dependent behaviour in this batch:
    - #167 remote deletes;
    - #123/#124 new node routes;
    - #120 guarded send (old agents answer 404, reported as IDLE_GUARD_UNSUPPORTED, fail-closed).
  - Gates A1/A2, the macbook and nec1 agents lacking `/v1/resolve-cwd`, still block HP deployment.
- **Evidence:** `~/workspace/task-artifacts/tmcp-pr-audit-20261216/` (Dell): INVENTORY.md, conflict-scan.txt, batch*/pr* test outputs, `codex/<pr>-<round>/{prompt.txt,out.md}`, full-main-*.txt, SHA256SUMS.

## 2026-12-13: P0 STATUS_PROBE_TIMEOUT fix stack MERGED (main 234b800); HP NOT deployed (release-train gates FAIL). Task dt_b53cf40b475c4ff3
- **Incident and RCA (PR #180, `docs/incidents/2026-12-13-status-probe-timeout-idle-claude-target.md`):**
  - `start` on an IDLE dell-linux Claude target returned `STATUS_PROBE_TIMEOUT dispatched=false` twice with key `zgh-consolidated-pr-closure-v310-20261213`.
  - Live HP 591b411 has a fixed 2.0 s preflight wait. That wait runs before the agent check and before anything is persisted, while a cold bare-name resolution takes more than 2 s.
  - The same-key retry was then refused by the orphan reader.
  - Nothing was stored, so the key is NOT poisoned on 591b411.
- **Merged (owner-approved, gated):**
  - #176 into the #164 branch as 7060be9;
  - #164 into main as **234b800**, tree **1d3ce517**, the exact reviewed tree;
  - #170 had been merged into #164 earlier; #158 was already on main.
  - Successor commits on #176, fast-forward only: 3d49b3e (main merge, PROJECT_CONTEXT-only conflict), 6a96ae9 and 95bf875 (Codex fixes).
- **Gates passed:**
  - **Independent Codex review** (inline diff, codex-cli 0.171.0): R1 CHANGES_REQUESTED, then R2 CHANGES_REQUESTED, then R3 **PASS** on exact 95bf875.
    - R1 P1a fix: a post-send receipt CAS failure now returns `DIRECT_RECEIPT_UNCERTAIN` with dispatched/input_sent None.
    - R2 P1 fix: bare legacy NULL claims (`pending`, `DIRECT_START_LEGACY_CLAIM_HOLD`, `current_receipt` with no outcome) now report dispatched/input_sent **None, not False**. This is an API change: `dispatched: null` means unknown.
    - R1 P1b (a reader can outlive its request on a stalled node) and P1c (delegation goes through the request_key-deduplicated legacy path) were accepted as same-as-main.
  - **CI:** 5/5 on 95bf875 and 4/4 on 7060be9. Branch protection: none.
  - **Full suite:** successor 42 failed / 10045 passed; main baseline 60 failed / 9976 passed. The only new failure, `test_session_registry_integration::test_create_session_reconciles_into_an_active_registry_record`, passes 3/3 in isolation and 26/26 for its file. It is a load flake (load ~20), and create_session is untouched.
- **Isolated staging canary** (`~/.cache/terminal-mcp/staging-probe164-20261203/run.sh`, 3 s cold-read injection, dedicated tmux socket):
  - main 234b800: **10/10 first-try TASK_STARTED, 0 STATUS_PROBE_TIMEOUT, 0 duplicate submits**;
  - live-equivalent 591b411: 0/10 first try, 8 STATUS_PROBE_TIMEOUT, 2/10 after one retry.
- **Deployment: NOT done.** HP still runs 591b411. The release train is owned by the `pf-owner-driven-v1-claude-20261209` lane (dt_6ed0ac58, then dt_2f2144ab, then the Admin Action Pack dt_27089fee). Its gates were re-checked on 12-13 and still fail:
  - A1/A2: macbook and nec1 return `/v1/resolve-cwd` 404, so their node owners must run kits r2/r3;
  - B: HP has 7,545,483,264 B free against a 10,804,527,104 B floor (deficit ~3.26 GB, worse than 12-12), so the owner must decide on disk reclaim.
  - The release packet pinned 1ae1f212 must be rebuilt for main ≥ 234b800 so that it includes this fix.
- **Handoff:**
  - Zalo Hub release owner: after HP runs ≥ 234b800, re-issue with the SAME key `zgh-consolidated-pr-closure-v310-20261213` (no row exists, so it is not poisoned), preferably with the qualified target `dell-linux/zgh-v300-backup-claude-dell-20261208`.
  - This lane never dispatches that request.
- **Evidence:** `~/workspace/task-artifacts/tmcp-status-probe-timeout-20261213/` (REPORT.md, MERGE-GATE-RECEIPT.md, DEPLOY-GATE-RECHECK.md, codex-r1..r3, full-*.txt, canary-*.txt, SHA256SUMS).

## 2026-12-13: #164 ← #170 ← #176 main-compatible successor (merge of main e6236d2 into #176 7be20696); NOT deployed
- Why: P0 recurrence on an IDLE Claude target (diagnosis in PR #180, `docs/incidents/2026-12-13-status-probe-timeout-idle-claude-target.md`). Live HP is 591b411 without #158 or this stack.
- Merge conflict was PROJECT_CONTEXT.md only; code merged cleanly. Successor keeps main's self-healing v1.6.0 (#178) and B02 (#141) code intact.
- Deployment is owned by the existing release train (dt_6ed0ac58 → dt_2f2144ab → Admin Action Pack dt_27089fee); its gates A1/A2 (macbook/nec1 `/v1/resolve-cwd` 404) and B (HP disk floor) still FAIL on 2026-12-13, so nothing was deployed.

## 2026-12-03: start-time STATUS_PROBE_TIMEOUT despite inspect IDLE (branch `fix/direct-start-persist-before-probe-20261203`, stacked on #158, not deployed)

- **Evidence.**
  - Live HP 591b411 `direct_tasks.db` has no row for any start that returned `STATUS_PROBE_TIMEOUT dispatched=false`. The only matches are reasons quoting it.
  - `_codex_direct_start` probed before it claimed its idempotency key or wrote anything.
- **Causes, each reproduced by a test that fails on #158's `e48a325`:**
  1. **Probe before persist:** a timeout left no durable trace and was returned as final.
  2. **Own reader refused:** `_bounded_read` refused the SAME request's in-flight reader after its first wait expired. A cold bare-name read (2.9–4.1 s live) therefore could never be observed in one request, while `inspect` (its own key) showed IDLE.
  3. **Inline owner health probe:** `terminal_status_bounded` and the qualified `resolve_session` ran the owner node's due health probe inline (`/v1/health` plus the execution probe, multi-second HTTP timeouts) regardless of budget. Before the fix this produced exactly `STATUS_PROBE_TIMEOUT`.
- **Fix:**
  - `compact_tools.py`: the key is claimed and a `phase=PREFLIGHT, input_sent=false` record stored before the first probe.
  - The pre-send probe retries `STATUS_PROBE_TIMEOUT` and `NODE_UNREACHABLE` inside `timeout - min(6 s, timeout/2)` and waits on its own reader (`_bounded_read(owner=...)`).
  - A failed preflight is stored `retryable=true`. A same-key retry re-claims it by compare-and-swap (`AuditStore.reclaim_idempotent_result`), as does a crashed PREFLIGHT older than 60 s. A SEND-phase receipt is never reclaimed.
  - Non-Codex delegation is recorded, and the receipt carries `preflight.{attempts,elapsed_ms}`.
  - `controller.py` `node_status_bounded`: the owner health check waits at most `min(1 s, 25 %)`, then uses last-known state while the probe finishes in the background.
- **Verified on Dell:**
  - `tests/test_codex_direct_dispatch.py` 29/29, of which 7 new tests are RED on `e48a325`.
  - New controller tests are RED pre-fix.
  - 36 related suites: 1155 passed, 0 failed.
- **Review fixes (`724b8af`):** PREFLIGHT→SEND is a compare-and-swap from the call's own record; keyless starts write no pre-probe rows. The independent review found nothing else important.
- **Staging canary** (Dell loopback, dedicated tmux socket `tmcp-canary-pb`, 3 s cold-read and NODE_UNREACHABLE injection; scripts in `~/.cache/terminal-mcp/staging-probe164-20261203/`):
  - main: 2/10 started on the first try, and the same-key retry also failed;
  - #158: 8/10;
  - this PR: 10/10, 0 duplicate submits.
- **Final regression:** 1157 passed across 36 suites.
- **Next:** merge #158, then this. Release it with the next HP packet revision; HP is still on 591b411, and #152 also awaits release. After release, run the five-node canary described in the PR #164 comment.

## 2026-12-12: Self-healing v1.6.0 MERGED (PR #178); canary deploy on HOLD
- Merge: PR #178 merged as 1ae1f212532f3bcc6e629f31bbd48d55167ed0a3 (tree 7d9bff97, identical to reviewed candidate 467375db).
  - 6/6 PR checks passed.
  - Independent Codex review cycle 4 is GO (all four P1s closed, 0 new P0/P1).
  - Evidence: ~/workspace/task-artifacts/self-healing-v160-closure-20261212/.
- Runtime: HP terminal-mcp-http still runs release 591b411 (drop-in pr143-591b411). Self-healing is NOT live.
- Why deploy is held:
  - Main is 48 commits / ~10 PRs ahead of 591b411 (#138, #141, #142, #148-#152, #157, #158). #142 must follow newer node agents (see the node-agent ordering note).
  - The established mechanism (release worktree + last-sorting drop-in + restart) replaces the single LIVE controller; the runbook has no isolated canary instance.
- Next (AI):
  - an isolated staging canary of 1ae1f212 on Dell, with separate XDG state and a separate tmux socket, exercising re-admission, fencing and uncertain-replay denial;
  - prepare a release packet covering the backlog with a node-agent-first order and a rollback drop-in.
- Next (owner): authorize the release train that includes the 591b411..0f3d2e4d backlog (not only self-healing), and a controller restart window.

## 2026-12-12: G1.2 recovery re-admission, independent-review P1s closed (local DEV, on G1.1 ed6d37ca; not pushed or deployed)
- Wiring: `mcp_app.py` wires `admit=make_recovery_admitter(controller.terminal_create_session, ownership=controller.ownership.get, input_allowed=<static input policy, no grant>)`.
- Invariants (preserve them):
  1. Identity: success needs the controller ownership row's instance_id + generation. SESSION_ALREADY_EXISTS is never ownership (PENDING NAME_COLLISION_UNPROVEN). Resume after a crash re-verifies the recorded instance/generation against `controller.ownership` (state ACTIVE), else IDENTITY_UNVERIFIED.
  2. Fence: `DirectTaskStore.claim_meta` (INSERT OR IGNORE into the existing direct_task_meta) grants one exclusive claim per task. Only the holder calls create. A crash between create and evidence leaves CLAIM_UNRESOLVED (no second create, no send).
  3. Successor binding: the successor key is the internal `dt-recovery:<task_id>`. ADMITTED is recorded only if the successor row matches target, steps, continuations and agent (else SUCCESSOR_BINDING_MISMATCH).
  4. Context: the original target's observed cwd/agent/node is pinned in `recovery_context:<id>` at first observation (status already returns `cwd`). Unknown gives CONTEXT_UNKNOWN; a changed cwd gives CONTEXT_AMBIGUOUS. Create uses the same cwd and the SAME node only (no auto placement).
  5. Readiness: the successor (key prefix dt-recovery:) sends nothing until the pane shows the expected agent IDLE at its composer. Otherwise wait_reason READINESS_UNVERIFIED, and FAILED after 120s with nothing sent.
  6. Permission: the static input policy is checked for the recovery name BEFORE create (INPUT_NOT_AUTHORIZED, nothing created). grant_mode stays "none".
  7. Repository context (review cycle 1 finding P1-3):
     - At first observation the supervisor pins `repo` = {repo_valid, head, branch} from the read-only node probe `ControllerService.node_repo_evidence(node, cwd)` (the existing /v1/repo-evidence).
     - Admission re-probes and requires an exact match. Otherwise: CONTEXT_CHANGED; or CONTEXT_UNVERIFIED when the probe is unavailable or nothing was pinned. Nothing is created in either case.
     - Review cycle 2: file status does not prove content, so only a CLEAN git worktree at an identical head/branch/status is admitted. A dirty tree gives CONTEXT_DIRTY_UNPROVEN; a non-git directory gives CONTEXT_UNVERIFIED (fail closed).
     - Review cycle 3 (`repo_snapshot`): absent, null or malformed `status_lines`, a non-bool `clean`, clean-with-lines or not-clean-without-lines, or a `dirty` flag that contradicts `clean` all mean UNKNOWN (None, so CONTEXT_UNVERIFIED), never an empty/clean status.
- Tests:
  - tests/test_direct_task_admission.py: 30 cases.
  - Behavioral RED:
    - cycle 1 on ed6d37ca: 13 failed / 4 passed;
    - cycle 2 on 0e3b239e: B15-B17 + W01 failed, 16 passed;
    - cycle 3 on db3d257e: B18, B20 + W01 failed, 20 passed;
    - cycle 4 on 9e59ea46: 5 of B21's 6 cases failed (the clean_not_bool case already failed closed), 25 passed.
  - GREEN: with test_direct_task_recovery, 41/41 across 3 runs.
  - Scoped regression (22 files): 801 passed / 0 failed.
- Evidence: ~/workspace/task-artifacts/self-healing-v160-final-20261212/. Task dt_91ddea5672f548f8.
- Residual: remote nodes running an older agent may not report `cwd`, so their tasks stay CONTEXT_UNKNOWN (fail closed). Per-send incarnation binding (session_generation) remains V1.4 scope.

## 2026-12-12: G1 self-healing recovery classes (policy 1.6.0). Local DEV candidate, not committed or deployed
- What changed:
  - `orchestration_policy.py`: v1.6.0. FAILURE_RECOVERY gains AI_RESOLVABLE / UNCERTAIN_EFFECT / ADMIN_BLOCKED, plus 4 new CRITICAL_INVARIANTS. `docs/CHATGPT_ORCHESTRATION_POLICY.md` was regenerated.
  - `direct_task.py`: pure `classify_recovery(task)`, exposed as `recovery` in the supervise_status view, derived from stored fields only (no schema change).
  - `DirectTaskSupervisor(admit=...)` gains an optional injected admission callable, and a new `readmit(task)` method.
- Re-admission rules:
  - Only a FAILED task that sent nothing (dispatches=0, no input_sent_at, receipt PERSISTED/NOT_SENT) is re-admitted.
  - It is re-admitted ONCE, as a NEW successor task through `start()` (same exclusive-target and dedup gates), under key `<orig key>:readmit-1`.
  - The outcome is stored in the existing `direct_task_meta` table as `recovery_readmit:<task_id>`: ADMITTED:<succ>:<target>, or PENDING:<n>:<reason>.
  - A successor is never re-admitted. tick() calls readmit outside the lock.
  - Anything that may have sent input is UNCERTAIN_EFFECT: READ_BACK_FIRST, no replay, admit never called.
- Residual: `mcp_app.py` does NOT wire `admit` yet. In production, a re-admission stays durable `PENDING:1:NO_ADMISSION_ADAPTER`; that is honest, not success.
  - Next: an admission adapter that picks an existing IDLE, unclaimed session of the same agent type on an online node through the existing capacity/lease gates (or terminal_create_session under owner lane policy), with an owner GO.
- Tests:
  - new `tests/test_direct_task_recovery.py`: 11 cases. RED on base 0f3d2e4d is an ImportError at collection; GREEN is 11/11.
  - Scoped regression (19 files + new): base 686 passed / 0 failed; candidate 701 passed / 0 failed.
- Evidence: ~/workspace/task-artifacts/self-healing-ai-first-g1-20261212/. Task dt_c4192a0ea8a1428a.

## 2026-12-02 — durable `start` STATUS_PROBE_TIMEOUT dispatched=false (branch `fix/direct-start-probe-budget-20261202`)
- Confirmed live on HP 591b411, read-only, through the sidecar backend. A cold bare-name `inspect` takes 2.94–4.09 s on every online node (location-cache miss → fleet scan). Warm bare takes 0.13–0.57 s, and qualified `node/session` takes 0.08–0.31 s.
- `ToolLayer._codex_direct_start.observe()`, which runs before every `terminal_turn start` with target and text, whatever the agent, waited a fixed `min(remaining, 2.0)` s. Its reader was given the whole request `timeout`. So every cold first start returned `FAILED STATUS_PROBE_TIMEOUT dispatched=false`, and the orphan reader under key `("direct-start", target)` made a quick retry fail the same way.
- Matching records in HP `direct_tasks.db`: dt_6bf695d2 (2026-11-28T13:21Z), dt_34746f1b (11-29T11:52Z), dt_0520ea6a/dt_cd025700 (12-01T01:01Z) and dt_71ffc493 (12-02T03:38Z, "both previous durable start calls returned STATUS_PROBE_TIMEOUT dispatched=false").
- Fix: `DIRECT_START_PREFLIGHT_SECONDS = 6.0`, used both as the wait and as the status read's own `timeout_seconds`. That gives one budget, and no reader outlives the call.
- Tests: `tests/test_codex_direct_dispatch.py` +3 cases, all 3 RED on main 8bb8bbd with the production error. Related suites: 326 passed.
- Complements #152 (merged, NOT deployed: resolve_session health budget and `_delay` overflow for `win`, which is frozen at 1024 failures). Not deployed.

## 2026-12-02 — iPhone native paste/input box for Web Terminal (branch `fix/webterm-mobile-input-main-20261202`)
- Why it was missing in production: the Nov 29 implementation (PR #146, head `0e0721b`) and its integrated candidate #147 were never merged. HP still serves release `591b411`, which has no `#mobileInput`. #135 is the older pinned SSH-Web release candidate.
- This branch: #146's 4 commits rebased onto main `8bb8bbd` without conflicts, plus a separate **Gửi** (send without Enter) next to **Gửi + Enter**. Both share `submitDraft()`, the `{type:"input",id,data}` acked frame and the 64 KiB limit.
- Multiline Gửi without Enter is sent only as a bracketed paste, and only when the running program enabled `?2004h` (`term.modes.bracketedPasteMode`). Any `\x1b[201~` inside the draft is stripped. Otherwise it is refused and the draft is kept. Gửi + Enter keeps #146's contract: newline→CR plus a final CR.
- Tests: `tests/test_webterm_mobile_input_browser.py` adds a 430 px width and `test_mobile_send_and_send_enter_over_real_pty[320|390|430]`, which covers the real PTY bytes, layout bounds, ≥44 px targets and a 16 px draft. CI also runs it under WebKit. Locally, the Dell headless Chromium cannot launch, so the browser tests run only in CI. The non-browser webterm suites pass, apart from the 7 `test_dashboard_nodes_connect` failures that are identical on main.
- SSH routing and `node_ssh.py` are untouched (the stale-route fix is the separate PR #156).

## 2026-12-01 — root cause of supervised-observation STATUS_PROBE_TIMEOUT (dt_cd02570022ff4dd0), branch `fix/resolve-session-deadline-20261201`

## 2026-12-02: terminal_turn publishes and forwards `required_tools` (ProjectFlow #97 B06)
- **Gap.** The compact turn engine, `create_session` handler, `ControllerService.terminal_create_session` and `scheduler.choose_node` already honoured `required_tools`. But the one published tool `terminal_turn` (`terminal_mcp/mcp_app.py`) did not declare or forward it, so connected clients could not express a capability requirement. The compact `list_nodes` projection also dropped `capabilities`.
- **Change.**
  - `mcp_app.terminal_turn` declares an optional `required_tools: list[str] | None` and forwards it.
  - `compact_tools.turn` validates it strictly: a list of at most `MAX_REQUIRED_TOOLS` (16) names, each matching `[a-z0-9][a-z0-9._+-]{0,63}`, de-duplicated; otherwise `INVALID_REQUIRED_TOOLS`.
  - It is accepted only by `create_session` (and its aliases, e.g. `create`). Every other action, including queue-enabled `enqueue_task`/`enqueue` and `send(long_task=true)`, refuses `REQUIRED_TOOLS_NOT_APPLICABLE` before any handler/enqueue runs, because the enqueue path targets an existing session and never checks capabilities.
  - Review FIX_REQUIRED on 19327616 (PR #155 comment 7339180201): the first head whitelisted the queue actions and silently dropped the requirement. Fixed in the follow-up commit; RED 7 failed on the old gate (incl. the reviewer's 2/2 reproduction), GREEN 46 in `tests/test_turn_required_tools.py` + reviewer repro 2; affected compact/queue/controller/sidecar suites 498 passed.
  - Compact `list_nodes` now includes `capabilities`.
- **Unchanged semantics.** Placement and denial remain the scheduler's and controller's: auto places only on an online node with that verified capability and capacity evidence; an explicit node without it refuses `REQUIRED_TOOL_UNAVAILABLE`; unknown, offline or low-disk gives `NO_ELIGIBLE_NODE`. Old callers send nothing and the create call shape is unchanged.
- **Tests.** `tests/test_turn_required_tools.py`: 37 tests, of which 24 fail on main `8bb8bbdb`. With related suites (compact turn, sidecar, server inventory, wiring, controller, scheduler, capability, codex dispatch, queue tools): 427 passed, 1 deselected, exit 0.
- **Publication.** The connected connector serves the deployed controller's schema (HP still `591b411`). The field reaches clients only after a merged, released and deployed controller under the #128 gates, plus a client/tool-list refresh.

- **Symptom (live HP 591b411).** The first observation of bare target `pf-architecture-microtasks-91` (on dell-linux) failed `STATUS_PROBE_TIMEOUT` (hop controller->node) after ~8 s. A second failure at 01:06:23Z also took ~8 s.
  - Dell's agent access log shows **no** `/status` call for that session in either window, so the whole budget went before routing finished.
- **Mechanism, confirmed in source plus a fixture.**
  1. `ControllerService.resolve_session(timeout_seconds=8)` computes a deadline but called `self.list_nodes()` with **no budget**. The fleet health fan-out then waits up to `DEFAULT_FLEET_FANOUT_BUDGET_SECONDS` (6 s) for any node due a probe.
  2. It then listed every ONLINE node **serially**, each up to 3 s.
  3. Fixture on 591b411 and on 3226671a: 8.0 s, 0 owner `/status` calls, `list_nodes` 6.0 s, `detail: session resolution exceeded wait slice`. With the patch: OK in 1.7 s.
- **Why a probe is "due" every time (confirmed live).** Node `win` heartbeats in, but HP cannot reach `win:8790` (continuous `SYN-SENT`).
  - `NodeHealthService._delay` computes `5.0 * 2**(failures-1)`, which overflows float at 1025 failures. `_failure` therefore raises before recording.
  - The registry shows `win` frozen at `consecutive_probe_failures=1024`, `last_probe_at` 2026-11-30T16:20:11Z, empty `next_retry_at`.
  - As a result every `list_nodes()` that wins the `node-health:win` lock re-probes it: a 10 s `/v1/health` timeout, waited on for 6 s.
- **Fix (code + tests, PR not merged, not deployed).**
  - `resolve_session` under a deadline: the health pass gets `min(1.0 s, 25 %)`. A probe still running falls back to last-known state, which is the existing `list_nodes` semantics. Listings fan out via `_fanout` under the remaining deadline.
  - Unbounded callers are unchanged.
  - `_delay` caps the exponent at 60.
  - CI permission workflow now also runs `tests/test_node_health.py`.
- **Tests.**
  - New tests fail on 591b411 and 3226671a with the production error string and pass patched.
  - 25 suites + node_agent/node_health/node_registry: 963 passed, 4 skipped, exit 0.
- **Not addressed here.**
  - `terminal_status_bounded` -> `node_status(owner)` can still run an unbounded owner health probe (10 s HTTP default) when the owner itself is due.
  - The `win` reachability problem itself is an owner/network issue.
  - The release packet r4 is unchanged; this fix needs its own merge and a packet revision.

## Dead-pane status precedence — 2026-11-30 (PR candidate; not deployed)

- Reproduced on `main` `aa275b95c34452633987392a27a071c36c1c30ee`: `classify_status()` returned `WAITING_INPUT` for a tmux-dead Codex pane when its retained capture still contained a confirmation prompt. A dead pane with stale busy chrome was also not consistently represented as unavailable.
- Candidate commit `8e25b987c061c31a8a1e543111f439e123714557` on `fix/codex/dead-pane-status-precedence-20261130` moves the authoritative `SessionInfo.pane_dead` check before transcript classification. Dead panes now return `UNKNOWN`, `input_required=False`, and an explicit unknown-task-outcome reason. It does not infer task completion or cancel/reopen/redispatch tasks. Live prompts remain `WAITING_INPUT`; empty captures with a live pane remain `UNKNOWN`.
- Added status regressions for stale prompt, stale busy footer, active permission prompt, and empty output, plus a direct-task lifecycle regression confirming dead-pane `UNKNOWN` does not complete or redispatch an accepted task.
- Verification: RED on baseline for dead-pane/stale confirmation prompt (`WAITING_INPUT` vs expected `UNKNOWN`); GREEN after fix: `python3 -m pytest -q tests/test_status.py tests/test_direct_task_lifecycle.py` — **115 passed**. `python3 -m compileall -q terminal_mcp/status.py tests/test_status.py tests/test_direct_task_lifecycle.py` and `git diff --check` passed.
- Worktree `/home/dell/.cache/terminal-mcp/dead-pane-status-precedence-20261130` was clean after source commit. PR/review and production status verification remain pending; do not treat the reported NEC pane/task state as independently checked runtime evidence.

# PROJECT_CONTEXT.md

## 2026-11-30 — #97 N01 bounded status timeout diagnostics (local candidate, not released)

- Isolated candidate worktree `/home/dell/.cache/terminal-mcp/status-probe-detail-20261130`, branch `fix/status-probe-detail-20261130`, based on PR148 merge `aa275b95c34452633987392a27a071c36c1c30ee` (tree `26c7484c5d3b8d7f079408a929185e54c74a05db`). The original checkout is dirty and the existing PR148 worktree was not modified.
- `terminal_mcp/controller.py` now adds bounded classification to status timeout branches; `terminal_mcp/direct_task.py` preserves the returned `detail` (or existing `reason`) in the task's `last_error` and `reason`. Observation backoff, dispatch count, and completion state are unchanged. Tests added in `tests/test_controller.py` and `tests/test_issue52_supervised_dispatch.py`.
- TDD receipt: the new controller + supervisor regressions failed before the fix (exit 1, `/tmp/n01-status-probe-red2.xml`, SHA256 `7fb64a53eccfe1f0b075bd352e245a38f3e321105c0dcacb8ef3ee8d6e527318`); the controller regression's final RED was exit 1, `/tmp/n01-status-probe-controller-red.xml`, SHA256 `9b0d3ee82373e277225e6b1355baaa87303409fd3c234cce699c1c4f30d6389d`. After the fix, the two new regressions plus existing node-outage backoff test passed: **3 passed**, exit 0; JUnit `/tmp/n01-status-probe-green.xml`, SHA256 `4a2412e78c3f65697804c45f8ada667a27ca3acfdf8da615e00ba77527537adc`.
- Live read-only check: Dell controller `/version` reports 0.13.0, commit `484c90762ac125fa4f089f1caf8c211b037df3f4`, clean; `/health/ready` was ready. Fleet `list_nodes` reported Dell/M910/MacBook/NEC online and HP overloaded; this surface does not expose agent versions. The unauthenticated local `/dashboard/api/nodes` read was denied HTTP 403, so no node agent versions were read. `dt_69cfec5942764f2a` still reports RUNNING with an empty timeout detail. The historical subphase is therefore unknown; do not infer it from this code change.
- PR148 is merged as `aa275b95c34452633987392a27a071c36c1c30ee`, but the existing release packet records live runtime `UNKNOWN_NOT_READ`, missing owner/window ACKs and HP capacity gates; no install/restart/rollout is authorized by that evidence. Source/test commit `a8d14d142d859565396865cd999f69b287c4761e` is pushed to branch `fix/status-probe-detail-20261130`; draft PR149 is open against main at `aa275b95c34452633987392a27a071c36c1c30ee`. PR149 awaits ordinary CI and independent review; no formal approval or deployment is claimed. Do not deploy or mark the live receipt settled.

## 2026-11-30 — isolated main controller reopen-test fixture repair (not merged)

- Own worktree `~/.cache/terminal-mcp/controller-reopen-regression-20261130`,
  branch `fix/codex/controller-reopen-fixtures-20261130`, starts from exact
  `origin/main` `aa275b95c34452633987392a27a071c36c1c30ee`. The canonical
  checkout and PR149/NEC worktrees were not edited.
- Source/test/workflow candidate commit `8ece21ac05be6bd710514c90f055f85e3212dff8`, tree
  `be4e5cb9b016e7527a3ab8c9444914dd059503f6`; subsequent context-only check
  commit `3f049b50732c726d8528005f60decc766d0073fb`, tree
  `57a0dd65f8438df00fa10979061ae2b69cf466e2`.
- Reproduced both `test_reopen_explicit_*` failures on main. They failed with
  `TARGET_VOLUME_UNVERIFIED` because generic `FakeNodeClient` lacked fresh
  `resolve_cwd`/`repo_evidence`; the controller's admission gate is correctly
  fail-closed. The two success fixtures now use a dedicated evidence-qualified
  fake. New negative cases keep old-agent `/v1/resolve-cwd` 404 and missing
  statvfs free-byte/free-inode evidence refused before any create call.
- Added `tests/test_controller.py` to the existing permission-readiness CI
  trigger and pytest command. No production controller logic changed.
- Baseline focused pair: 2 failed, exit 1 on main. After fixture/regression
  patch: focused 5 passed, exit 0; full `tests/test_controller.py` 64 passed,
  exit 0 on `3f049b5`, JUnit SHA-256
  `e23a6d0ca935d0668a084f95bf5e9a695cc5b98035088bf3afc69afaa8880947`.
  `compileall` and `git diff --check` passed. On PR #150 head `3f049b5`, both
  `permission-contract (ubuntu-latest)` and `(macos-latest)` checks succeeded.
  PR #150 remains draft with no formal review, merge, or deployment.
- PR149 `26b4b934` is a separate NEC-owned branch/task, currently waiting at an
  unrelated GitHub confirmation prompt. It was not touched or approved. PR149
  technical evidence notes older node agents lack `/v1/resolve-cwd` and fresh
  statvfs fields; this fixture patch preserves refusal for those agents. Normal
  node-agent-first compatibility and independent formal PR review remain
  separate release gates.

## 2026-11-30 — PR #148 integrated with current main and focused regression verified

- Work remains isolated in `/home/dell/workspace/.terminal-mcp-worktrees/n01-post-turn-advisory-20261129`, branch `agent/codex/n01-post-turn-advisory-20261129`. The canonical checkout remains dirty on `fix/codex-session-readiness-20261016` (`PROJECT_CONTEXT.md`, `config.yaml`) and was not modified. Live task receipts/sessions were not read or changed.
- PR #138 stale Codex RUNNING-footer fix was merged on main at `74b2f68a8be7d3c58707aedf0728f80370a157e9`. The feature worktree was integrated with a normal non-FF merge, commit `2e7b1f1a4e5eef96497698f1c5da23b8e0225cc6` (tree `8bf384f4128a9b3308d48b7192fb6b5e7852d0cf`). It is an ancestor of the merged candidate and existing PR #148 branch only; PR #145 and main were not modified.
- After integration, one positive supervisor test initially failed because `FakePane.tail` appended an empty `❯` composer beneath the advisory footer, unlike the actual observed overlay. The test fixture now models the menu overlay owning the pane bottom. Production's shared PR138 bottom-footer matcher and N01 exact menu, marker, echo, receipt, identity and active-state guards remain unchanged by this fixture correction.
- Exact focused run: `PYTHONPATH=. /home/dell/workspace/terminal-mcp/.venv/bin/python -m pytest -q tests/test_direct_task_lifecycle.py::test_codex_rate_limit_menu_after_current_done_marker_keeps_completion tests/test_status.py tests/test_codex_direct_dispatch.py tests/test_direct_task_lifecycle.py tests/test_issue52_supervised_dispatch.py tests/test_codex_startup_navigation.py` — **200 passed**, exit 0 (16.06s). `python -m compileall -q terminal_mcp tests` and `git diff --check` both passed, exit 0.
- Commit `2cd253d27041dc41d4124c282fd02c8eb00a6335` (including source/tests/context) was pushed normally to the existing PR branch. A single PR comment `7264503367` requests normal independent review of this updated source head. PR #148 is open, non-draft and mergeable with base `74b2f68a8be7d3c58707aedf0728f80370a157e9`; GitHub readback for `2cd253d` has no workflow runs, no combined status contexts, and no formal review submissions. The old-head success/re-review is not current-head evidence. No formal approval, live settlement, runtime change, merge, or deployment is asserted. Required next action: obtain genuine applicable CI and independent review on the updated head; keep live rollout separately gated.

## 2026-11-12 — P0 fleet session lifecycle (PR #117, not deployed)

- Work is isolated from the starting checkout (`fix/codex-session-readiness-20261016`) at `/home/dell/workspace/.terminal-mcp-worktrees/p0-session-lifecycle-20261112`, branch `fix/p0-session-lifecycle-20261112`, based on `origin/main` `5d4ee0a`. Implementation commit `837a413` is pushed and PR #117 is open: https://github.com/hungtranbkit/terminal-mcp/pull/117. Remote guarded direct-start now uses the node agent's dedicated `/v1/sessions/{name}/send-guarded` route; legacy workers fail closed before input rather than silently dropping `require_idle`.
- `FleetSessionReconciler` inspects the local and online remote nodes with bounded concurrency (1..16, default 4), isolates worker failures with per-node exponential backoff, and reports explicit skipped-node reasons. Periodic reconciliation remains independently gated by `session_lifecycle.agent_cleanup.enabled` (default off; no dependency on `queue.enabled`). Added `max_concurrent_nodes`, `max_backoff_seconds`, and `tombstone_ttl_days` (default 14) with validation and example config. Safe delete classes remain only `COMPLETED_CLEAN` and `ORPHAN_WORKTREE_MISSING`; active task/run/watch, lease/recovery, binding, protected, attached, dirty/unmerged/unpushed, unknown, running, and waiting-input states are preserved. Delete rechecks tmux identity and reclassifies at the final boundary, reruns ownership preflight, and writes lifecycle audit/tombstone state.
- Node agents expose authenticated lifecycle preview/reconcile APIs. Dashboard live sessions now shows per-node capacity, idle/blocked/protected counts, skip reasons, and explicit `Cleanup Preview` / confirmed `Cleanup Safe`; the safe route re-derives candidates on each node and never force-deletes. Create admission records a capacity snapshot before dispatch and fails closed if that audit write fails. `config.example.yaml` documents the lifecycle bounds.
- `terminal_status` includes a structured permission classification for visible tool prompts. It distinguishes outside-allowlist, sensitive paths, non-read actions, in-cwd reads needing human approval, and scoped read candidates. No modal is auto-approved. A supervised task that had not dispatched because of a prompt remains parked after that prompt disappears (`EXPLICIT_RESUME_REQUIRED`) to prevent repeated prompts; an operator must explicitly cancel before starting a separately approved retry.
- Verification on this tree: focused lifecycle/node/dispatch/controller/dashboard/status/direct-task group **244 passed**; real Chromium dashboard navigation/mobile smoke **79 passed**; narrowed Ruff correctness (`E4,E7,E9,F`) on `node_client.py`, `status.py`, `session_reconciler.py`, and `direct_task.py` passed; `git diff --check` passed. Full `pytest -q` ran **9,843 passed, 16 failed, 15 skipped, 103 deselected** in 33:05. The dashboard route-inventory failure was fixed and the test passed in the focused rerun. Remaining suite failures are in SSH-connect contract expectations, package-index completeness/provenance, submit-acceptance source-inspection assumptions, and a Linux-installer fixture lacking its generated Python executable; none touch this patch's focused safety tests. Broad Ruff across all touched modules reports existing repository lint debt (207 findings); import-order findings introduced by this work were fixed where changed.
- PR CI: latest run on the current head passed all memory and permission-contract gates on Ubuntu and macOS, plus compact, continuous-dispatch, and submit-invariant targeted gates. An initial submit-invariant run transiently failed untouched `tests/test_verified_submit_watchdog.py::test_pre_activation_working_evidence_cannot_false_confirm`; rerun passed. PR #117 remains open and mergeable.
- Runtime audit: port 8766 `/version` and `/health/ready` belonged to `terminal-mcp-http.service` from `/home/dell/workspace/terminal-mcp/.venv` (commit `484c90762ac125fa4f089f1caf8c211b037df3f4`, version 0.13.0). The requested `terminal-mcp-fed-controller.service` was not installed in either user or system systemd scope. The retired HTTP unit was not restarted or modified; no deploy or disposable runtime smoke was performed. Deployment remains blocked until the correct fed-controller unit/worktree is present and verified.
- Next: review/merge PR #117. Keep runtime rollout blocked until the named unit and pinned `PYTHONPATH` can be verified. Do not restart `terminal-mcp-http.service`.

## 2026-11-09 — Node-scoped SSH bootstrap (PRs #113/#114 deployed; acceptance in progress)

- PR #113 merged at `d708f859c4759195a6579b927ede9223ec2b9f46`; PR #114's unprivileged `sshd -T` fallback merged at `5bd67451e9744b4ff9b0f7c7a7a8957213ecf9ef`. HP controller, HP compact ChatGPT service, and Dell node-agent run isolated release worktrees at SHA `5bd67451e9744b4ff9b0f7c7a7a8957213ecf9ef`, package version 0.14.0. `/health/ready` and Dell `/v1/health` passed; before/after tmux pane PID inventories were unchanged on service restarts. Per-service rollback snapshots/scripts are in node-local `~/.cache/terminal-mcp/rollbacks/`.
- The public compact surface now accepts `terminal_turn(action="node_ssh",node_id="dell-linux",args={operation:...})`. Live status/setup/verify/exec reached Dell through the authenticated node channel. Strict proof matched hostname `dell-Latitude-5511`, user `dell`, port 22, pinned SHA256 host key. Structured exec `whoami` returned `dell`, exit code 0.
- Setup added one new product-managed authorized_keys line; the pre-existing independent HP→Dell canary entry remained present. A digest of every non-product authorized_keys line matched before/after, proving other entries were preserved. The prior private key/profile and Dell backup were not read, migrated, or revoked.
- PR #114 addressed Dell's actual `sshd: no hostkeys available` error using only a temporary local parser key that is removed afterward; it does not touch system sshd config or privileges. Live preflight now reports ready on Dell.
- Live acceptance exposed one more idempotency issue: repeating setup leaves exactly one managed key but downgrades stored profile state from verified to configured. PR #115 follow-up branch/worktree `fix/node-ssh-setup-idempotent-20261109` preserves verified state only if registered address, username, port, authenticated host fingerprint, and expected hostname are unchanged. Regression test failed first before the change. Impacted suite: **216 passed, 7 existing MCP metadata deprecation warnings**; compileall and `git diff --check` passed. PR #115 is not yet merged/deployed.
- Dashboard URL `https://terminal-dashboard.mesflow.net/dashboard/nodes` redirected to Cloudflare Access with `auth_status=NONE`; the task-created Chrome page was closed without entering credentials. HP Browser Gateway has Playwright but lacks its bundled Chromium executable. Browser terminal attach/detach has not been tested. Do not bypass Cloudflare or claim browser acceptance.
- M910, MacBook Linux, NEC1, Windows and offline nodes have not yet been configured/verified through product. Windows needs real OpenSSH service/account/ACL testing. `dell-5530` and `mac17-macbook-pro` are offline. Current matrix: `docs/multi-node.md`.
- Worktrees: PR #113 `/home/dell/workspace/.terminal-mcp-worktrees/node-ssh-bootstrap-20261109`; PR #114 `/home/dell/workspace/.terminal-mcp-worktrees/node-ssh-preflight-fallback-20261109`; PR #115 `/home/dell/workspace/.terminal-mcp-worktrees/node-ssh-setup-idempotent-20261109`. Preserve unrelated dirty worktrees and the old fix branch.


## 2026-10-23 — Issue #80 Add Node fresh-add vs repair consent

- In `terminal_mcp/dashboard.py` (`NODES_ADMIN_HTML`), fresh Linux add no longer presents the existing-node replacement checkbox or sends `replace_existing`. Repair mode is entered only by the Repair connection action rendered for a registered Linux node. Its checkbox starts unchecked and must be affirmatively checked. Changing the prefilled node ID clears repair mode and hides/unchecks consent. Server validation in `node_onboarding.py` remains authoritative and still requires the node to exist.
- Regression coverage in `tests/test_windows_onboarding.py`: static constraints plus a real Playwright/Chromium flow over the actual dashboard HTML with intercepted API fixtures. It checks fresh add request shape, invalidation when changing the repair target, and explicit consent before a repair request. Red phase: both static assertions failed before the UI fix. Production code path only; no schema/API change.
- Verification: `tests/test_windows_onboarding.py tests/test_dashboard.py tests/test_dashboard_node_grouping.py tests/test_dashboard_nav_browser_smoke.py` with pinned test dependencies and Playwright -> **268 passed, 4 skipped, 79 deselected**. Final strengthened Browser regression rerun -> **1 passed**. Skips are PowerShell unavailable; deselections follow test configuration. No production API calls that mutate state.
- Production runtime comparison: opened a new task-only tab for `https://terminal-dashboard.mesflow.net/dashboard/nodes`; Cloudflare Access redirected to sign-in (`auth_status=NONE`), so the production dashboard DOM was not available for comparison. Closed only the tab created for this check. No login attempt, deployment, restart, or node operation.
- Delivery: committed/pushed to the existing Issue #80 branch/PR #81; record resulting SHA in the task report. Deploy gate remains closed pending authorized dashboard access and the normal reviewed rollout; do not restart production.

## 2026-10-23 — Issue #80 Linux pairing (live acceptance passed; PR #81 follow-up fixes)

- Work remains isolated in `/home/dell/workspace/.terminal-mcp-worktrees/issue-80-linux-pairing`, branch `feat/issue-80-linux-pairing`. The earlier installer hardening fetches trusted `origin` `refs/heads/main` into a detached temporary worktree, verifies the installer blob and `--source-dir`/`--paired` support before consuming the single-use code, preserves the existing checkout's config and local edits, and installs the temporary source non-editably. Enrollment stays HTTPS and token writes remain atomic with mode 0600.
- Core live acceptance is reported PASSED: MacBook node `macbook` ONLINE/Healthy; official Codex CLI detected and replied `MACBOOK_CODEX_SMOKE_OK` in Terminal MCP session `macbook-codex-clean-smoke-20261023`. No deployment/restart/token mutation is requested in this follow-up; leave rollout for the verified release process.
- Permanent Cloudflare fix in `terminal_mcp/node_agent.py`: every node-agent controller POST (heartbeat and rotated-token refresh) is built through `_controller_post_request`, with explicit `User-Agent: TerminalMCP-node-agent/0.13`, JSON content type and auth attached by callers. Regression tests capture both requests and assert credentials never enter logs.
- Permanent systemd PATH fix in `deploy/install-node-agent.sh`: generated user service gets a quoted explicit PATH beginning with the installer user's `$HOME/.local/bin`, followed by standard system bin directories. Existing unit settings including `KillMode=process` and escaped Markdown backticks are preserved. Runtime test checks the generated PATH and retained kill mode.
- Verification on current source: focused files `tests/test_node_agent.py tests/test_token_rotation.py tests/test_windows_onboarding.py` -> **161 passed, 4 skipped** (PowerShell unavailable); Bash runtime installer test included in that suite, `bash -n deploy/install-node-agent.sh`, and `git diff --check` passed. No GitHub Actions run, service restart, deployment, or live token change.
- PR #81 remains the delivery target: `https://github.com/hungtranbkit/terminal-mcp/pull/81`. Follow-up code commit `c1b710a7f339fe2cb3db209ad8610c1a1bb1c7b3` is pushed to `feat/issue-80-linux-pairing`. Keep this branch/worktree isolated and leave deployment for verified rollout.

## 2026-10-17 — Codex folder-trust first-dispatch regression (merged; HP rollout blocked by release drift)

- Implemented in isolated worktree `/home/dell/workspace/.terminal-mcp-worktrees/codex-first-use-recovery-20261017`, branch `fix/codex-first-use-recovery-20261017`, based on `origin/main` `79d93e8430703f0fdb4b9d92c6caece91cdb1227`. Source commit `f6c039321c6743b660e8360903a76534c47e8f0f`, PR #61 merged 2026-10-17 as main merge commit `73939e439a91403bed7da213bd98f1ea05d95d8a`. The active dashboard/join worktree and tmux sessions were not touched.
- Reproduced a narrow first-use miss using the reported Codex UI shape: `Folder settings can run code automatically` / `Trust and continue` / `Quit` with `› Ask Codex to do anything` also visible. Before the fix, `CodexAdapter.identify_target_state()` returned `composer`; readiness had no exact phrase match; status could miss input; supervised first dispatch only guarded generic trust wording. Thus it could inject task text while a trust decision was still open. A create-time daemon incompatibility menu has existing safe exact-menu navigation for “Run without daemon this time”; it refuses to act without clear menu selection plus existing input authorization and does not restart the shared daemon.
- Added shared narrow `codex_folder_trust_prompt()` recognition in `terminal_mcp/adapters.py`, used it to make adapter/status/lifecycle report a trust blocker even when the composer remains painted, and guarded the Codex first supervised dispatch in `terminal_mcp/direct_task.py`. No path automatically chooses Trust and continue; owner action is required. No generic input permissions were widened and no daemon/config was changed.
- Regression tests added in `tests/test_codex_startup_navigation.py` and `tests/test_issue52_supervised_dispatch.py`: folder trust modal dominates composer, returns structured blocker, is not auto-accepted, stale dialog scrollback does not block a ready composer, and the first task remains undispatched. Red proof before implementation failed (`composer` vs expected `waiting`).
- Verification: relevant suite `tests/test_codex_startup_navigation.py tests/test_codex_direct_dispatch.py tests/test_issue52_supervised_dispatch.py tests/test_session_lifecycle.py tests/test_direct_task_lifecycle.py tests/test_status.py`: **223 passed in 30.95s**. Required PR checks all passed: targeted, permission-contract Ubuntu, and permission-contract macOS. An earlier broader run including `tests/test_send_reliability.py` remained in a long wait; that locally launched pytest process was stopped, and no pass is claimed for that extra file. No full suite or live Codex smoke has been performed.
- Live Terminal MCP `list_nodes`/`list_sessions` (2026-10-17) showed HP, Dell, m910, and Mac online with owner sessions. On HP, the clean workspace `/home/kimex/workspace/terminal-mcp` is `main` at `1b8e7a3816c2a25b87be0bd3de3a372f26dbcfd4`; active `terminal-mcp-http` and `terminal-mcp-chatgpt-v1` run from `/home/kimex/.cache/terminal-mcp/release-28e6450d6211`, `/version` = 0.13.0 at `28e6450d6211b4fa07ea7d2af35893ad0fc0a710`, `KillMode=process`. The canonical source fix was tested against `79d93e8` and current main is `68d553d`; do not cherry-pick this patch onto the older runtime or upgrade the unrelated intervening release without current-SHA release testing. `hp-codex-terminal58-finish-20261016` was observed RUNNING; no user-owned session was altered or closed. A direct request to HP node `/version` returned 403: the node address permits heartbeat/enrollment only and other paths require its authenticated loopback tunnel. No attempt was made to bypass this. The connected compact tool schema still omits both `confirm` and `args`; deleting our own `hp-tmcp-release-preflight-20261017` test shell without confirmation was refused as `CONFIRMATION_REQUIRED` with `deleted=false`, so that session remains and must be cleaned up only after the authorized client exposes `confirm=true`. No rollout/restart or live Codex smoke was performed. Next: use the approved authenticated release/tunnel path, review the current-main-to-HP release delta and active-task recovery, then run controlled create/first-task/cleanup acceptance. Do not disturb `dell-codex-dashboard-oneclick-join-20261017` or other owner sessions. PR #61 checkpoint: `https://github.com/hungtranbkit/terminal-mcp/pull/61#issuecomment-6227729244`; rollback is reverting `73939e439a91403bed7da213bd98f1ea05d95d8a` if deployed.

## 2026-10-16 — Cached browser arguments acceptance fix (HP isolated, not deployed)

- Continued existing `fix/p0-terminal-regressions-20261016` from `3045f3b`; no shared service restart or live state changes. Live ChatGPT `browser_verify` was given an intentionally false assert_text and viewport 390x844, but returned PASS, zero checks and 1348x768.
- Added bounded read-only cached-argument normalization at the actual MCP terminal_turn entrypoint: assert_text/assert_title/assert_status, viewport, screenshot policy. Unsupported/mutating steps and conflicting canonical args fail before backend execution. No auth/confirmation bypass. The cached wrapper default screenshot=on_failure remains harmless for unrelated actions.
- Failing-first proof: 8 original regression tests failed (including PASS vs FAIL, zero checks); 5 cached-default regressions also failed before their fix. Final `pytest -q tests/test_cached_browser_surface.py tests/test_browser_gateway.py tests/test_compact_delete_confirmation.py tests/test_status.py`: 143 passed, 7 existing MCP deprecation warnings (21.71s). Tests call the real MCP entry and BrowserGateway evaluator with a fixture worker; no real-browser acceptance is claimed.
- Full repository test attempt used isolated HOME/state and 2GB/150% CPU cap; timeout 300 exited 124 at approximately 30%. No completed full-suite result, no final pass/failure totals, no CI or release acceptance claimed. The full attempt preceded the final cached-default fix.
- Evidence on HP: /home/kimex/.local/state/portfolio-audit/20261016/{tmcp-cached-red.log,tmcp-default-red.log,tmcp-focused-final.log,tmcp-full-suite.log,tmcp-full-suite.exit}. Private worktree: terminal-client-compat under the same directory.
- Still open: obtain current-SHA CI/review, full integration testing and narrow managed rollout/rollback; verify true and false assertions from the actual connected client after rollout. The conversation tool schema still lacks confirm: closing sessions cannot be marked fixed from these changes. No delete workaround or relaxed permissions added.


## P0-A stale shell completion and browser verification scope — 2026-10-16 (code fixed locally; rollout blocked)

- Audited `/home/dell/workspace/terminal-mcp` without changing its active checkout: branch `fix/codex-session-readiness-20261016` is used by the live `dell-tmcp-readiness-audit-20261016` Codex session, so implementation was isolated in `/tmp/terminal-mcp-p0-regressions` on branch `fix/p0-terminal-regressions-20261016`, based on `origin/main` `28e6450d6211b4fa07ea7d2af35893ad0fc0a710`.
- Current source already wires a nullable boolean `confirm` into `terminal_turn` and strictly validates it; `build_mcp().list_tools()` exposes it as boolean|null. The connected ChatGPT Terminal MCP tool catalog does not expose `confirm` or `args`, so callers cannot use that source contract. A harmless delete probe against a unique nonexistent name returned `SESSION_LOCATION_UNKNOWN` because two nodes were offline; no session was deleted. No shell audit was closed because the connector cannot submit confirmation, and HP's audit worktree is dirty.
- Reproduced the `send_wait` early-IDLE condition with a new classifier test: a shell pane with old activity and no returned prompt was `IDLE`. `terminal_mcp/status.py` now returns `UNKNOWN` until a real prompt appears. The supervisor still reports fresh UNKNOWN-pane tracebacks, while old errors in a stale shell tail are not promoted to live failures.
- `terminal_mcp/browser_gateway.py` now marks the verification scope as `assertions`, `navigation_only`, or `incomplete`; assertion execution and viewport forwarding are covered with fixture-runner tests. The connected tool schema advertises top-level `steps`/`viewport`, while the current source schema uses `args.assertions`/`viewport_width`/`viewport_height`; this cross-surface mismatch still needs resolution and a real connector refresh.
- Tests: the initial shell regression failed before the source fix (`IDLE` vs expected `UNKNOWN`). Final focused compact/delete/browser/status/MCP-schema run: **318 passed**, 7 existing MCP deprecation warnings. Related terminal-wall/live-session/supervisor/send-reliability/compact run: **559 passed** after retaining fresh UNKNOWN-pane traceback classification and excluding stale shell-history errors. `git diff --check` passed. No full suite, live shell START/DONE exercise, connector confirmation delete, staging fixture/browser, deployment or 10-round E2E was performed.
- Branch `fix/p0-terminal-regressions-20261016` is pushed. Code/test commit: `d74426060d7e451e5e3d0c8d9e2d85383f84b018`; Issue #52 evidence comment: `https://github.com/hungtranbkit/terminal-mcp/issues/52#issuecomment-6209161740`. No server was restarted. Dell `/version` still reports `d2370663d503c1f1daee0005f5dd60dcce9acca8`; HP runtime was not directly verified during this pass. Keep `hp-portfolio-audit-20261016` (dirty Task Center worktree) and `dell-portfolio-release-audit-20261016` open; do not touch `dell-tmcp-readiness-audit-20261016` or `hp-mamai-app-handoff-20261016`.
- Next: resolve the external connector schema/refresh with explicit `confirm` and browser step/viewport contract; inspect the HP staging/browser access and backup/rollback policy; integrate this commit through the existing #52 release path, rerun checks on the resulting SHA, then deploy only if the shared-service restart is authorized. Do not claim P0-A complete before these steps.

## Readiness and headless merge resolution — 2026-10-16 (isolated worktree; not deployed)

- Resolved the readiness merge with the deployed headless safeguards retained. `terminal_mcp/direct_task.py` keeps task intent before send, tracks persisted/input/submit/execution receipts, never replays uncertain input, keeps `DISPATCH_UNCERTAIN` active, and leaves dispatch-ACK timeout as `BLOCKED` with `completed_at=None` so target ownership remains held. `EXECUTION_ACCEPTED` is surfaced after submit acceptance but `running_confirmed` stays false until independent pane evidence; `RUNNING` requires that evidence. Composer-swallow recovery remains bounded Enter-only and exposes `STUCK_COMPOSER`.
- `terminal_mcp/adapters.py` retains both the deployed hook-review/trust guards and the incoming Codex daemon-menu detection. The fake task adapter has swallow/draft/activations/is_agent and send_attempts coverage.
- `terminal_mcp/lifecycle.py` handles only two exact visible startup menus: Codex's daemon incompatibility menu may select “Run without daemon this time”; the hook-review menu may select “Continue without trusting”. It acts only when that exact choice is visibly selected, checks session/pane identity again before one Enter, and returns `READY` only after observing the Codex composer. It does not alter shared config, restart a daemon, trust hooks, broaden permission, or bypass sandbox. Authentication, hook, trust, unknown permission menus, and other unrecognized prompts remain structured `BLOCKED` results. Regression coverage is in `tests/test_session_lifecycle.py`.
- Preserved existing headless (`terminal_mcp/headless.py`) ownership, delivery/execution ACK timeouts, no blind replay, task lookup, checkpoint, and cleanup behavior. No API/schema/config/dependency changes.
- Verification is in `.git-local-evidence/merge-result.md`; the separate runnable groups passed, while full lifecycle verification is blocked by the test tmux socket permission issue. Earlier exploratory repository-wide run was interrupted at 19%; no full-suite green claim. No deploy, restart, push, merge commit, or production API access occurred.
- Branch: `release/headless-readiness-20261016`, based on the isolated merge worktree. Remaining actions: stage the resolved conflict paths when shared Git metadata is writable; rerun the full lifecycle file and combined requested suite where the isolated test tmux socket is permitted.

## Terminal MCP source reliability audit — 2026-10-08 (deployed)

### Source findings and changes
- Production `prompt_submissions.db` had 128 Codex rows finalized `STUCK` with `execution_evidence_timeout`. `VerifiedSubmitWatchdog.run()` made an evidence timeout terminal despite remaining Enter budget, excluding the row from `SubmissionStore.active()` and restart recovery. The fix keeps it `SUBMITTING` while recovery is possible and keeps exhausted budgets terminal. The receipt includes concrete watchdog evidence on unconfirmed delivery.
- The canonical HP controller routes to Dell's `terminal-node-agent`. Its Starlette app created by `build_node_agent()` had no lifespan hook, unlike the local HTTP app, and therefore never ran `TerminalService.start_submission_sweeper()`. Added a config-gated lifespan start/stop hook in `terminal_mcp/node_agent.py`; `windows_agent.py` uses the shared builder. `tests/test_node_agent.py::test_node_agent_runs_submission_sweeper_for_its_lifetime` covers startup and shutdown.
- Durable owner/generation transitions, missing-pane reconciliation, queue completion evidence, direct-task idle-is-not-complete, and lifecycle cleanup were audited. Existing tests cover these paths; no new source changes were needed for those symptoms.
- Queue tools had been retired by default. The user request to address disabled queue authorized the supported server opt-in `TERMINAL_MCP_ENABLE_QUEUE=1` on HP and Dell controllers. Per-lane `auto_dispatch_enabled` gates remain off.

### Verification
- Focused reliability group: **305 passed** across node agent, watchdog, send reliability, prompt submission upgrade, composer evidence, stale recovery, queue engine, lifecycle reconciliation, and direct-task lifecycle.
- Full `pytest -q`: **9,438 passed, 56 failed, 13 skipped, 102 deselected** in 23:45. It is not green. Failures include knowledge-map completeness, retired queue/contract expectations and queue E2E, observer/transport, routing, project/task migration and rename, tmux ownership, and work UI. The full-suite run had no focused watchdog/composer/node-agent failure.
- `git diff --check`: passed. Branch `fix/terminal-mcp-source-reliability-20261008` is based on `main` `0ecb9ba`, pushed to `origin`; runtime commits are `60c5cc8` (recoverable evidence timeout) and `8eefe3f` (node-agent sweeper). Documentation-only audit commits follow them.
- After the baseline comparison, both controller worktrees were advanced and all three services restarted. At final verification HP controller, Dell fallback controller, and Dell node-agent source worktrees were clean at `567cb24ca031280b86410b0f270897f5ada5f255`; both controllers' `/version` matched that commit and were ready. Dell worker `/v1/health` was ok with a new generation. Unit rollback backups were checked present and untouched.
- Through canonical HP MCP routing to `dell-linux`, **20/20** shell cycles passed create READY → confirmed submit → unique printed output token → confirmed deletion. All cycle sessions were deleted.
- Isolated routed Codex recovery: stopped Dell's local HTTP controller so its sweeper could not mask worker behavior; created Codex session through HP with startup menu visible and durable row `SUBMITTING`, enter_count=0. Restarted Dell node agent (generation changed, tmux persisted); row remained active at enter_count=0 while the menu was present. After inspecting the exact menu and explicitly selecting “Run without daemon this time,” the node-agent sweeper sent one Enter; durable receipt became `ACCEPTED`, enter_count=1, with `adapter_execution_evidence`. Codex displayed `• TMCP_CODEX_AGENT_SWEEPER_1008`; session was deleted and the local Dell HTTP controller restarted and returned ready.
- A first Codex verifier falsely counted the token while it was still in the composer draft; that probe was deleted and not counted. The successful isolated verification distinguishes Codex's `•` response output from the `›` draft line.
- Repeated isolated recovery after deploying commit `567cb24`: with Dell's local HTTP controller stopped, HP routed to Dell and created submission `86423e6d2a84445489a48881c3c24234` in `SUBMITTING`, enter_count=0. Restarting the node-agent changed generation `2a59cce07bc26ae7` → `23a2a0e13a017fa4`; row stayed active at enter_count=0 with the Codex menu visible. After inspecting the menu and explicitly choosing “Run without daemon this time,” Codex rendered `• TMCP_FINAL2_DEPLOYED_RECOVERY_1008`, and the durable row became `ACCEPTED`, enter_count=1 with `adapter_execution_evidence`. The probe session was deleted, then Dell's controller was restarted and returned ready.
- Earlier service restart recovery check on Dell printed before/after tokens across `terminal-mcp-http.service` restart, with the tmux PID unchanged. A harmless queue canary confirmed queue tools are exposed after server opt-in while its lane remained `auto_dispatch_enabled=false`, task stayed QUEUED, and no prompt reached the pane; it was cancelled and deleted.

### Deployment and rollback
- The HP controller worktree is `/home/kimex/.cache/terminal-mcp/source-reliability`; Dell service worktree is `/home/dell/workspace/terminal-mcp/.paperclip/worktrees/terminal-mcp-source-reliability`.
- Temporary drop-ins: HP `~/.config/systemd/user/terminal-mcp-http.service.d/99-terminal-mcp-source-reliability.conf`; Dell `~/.config/systemd/user/terminal-mcp-http.service.d/99-terminal-mcp-source-reliability.conf`; Dell `~/.config/systemd/user/terminal-node-agent.service.d/99-source-reliability.conf`. They set source path/PYTHONPATH and queue opt-in on controllers. Backups: `/tmp/terminal-mcp-http.pre-source-reliability.unit` on each host and `/tmp/terminal-node-agent.pre-source-reliability.unit` on Dell.
- Rollback: on HP remove its controller drop-in and restart that unit; on Dell remove both controller and node-agent drop-ins and restart both units. Run `systemctl --user daemon-reload` before restarts. This restores each original unit working directory/environment and queue default. Revert to commit `60c5cc8` only if retaining the first timeout fix while removing the worker lifespan change; full rollback is to the backed-up original units/source.

### Remaining follow-up
- Codex's feature-settings menu is still not recognized by `terminal_send_text(prompt_response=true)`. Normal send correctly withholds Enter; this audit selected the exact visible option using the existing key-send path. A scoped, parsed-choice action remains the existing follow-up in “Open bug: menu guard deadlocks explicit numeric choices.”

## Full-suite failure triage — 2026-10-08
- Compared the affected modules on a detached `main` worktree (`0ecb9ba`) and this branch. Both runs were **54 failed, 319 passed**. The exact 54 failing node IDs match; introduced regressions: **0**, resolved failures: **0**.
- Root-cause groups for those 54 baseline failures:
  - 3 knowledge-map completeness/provenance assertions: the index omits eight existing package modules (`direct_contract`, `direct_task`, `live_sessions`, `live_sessions_page`, `queue_policy`, `session_reconciler`, `shell_dispatch`, `task_labels`). No changed runtime file or new module caused this.
  - 42 queue/task-start surface failures across start, project, route, observer, rename, migration, E2E, and requeue tests: tests expect retired-by-default queue tools and the old task-start contract. Default test app construction omits `terminal_enqueue_task` / `terminal_verify_requeue`, or returns `QUEUE_DISABLED_USE_DIRECT_SESSION`. The live HP/Dell controllers intentionally opt in via `TERMINAL_MCP_ENABLE_QUEUE=1`; per-lane dispatch stays off. This is existing source policy and not caused by this branch. The final E2E case also has a cleanup defect: when setup fails before assigning `new_name`, its `finally` masks the original queue-tool error with `UnboundLocalError`.
  - 2 queue transition contract assertions: tests expect `QUEUED -> BLOCKED` and `DISPATCHING -> COMPLETED` to be invalid, while the baseline transition table allows them.
  - 2 route latency tests: their `_StubController` lacks `_reconcile_ownership`, which the baseline controller invokes.
  - 2 work UI tests: fixture transitions into `RUNNING` without the execution evidence required by the baseline queue store.
  - 1 orchestration policy assertion and 2 transport assertions: tests assert older/missing policy phrases while generated server instructions use the current policy text.
- The original full run had 56 failures. Its extra two—concurrent integration-loop merge and untagged tmux-squatter cleanup—both passed when rerun together on baseline and branch. They did not reproduce outside the full-suite run; classify as suite-order/flaky, not a regression.
- Rerun on the final code: focused reliability suites **305 passed**; affected-module comparison **54 failed, 319 passed** on both baseline and branch; the two additional full-run failures passed on both. Full-suite release remains not green due the 54 existing failures and the two non-reproduced full-run failures. No source fix was warranted for this task's change set; triage these baseline failures in their respective workstreams before treating the repository-wide suite as green.
## 2026-10-19 — ECC project-local opt-in (in progress; branch `feat/ecc-integration-20261019`)

- Worktree `/home/dell/workspace/.terminal-mcp-worktrees/ecc-integration-20261019`, based on `origin/main` `b97046d`; no production deployment. Upstream ECC reviewed from `affaan-m/ECC` commit `76aaa77df6adc5b889e689007bf99b9a4f74af34`, version 2.2.3.
- Added `terminal-mcp-ecc-setup`: default/explicit dry-run preflight, explicit `--apply`, selected skills copied only to project-local `.claude/skills` and `.agents/skills`; rejects path traversal, symlink payloads/parent escapes, missing files and collisions; does not copy hooks or touch global config/skill roots.
- Added read-only `EccProvider` stage resolution, optional node-profile reporting for Claude/Codex, and docs in `docs/ECC_INTEGRATION.md`. Skill provider integration remains opt-in per enabled stage.
- Verification: `tests/test_ecc_project_setup.py tests/test_skill_provider.py tests/test_node_profile.py` -> **57 passed**; `compileall` and `git diff --check` passed. Manual reviewed-upstream smoke: dry-run showed six local paths and created no skills; explicit apply copied the selected three skills to Claude and Codex project roots. The temporary upstream smoke project was removed after verification.
- Commit `c9b9dd1` pushed; PR https://github.com/hungtranbkit/terminal-mcp/pull/76 OPEN; Graphify and unified-memory Ubuntu/macOS checks all SUCCESS. Do not deploy.

## P0 dispatch repair status — PR #75 (separate branch)

- `fix/p0-task-dispatch-20261019` head `882e1dcf47538e91120de6f058827939d2554787`, PR https://github.com/hungtranbkit/terminal-mcp/pull/75, OPEN; GitHub targeted, submit-invariant, and unified-memory Ubuntu/macOS checks all SUCCESS. Local suites: 89 focused and 229 broader passed.
- Local Codex CLI scratch commands were rejected with exit 159. A separate live Terminal MCP run on mac17 executed a unique Codex task: `SUBMIT_CONFIRMED` -> `RUNNING` -> `IDLE`, created/read the exact marker file, removed it, and its test session was deleted with `tmux_absent_verified: true` and a `KILLED` tombstone. This exercised deployed code, not PR #75. The patch branch is un-deployed and still awaits patched-code runtime acceptance/review; do not deploy.

## Codex readiness and dispatch safety — 2026-10-16 (local fix; not deployed)

- Verified repository: `/home/dell/workspace/terminal-mcp`, branch `main` at start (`e39bdd1`), initially clean; current patch branch is `fix/codex-session-readiness-20261016`. Dell has Codex CLI `0.162.0`; `codex exec --help` confirms stdin prompt (`-`), `--cd`, `--sandbox`, `--json`, and `--output-last-message`. HP SSH from Dell failed with `Permission denied (publickey)`. Read-only access through Terminal MCP verified HP checkout/service facts below; no deploy or rollback was attempted.
- Live Terminal MCP read-only `list_nodes` on 2026-10-16 reported `hp-linux` online/healthy with Codex available and `dell-linux` online/healthy with Codex available; `m910` was overloaded with Codex unavailable, while `dell-5530` and `macbook` were offline.
- A task-scoped read-only HP shell verified `/home/kimex/workspace/terminal-mcp` clean on `main` at `1b8e7a3`, Codex CLI `0.154.0`, and `terminal-mcp-http` active as a **systemd user** unit (the system unit is inactive); `terminal-mcp-chatgpt-v1` was also active. The audit session `hp-linux/p0-hp-inspect-20261016` was deleted and its registry tombstone/absence were confirmed. The prior live `list_nodes` snapshot shows hp-linux online, Dell online, m910 overloaded/Codex unavailable, dell-5530 and macbook offline.
- Root cause evidence: `SessionLifecycleService.create()` considered a Codex session `READY` from `pane_current_command == codex` alone. A new regression with a live-process-shaped pane showing `Run without daemon this time / Restart with these settings / Cancel` failed before the fix because it returned `READY`. `DirectTaskSupervisor.start()` also inserted a task as `RUNNING` before dispatch, and `_dispatch()` retained that state when a send was unconfirmed; polling could retry the same unconfirmed prompt.
- Local code changes: `terminal_mcp/lifecycle.py` now recognizes the Codex composer as ready, returns structured `BLOCKED` for startup menu, workspace trust, hook and configuration warning prompts, and returns `CODEX_READINESS_TIMEOUT` after the configured create deadline. It never answers those prompts. `terminal_mcp/adapters.py` recognizes the specific first-launch menu as `TARGET_WAITING`, so send's existing guard refuses both text and Enter there. `terminal_mcp/direct_task.py` now uses `DISPATCHING -> EXECUTION_ACCEPTED -> RUNNING` (RUNNING only after observed execution), `DISPATCH_UNCERTAIN` for unconfirmed submits, no automatic resend across uncertainty, and `EXECUTION_ACCEPTANCE_TIMEOUT` after 300 seconds without execution/completion evidence. `tests/test_session_lifecycle.py`, `tests/test_adapters.py`, and `tests/test_direct_task_lifecycle.py` cover these cases.
- Security posture: no sandbox/approval bypass flag or auto-accept path was added; existing `codex_yolo` behavior was not changed. CWD validation remains before process creation.
- Verification: regression tests were observed failing before their corresponding fixes. Focused run `.venv/bin/python -m pytest -q tests/test_direct_task_lifecycle.py tests/test_session_lifecycle.py tests/test_adapters.py tests/test_verified_submit_watchdog.py` passed **156 tests**; broader lifecycle/dispatch/adapter/compact/MCP/reconciler run passed **328 tests**, with 5 deselected and 7 existing MCP metadata deprecation warnings. `git diff --check` passed. No full suite, headless `codex exec` task integration, HP deployment, or ChatGPT-to-Codex E2E was performed.
- Not accepted/deployed. Implementation commit `9db06c06f9a99e7f91c17792e269a618aaa92eb2` on `fix/codex-session-readiness-20261016`. Remaining required work: implement and test a durable, permission-preserving `codex exec` execution/receipt path; complete progress watchdog and safe checkpoint/cleanup/restart reconciliation; obtain authorized HP access and prepare rollback; deploy HP first; then run 10 real ChatGPT-to-Codex create/dispatch/execute/cleanup rounds. Do not report DONE until those steps pass.

## Direct-session-first compatibility — 2026-10-08 (branch only, NOT deployed)

- With `TERMINAL_MCP_ENABLE_QUEUE=0` (or unset), `terminal_turn(action="start")`
  and its `run`/`dispatch`/`start_task` aliases now normalize to the existing guarded
  `send` path for an **existing** target. No automatic session creation, enqueue,
  dispatch tick, queue follower, or implicit direct supervisor is started.
- `long_task=true` is accepted for compatibility on `send`/`send_wait` in this mode;
  it does not create queue work or enable automatic continuation. New clients should
  use `create_session` then `send`/`send_wait`; explicit `supervise` remains separate.
- Compatibility calls preserve explicit `idempotency_key`, or use legacy `request_key`
  when it is absent. They return canonical direct `action="send"` / `"send_wait"`
  and guarded delivery evidence, **not** a queue receipt/task ID. Missing target/text,
  binding resolution, authorization/menu/identity refusals, uncertain delivery and
  task labels still use the existing direct path. No retry or guard bypass was added.
- Actual queue producers and manual dispatch remain disabled; server-side opt-in
  (`TERMINAL_MCP_ENABLE_QUEUE=1`) retains the old queue behavior. Historical task/batch
  status, queue status/events/metrics remain readable without changing queue data.
- Updated `terminal_turn` description and deprecated `long_task` schema help, policy
  v1.4.2 and its generated document. Aligned stale queue-first policy assertions and
  the title+metadata invariant with the existing guidance. Legacy engine tests now
  explicitly opt into queue mode. Compact-turn CI includes these regression suites.

Validation evidence:
- RED before implementation: 23 failures / 4 passes in the 27 new compatibility
  cases; GREEN after implementation: 27/27. Additional tests cover bound sends,
  labels and uncertain delivery.
- Real MCP wiring tests compare a complete SQLite `iterdump()` before/after both
  confirmed and blocked compatibility sends plus historical reads; all tables and
  events remain identical. The terminal transport is stubbed, never production.
- Final targeted run: **540 passed**, 17 MCP deprecated-field warnings, 109.57s.
  Covers compact routing, policy/schema/sidecar wiring, queue persistence/config,
  legacy one-call start, delivery guards, direct lifecycle, session resources and
  send reliability; exact command is in the PR. Full suite/live production tests
  were not run. Tests use isolated state and tmux sockets. No production controller restart,
  deployment, API Gateway queue operation, or production queue DB mutation performed.

### Historical issue #52 evidence

## Issue #52 supervised dispatch — 2026-10-12 (deployed on HP)

- PR #53 (`fix/issue52-supervised-dispatch`). The persist-first supervised dispatch has these guarantees:
  - a receipt ladder, with RUNNING only on observed execution
  - honest non-running states: STUCK_COMPOSER, WAITING_INPUT, DISPATCH_UNCERTAIN
  - no typing into boot dialogs (Codex "Hooks need review", Claude trust and auto-mode dialogs)
  - an ack veto when the composer still holds the prompt
  - idempotent `supervise` and `supervise_status` that work from any client
  - queue-OFF guidance that points to supervise
  - `tail_lines` clamped to 20
  - details: `docs/CHATGPT_USAGE.md` §3a, `docs/REQUIREMENTS.md` TMCP-DISPATCH-001..010
- Tests:
  - Full suite on the branch: 98 failed / 9426 passed.
  - Baseline main e39bdd1: 99 failed / 9389 passed.
  - 0 regressions. Pre-existing failures are retired-queue contract tests, knowledge map and work UI.
  - Deploy tree 5a27028 (branch + reliability d237066): no new non-flaky failures. Windows onboarding/session-host tests that failed in the full run passed on rerun (143 + 31).
- Live evidence (`docs/evidence/`):
  - 20/20 isolated Claude cycles DONE, with 0 lost tasks and 0 duplicate sends.
  - On a real Codex hooks menu, the task went to WAITING_INPUT with `dispatches=0` and nothing typed.
  - 6/6 production cycles through the HP compact sidecar, routed to dell-linux: DONE, dedup, sessions deleted. HP itself was at 10/10 sessions, so the probes did not run there and no user session was touched.
- Deployment on HP:
  - The controller and sidecar run `/home/kimex/.cache/terminal-mcp/issue52-deploy`, branch `deploy/issue52-on-reliability-20261012` @5a27028, via drop-ins `99-zz-terminal-mcp-issue52.conf` in `terminal-mcp-http.service.d/` and `terminal-mcp-chatgpt-v1.service.d/`.
  - Queue stays `TERMINAL_MCP_ENABLE_QUEUE=0`.
  - Backup: `~/.local/state/terminal-mcp/backup-issue52-20261012-205717/` holds the unit drop-ins tgz, a `direct_tasks.db` copy, and the tmux list and version before deploy.
  - Rollback: delete both `99-zz-terminal-mcp-issue52.conf`, run `systemctl --user daemon-reload`, then restart `terminal-mcp-http` and `terminal-mcp-chatgpt-v1`. The direct_tasks migration is additive, so the old code reads the new columns fine. tmux sessions were preserved (KillMode=process); the session list was identical before and after.
- Not deployed: Dell controller and node-agent are still on their previous build.

## HP dashboard cutover + m910 memory guardrails — 2026-10-06 (deployed)

- Dashboard/Fleet Cloudflare tunnel  is now served from canonical controller HP.  on HP is enabled+active and uses  -> .
- Dell copy of  is disabled+inactive. This removes the stale Dell Fleet view/split dashboard path. Public  still goes through Cloudflare Access;  still redirects to .
- Rollback dashboard: on HP ; on Dell . Never leave both enabled except during a short cutover.
- m910 memory guardrails were applied persistently with  to Chrome/OpenClaw cgroups. Current limits: chatgpt 900M/1200M, deepseek 700M/900M, facebook-radar 900M/1200M, fbpublisher 400M/600M, gemini 800M/1100M, grok 1400M/1800M, meta 600M/800M, muse 800M/1100M, openclaw 2200M/2800M ();  is 128-512M per service.
-  on m910 remains protected with MemoryLow=256M, MemoryMax=512M and CPUWeight=500. At application time m910 had 15.4GB RAM, ~8.9GB available, 2.7GB swap still resident from the earlier OOM, and no new OOM event in the last 10 minutes. Existing swap was intentionally not force-cleared because passwordless sudo is unavailable; the new cgroup limits prevent renewed unbounded growth.
- Rollback memory guardrails per service:  then .

## Node registry flapping / list_nodes vs create_session — 2026-10-06 (fixed, deployed)

Symptom from ChatGPT: m910 kept alternating online/offline. `list_nodes` showed m910 online and healthy, and the very next
`create_session(node="m910")` returned `NODE_UNREACHABLE`. hp-linux was listed online, yet create returned `NODE_NOT_FOUND`.

### Topology (verified 2026-10-06; supersedes older notes that call m910 or Dell "the controller")
- **Canonical controller = HP** (`hp-linux`, `kimex@100.67.53.117`, `~/workspace/terminal-mcp`). Units:
  `terminal-mcp-http` (8766 on loopback, plus the tailnet address for node heartbeats/enrollment only),
  `terminal-mcp-chatgpt-v1` (127.0.0.1:8768, the compact one-tool ChatGPT surface), and `terminal-mcp-tunnel`. The tunnel is
  tunnel-client profile `terminal-mcp`, tunnel id `tunnel_6a952da18e308191bfeb3c138409704b`, and points at 8768.
- All node agents heartbeat to HP: m910 (`100.117.214.87:8790`, `~/terminal-mcp`), dell-linux (`100.81.85.120:8790`), and
  dell-5530 (via m910's heartbeat relay). m910 runs **no controller** any more; it is a worker only.
- **Dell is a fallback controller only** (`terminal-mcp-http` on 127.0.0.1:8766). Its registry is not fed by heartbeats: m910
  has been offline there since 09-10 with a stale LAN endpoint, and hp-linux is missing. Dell still serves the dashboard
  Cloudflare tunnel (`terminal-dashboard`/`terminal-login.mesflow.net`, tunnel `8c7346ce…`) because HP has that config but
  does not run it. **The dashboard therefore still shows Dell's stale fleet view.** Follow-up: move that tunnel to HP
  (check webauth/Access users first). It was not changed in this task.

### Root causes
1. **Split brain (main cause of the reported symptom).** Dell's `terminal-mcp-tunnel.service` (profile `terminal-mcp`, same
   tunnel id, → Dell 8766 full surface) ran alongside HP's. In 24h, Dell forwarded 1791 ChatGPT calls and HP 1768. Dell's
   unversioned `~/.local/bin/terminal-mcp-tunnel-guard` still treated **m910:8766** as the primary. m910 stopped serving 8766
   when the controller moved to HP, so the guard always allowed Dell to join. The guard's `enforce` mode was not on any timer.
   A list answered by HP followed by a create answered by Dell produced exactly the observed NODE_UNREACHABLE/NODE_NOT_FOUND.
2. **Reconnect amplifier (code).** The execution-probe backoff (`next_retry_at`, up to 300s) earned during a host stall
   survived the heartbeat gap. `NodeHealthService.evaluate` never probes a non-online node, so after heartbeats resumed the
   node stayed DEGRADED/`EXECUTION_DOWN` for minutes. HP's `node_status_events` show m910 cycling online→degraded→offline
   15:38–16:51 UTC on 10-05.
3. **Stale "online" (code).** A successful probe is cached for `probe_interval_seconds` (20s). Transport failures in routed
   create/send were not fed back into health, so `list_nodes` kept saying online while creates failed.
4. **m910 host pressure (environment).** Swap at 2.7G and many Chrome profiles (facebook-radar, grok, gemini, chatgpt,
   deepseek, muse) plus openclaw caused snapd and journald watchdog timeouts (journald at 23:51 local), and a global OOM
   killed `facebook-radar-chrome`. The agent cgroup showed `sock_throttled`, and heartbeat pushes timed out
   (22:43–22:57 local). This is still a risk: those browser services are other projects' and were not capped.

### Changes (commit `d2d4417` on main)
- `terminal_mcp/node_registry.py` `heartbeat()`: a heartbeat that ends a transport gap (no previous heartbeat, or the
  previous one is older than `degraded_after_seconds`) clears **only** `next_retry_at`. The failure count and state stay, and
  the next read must still earn ONLINE with a real probe. Heartbeats inside the fresh window keep backoff, as before.
- `terminal_mcp/node_health.py` `record_operation_failure()`: records a routed operation's network failure as a failed probe.
  `allow_self_heal=False`, so one slow operation never restarts an agent.
- `terminal_mcp/controller.py` `_note_transport_failure()`: called from `terminal_create_session` and `_route` on
  `NodeClientError` with `http_status is None`. Skipped for HTTP 4xx/5xx and for the local node. create_session
  `NODE_NOT_FOUND` now carries `controller_node_id` and `known_node_ids`; `NODE_UNREACHABLE` carries `controller_node_id` and
  `health_state`, so a misrouted call identifies the controller that answered it.
- `deploy/tunnel/terminal-mcp-tunnel-guard` is now versioned. The primary is **required** in
  `~/.config/terminal-mcp/tunnel-guard.env`; without it the guard fails closed. Modes: `condition`, `enforce`, `status`.
  Supporting files: `deploy/tunnel/tunnel-guard.env.example` (HP 100.67.53.117:8766; units = `terminal-mcp-tunnel.service`
  only) and `deploy/systemd/terminal-mcp-tunnel-guard.{service,timer}.example` (enforce every 60s). README updated.
- `deploy/install-node-agent.sh` and `deploy/systemd/terminal-node-agent.service.example` gain `MemoryLow=256M` and
  `CPUWeight=500`.

### Tests
- New `tests/test_node_flapping_consistency.py` (6) and `tests/test_tunnel_guard.py` (3). RED on the pre-fix main: 4 of the
  6 consistency tests failed for the intended reasons.
- Focused node/controller/routing run, 409 passed and 4 skipped (pre-existing "phase 2 not landed"). Files:
  `test_node_health`, `test_controller_health_recovery`, `test_node_registry`, `test_controller`, `test_controller_affinity`,
  `test_selfhost_controller_outage`, `test_session_ownership`, `test_dashboard_nodes{,_connect}`, `test_node_agent`,
  `test_node_client_permissions`, `test_scheduler*`, `test_connection_manager`, `test_chatgpt_sidecar`,
  `test_mcp_app_wiring`, `test_session_task_label_node_sync`. Also `test_node_agent_install`, with guard and consistency
  tests: 35 passed. The full suite was not run.

### Deploy (2026-10-06 ~06:40–06:45 +07)
- **Dell:** installed the new guard (old copy kept as `~/.local/bin/terminal-mcp-tunnel-guard.bak-20261006-m910primary`),
  `~/.config/terminal-mcp/tunnel-guard.env` (primary HP), and enabled `terminal-mcp-tunnel-guard.timer`. Enforce stopped
  Dell's `terminal-mcp-tunnel.service`, and a manual start is now skipped (`exec-condition`). `cloudflared-terminal-mcp-dashboard`
  was left running. `terminal-mcp-http` was restarted on `d2d4417` with tmux 19→19. Added
  `terminal-node-agent.service.d/60-pressure-priority.conf` (MemoryLow and CPUWeight, applied by daemon-reload; the agent was
  not restarted because its code is unchanged since 29cd75d).
- **HP:** `git pull` to `d2d4417`, then restarted `terminal-mcp-http` and `terminal-mcp-chatgpt-v1`. `/version` is `d2d4417`
  and tmux went 6→6.
- **m910:** `~/terminal-mcp` moved from `f40e6a2` (09-28) to `d2d4417` with no dependency changes. Added the same
  `60-pressure-priority.conf` and restarted `terminal-node-agent` (KillMode=process; tmux lives in a login scope). `/v1/health`
  is ok. HP receives m910 heartbeats every 20s.

### Live verification
- Ran through HP's real ChatGPT surface: an MCP client calling `terminal_turn` on `http://127.0.0.1:8768/mcp`. 20 rounds,
  each with `list_nodes` and then `create_session(node=X)` → `inspect X/name` → `delete_session(confirm)` for m910, hp-linux
  and dell-linux. Result: **60/60 ok, 0 failures**. All three nodes listed `online` in every round, and every create landed
  on the requested `node_id`. The final `list_sessions` showed no `test-flapcheck-*` leftovers.
- An earlier single round left 3 probe sessions because of a verifier parsing bug; they were deleted through the same
  surface, and `tmux ls` on HP, Dell and m910 shows none.
- After deploy: HP `node_status_events` has no new m910 transition (the last one is still 10-05 16:51 UTC online). Dell
  forwarded 0 calls after 06:41 +07 and its tunnel stays `inactive`; HP is the only tunnel client.
- Not verified live: a real m910 stall/reconnect after deploy (covered by unit tests only).

### Remaining risks / next actions
- m910 memory pressure is not solved. Consider `MemoryHigh`/`MemoryMax` on its browser services (owned by the
  chatgpt-gateway / facebook-radar lanes); if they are capped, the agent stays protected.
- Move the dashboard Cloudflare tunnel to HP, or point Dell's dashboard at HP, so the browser Fleet view matches ChatGPT's.
- If HP goes down, Dell takes the tunnel within one guard start and serves with its own stale registry: only dell-linux is
  usable there. That is intended degraded behaviour.
- Older notes below that describe Dell or m910 as the controller are historical.

## Open bug: menu guard deadlocks explicit numeric choices — 2026-10-05 (not fixed; owner = Terminal MCP lane)

- Seen on Dell: Claude Code session `cdtm-runway-router-integration-1005` (Claude session `a92cfe50…`) waited on an AskUserQuestion
  menu ("Temp space", options 1–4, `Enter to select · ↑/↓ to navigate · Esc to cancel`). The orchestrator explicitly submitted a safe
  numeric selection. The pre-send menu/confirmation guard (`TARGET_AWAITING_APPROVAL`, the menu chrome patterns in
  `terminal_mcp/adapters.py` `_WAITING_PATTERNS`) still blocks every send to a pane showing a menu, explicit choices included. The pane
  stays stuck indefinitely: the orchestrator cannot answer it, and the agent cannot continue. The work was finished from another session.
- **Do NOT disable or loosen the guard globally.** It correctly stops a free-text send from pressing Enter on whatever option is highlighted.
- Proposed fix (this lane, later): a scoped, explicit `answer_prompt` / validated-choice action. It should:
  1. re-read the pane and parse the visible menu (numbered options + highlighted line);
  2. accept only a choice index (or exact label) that exists in that parsed menu, plus an expected-prompt fingerprint
     (question text hash) so a stale or different menu is refused;
  3. send only the navigation keys/digit + Enter for that option, then verify that the menu is gone or changed;
  4. stay audited, idempotent (receipt key) and owner/lease-checked like other sends; never accept free text in this path.
- Tests to add: a free-text send to a menu pane is still refused; a valid index is accepted exactly once; an out-of-range index or
  fingerprint mismatch is refused; the "Type something"/"Chat about this" options are refused unless explicitly allowed.

## Legacy `node="local"` create-session alias — 2026-10-04

After the Dell controller was assigned canonical ID `dell-linux`, explicit
`create_session(node="local")` still returned `NODE_NOT_FOUND`. The session
lookup path already mapped `local/<session>` to the canonical local ID, but
`ControllerService.terminal_create_session()` did an exact registry lookup for
the explicit node argument without applying that alias.

- `terminal_mcp/controller.py` now maps the legacy explicit node value `local`
  to `self.local_node_id` only when this controller has a different canonical
  ID. Unknown IDs remain fail-closed; no capacity checks or remote routing were
  relaxed.
- Added regression test
  `test_create_legacy_local_node_alias_routes_to_canonical_local_node` in
  `tests/test_controller.py`. TDD RED reproduced `NODE_NOT_FOUND`; after the
  change the test passed.
- Deployed by restarting the Dell user service. Live `list_nodes` showed
  `dell-linux` online with Claude/Codex available (reported overloaded at that
  moment). Live `create_session(node="local")` and `create_session(node="dell-linux")`
  each returned `READY`, `node_id=dell-linux`; probes sent only the shell `exit`
  command and subsequent inspect confirmed both absent. No audit task/session
  or product code work was started.
- Verification: MCP wiring 3 passed; identity + alias + explicit-node guard
  tests 5 passed; `git diff --check` passed. A broader controller/MCP run had
  12 failures and 53 passes; failures cascaded from tests using automatic
  placement while this Dell host's live metrics classified it overloaded.
  Full suite not rerun.
- `m910` and `hp-linux` registry-vs-Fleet divergence documented above remains
  unresolved; this fix only ensures the Dell controller's canonical and legacy
  local IDs reach the same local node.

## Dell local-node routing identity — 2026-10-04

Reproduced `create_session(node="dell-linux") -> NODE_NOT_FOUND`: the live
Terminal MCP execution controller listed this host as node ID `local`, while
explicit create routing performs an exact `NodeRegistry` ID lookup. Fleet's
display/telemetry did not make `dell-linux` an execution-registry key.

- Set `TERMINAL_MCP_LOCAL_NODE_ID=dell-linux` and
  `TERMINAL_MCP_LOCAL_NODE_NAME=Dell Linux` in the user service drop-in
  `/home/dell/.config/systemd/user/terminal-mcp-http.service.d/95-node-identity.conf`.
  This uses the repo's supported canonical-local identity mechanism; code and
  remote-node credentials were not changed.
- Reloaded/restarted local `terminal-mcp-http.service`; service is active. Live
  `list_nodes` now returns `dell-linux` online with Claude/Codex available.
  A temporary shell probe created with `node="dell-linux"` returned READY and
  the correct node ID; subsequent inspect reported the probe absent. No audit
  session/task was created and no prompt was sent.
- Focused identity/controller tests: 12 passed. The existing full suite has
  known unrelated failures (see above); it was not rerun for this env-only fix.
- Remaining fleet divergence: the same execution-controller list still shows
  `m910` offline and has no `hp-linux`, while the separately viewed Fleet says
  those nodes are online/healthy. Reconcile the Fleet source with the execution
  controller's `NodeRegistry`/connection config before claiming fleet-wide
  routing consistency. Do not silently route a different host for those IDs.
- The main worktree's pre-existing uncommitted lifecycle fix was preserved.

## Session cleanup safety fix — 2026-10-04

Terminal MCP lifecycle cleanup previously treated the recovery-grace timeout as
proof that Claude/Codex work was abandoned. This could checkpoint dirty work and
then close its tmux session even though task completion was unknown.

- `terminal_mcp/session_reconciler.py` now retains agent/development sessions
  with unproven completion as `RECOVERY_REQUIRED` after grace expiry. A checkpoint
  preserves code but is not a completion signal. Cleanup remains automatic only
  with positive completion/orphan evidence or for an expired non-agent service
  pane; explicit operator lifecycle actions are unchanged.
- Configuration and MCP tool docs in `terminal_mcp/config.py`,
  `terminal_mcp/mcp_app.py`, and `config.example.yaml` document this policy.
- Focused verification: `tests/test_session_lifecycle_reconciler.py`,
  `tests/test_mcp_app_wiring.py`, and `tests/test_direct_task_lifecycle.py`:
  51 passed before deployment and passed again after deployment (5.66s).
  `git diff --check` passed.
- Deployed to the local Dell `terminal-mcp-http.service` by restart on 2026-10-04;
  service is active and uses `KillMode=process`. The four reported recovery tmux
  sessions remained alive across restart: `cdtm-video-recover-1004`,
  `cdtm-warranty-recover-1004`, `cdtm-p0-recover2-1004`, and
  `cdtm-review-signals-recover-1004`. No production deployment was performed.
- Full repository pytest: 9,396 passed, 13 skipped, 102 deselected, 52 failed
  (30m35s). Failures are in legacy queue/start/router/transport assumptions,
  queue transition/task-migration tests, knowledge-map completeness, and work
  UI tests; no lifecycle-focused test failed. These project-wide failures were
  not investigated as part of this lifecycle fix and should be triaged separately.
- Worktree is on `main` based on `36468c3`; implementation and context changes
  are currently uncommitted. Runtime YAML change was comments-only; no lifecycle
  values were changed. No CDTM session was resumed, sent new work, or closed.

Known follow-up: reconcile obsolete queue-focused tests and refresh the indexed
knowledge map in a separate task. Agent tasks with no completion evidence now
stay open for manual review rather than being lifecycle-closed.

## Verified current state — 2026-09-28

Terminal MCP durable queue submission is retired for normal coding work.

### Operational workflow
- Normal coding dispatch is direct: `create_session` -> `send` / `send_wait`.
- Do not use `terminal_turn(action="start")`, `enqueue_task`, `route_start`, `agent_start`, `project_start`, aliases such as `run` / `dispatch` / `enqueue`, or `send(long_task=true)`.
- Queue/task history and cleanup remain available so historical or already-running tasks can be inspected/cancelled safely.
- Finished task sessions/worktrees/branches should be cleaned up after verification and merge.

### Queue disable implementation
- `terminal_mcp/queue_policy.py` is the shared fail-closed policy.
- Queue-producing compact actions are blocked in `terminal_mcp/compact_tools.py`.
- Native MCP submit/route/manual-dispatch entrypoints are guarded in `terminal_mcp/mcp_app.py`.
- Default failure code: `QUEUE_DISABLED_USE_DIRECT_SESSION`.
- Only a server operator can deliberately re-enable legacy submission with `TERMINAL_MCP_ENABLE_QUEUE=1`; client arguments cannot enable it.
- Queue DB/schema/engine are intentionally retained for historical tasks and compatibility tests.

### Documentation
- `terminal_mcp/orchestration_policy.py` policy version is 1.2.0 and directs clients to direct session send.
- `docs/CHATGPT_ORCHESTRATION_POLICY.md` is regenerated from that source.
- `terminal_turn` help text now describes direct-session workflow and queue retirement.

### Verification
- Compact/direct/session + queue-policy suite: 138 passed.
- Post-main-sync compact/native/policy/queue suite: 215 passed, 8 deselected.
- Native fail-closed regression proves terminal_enqueue_task and terminal_route_start create no queued row when server opt-in is absent.
- Legacy queue engine tests opt in with `TERMINAL_MCP_ENABLE_QUEUE=1`; only inside tests.

### Live deployment/merge state
- Queue-disable implementation was merged to local `main` and pushed; Terminal MCP HTTP was restarted from `/home/dell/workspace/terminal-mcp`.
- `terminal-mcp-http.service` is active and its unit/environment does not set `TERMINAL_MCP_ENABLE_QUEUE`.
- Live mistaken `terminal_turn(action=start)` returns `QUEUE_DISABLED_USE_DIRECT_SESSION` with `next_action=create_session_then_send`.
- Queue DB row count stayed `21 -> 21` across that rejected live submission, proving no row was persisted.
- The last historical queue record (`memory-knowledge-complete-claude-0928`) became `QUEUED` after restart and was cancelled; active queue records are now `0`. The Memory session itself was not killed.
- Live direct flow was verified with a disposable shell: `create_session` followed by direct `send_wait` returned `DIRECT_OK`; the disposable session was then exited.
- The unrelated root worktree modification `.projectflow/knowledge/KNOWLEDGE_STATE.json` was intentionally left untouched.
- Temporary queue-disable branch/worktree/session are removed after this context update is merged; `main` is the canonical code line.

## Direct-session lifecycle hotfix — 2026-09-30

### Root cause
- IDLE/composer was the only completion signal for direct work: after every shell command or agent turn the classifier (correctly) reports IDLE, `send_wait`/`wait` MATCHED on it, and nothing on the server kept a long task going. "Turn ended" was read as "task done".
- Every `wait`/`send_wait` created a durable `wait_*` continuation (`run_journal.db`, project `terminal-wait`) that was only finalized by a resume observing MATCHED/FAILED. Clients that started a new wait instead of resuming left the old one PENDING for its 7-day TTL (expiry was checked lazily, never written). 521 were PENDING live (288 on `offlinepos-test-deploy-0930`), and `deletion_preflight` counted them as active runs -> `SESSION_HAS_ACTIVE_RUN` blocked delete.

### Fix (branch `fix/session-lifecycle-continuation-20260930`)
- `terminal_mcp/direct_task.py` (new): supervised direct task. `terminal_turn action=supervise target=<session> text=<goal>` (or `args.steps=[...]`) dispatches directly, then a server-side loop (`DirectTaskLoop`, 3s, started unconditionally in `server_http.py`; acts only on explicitly started tasks) re-dispatches after each settled IDLE: next step, else a bounded continuation prompt (agent mode; default 6, cap 30, `args.max_continuations`). Ends only on explicit `TMCP-DONE:<task_id>` / `TMCP-BLOCKED:<task_id> reason` marker line in the pane, `supervise_complete`, `supervise_cancel`, WAITING_INPUT (pauses; resumes when the prompt clears), send failures (3 -> BLOCKED), or the continuation limit (FAILED `CONTINUATION_LIMIT_REACHED`). Shell mode never sends "continue"; when steps run out it holds WAITING_INPUT `AWAITING_EXPLICIT_COMPLETION`. Steps may contain `{TMCP_TASK_ID}`, so a final shell step `printf 'TMCP-%s:%s\n' DONE {TMCP_TASK_ID}` self-completes.
- Instruction text never contains the contiguous marker, so an echoed prompt cannot complete its own task. Mode auto-detects agent (claude/codex in status reason) vs shell; override `args.mode`.
- State in its own DB `~/.local/state/terminal-mcp/direct_tasks.db` (prompts stored there, never in the content-free run journal). One active supervised task per target; `idempotency_key` dedupes start. All sends/status/tail go through CompactTerminalTools' guarded, bounded paths.
- `inspect`/`wait`/`send_wait`/`resume` responses on a target with an active supervised task carry `supervised_task` + `business_complete: false`.
- `run_journal.py`: new wait supersedes older PENDING waits on the same target (`SUPERSEDED`); `reap_stale_waits()` expires PENDING waits untouched for 15 min (TTL now 1h) — run by the loop every 60s and by deletion preflight; passive waits excluded from `active_for_session`/`active_session_index`; `cancel_waits_for_target()`.
- `session_deletion.py`: preflight reaps stale waits, blocks only on real work (queue task, non-wait run, active supervised task -> `SESSION_HAS_ACTIVE_SUPERVISED_TASK`), and on success cancels the session's PENDING waits (`references.cancelled_waits`).
- Queue stays retired; no queue rows are created. Dashboard delete routes (`dashboard.py`, `webauth_dashboard.py`) get the wait fix but do not yet check supervised tasks (they don't receive the supervisor) — follow-up.

### Verification
- `tests/test_direct_task_lifecycle.py` 13 passed (IDLE-not-DONE + resume until marker, echo safety, limit, WAITING_INPUT, BLOCKED, shell steps, send-failure cap, restart survival, wait supersede/reap, delete preflight with 300 orphan waits).
- Focused suites (compact tools/turn actions/delete safety/run journal/sidecar/orchestration policy): 298 passed.
- Pre-existing on `main` 677729b, unrelated: `test_server.py::test_server_registers_v1_and_binding_tools`, `test_transports.py::test_stdio_real_handshake_and_tools`, `::test_http_real_handshake_tools_and_security` (instructions-text assertion) fail identically without this change.

## Planned Paperclip control-plane integration — 2026-09-30

A task epic was added under `docs/paperclip-integration/` to migrate default durable project orchestration to Paperclip while preserving Terminal MCP as a first-class direct ChatGPT execution surface.

### Architectural decision

- Paperclip is the planned owner of durable project/issue lifecycle, default agent assignment, budget/governance, and default isolated coding workspaces.
- Terminal MCP remains independently and directly usable by ChatGPT for low-level execution, inspection, difficult diagnostics, recovery, remote nodes, browser verification, and explicit expert/manual sessions.
- The migration must not make Terminal MCP dependent on Paperclip availability.
- Direct `terminal_turn` access is a compatibility contract, not a temporary migration artifact.
- Legacy durable queue/dispatcher behavior remains retired by default and must not be reintroduced inside the Paperclip adapter.
- Capability retirement is gated: install replacement, prove end-to-end behavior, prove recovery, preserve direct compatibility, then disable only the overlapping orchestration capability.

### Planned task sequence

See `docs/paperclip-integration/TASK_INDEX.md` and `docs/paperclip-integration/README.md`.

The planned slices are TMPC-001 through TMPC-009: public surface cleanup, Paperclip bootstrap, direct ChatGPT contract, native agent pilot, Terminal MCP adapter, deterministic session lifecycle, workspace cutover, hardening/recovery, then final legacy-orchestration retirement.

No Paperclip runtime integration is claimed complete by this planning commit.

## Paperclip integration progress — 2026-09-30

TMPC-001 public orchestration cleanup is implemented on main. Direct ChatGPT -> Terminal MCP remains a first-class path. Normal clients no longer receive queue-first guidance, and the public MCP catalog suppresses retired queue submission/runner tools when the server operator has not opted the queue back in. The legacy implementation remains available only for controlled rollback/tests via `TERMINAL_MCP_ENABLE_QUEUE=1`. Focused contract suite: 175 passed. Next slice: TMPC-002 local Paperclip bootstrap.

## Paperclip TMPC-002 bootstrap — 2026-09-30

TMPC-002 is live on Dell Linux. Paperclip `2026.916.1` uses instance `default` and `paperclipai.service`, binds only to `127.0.0.1:3100`, and has a pilot company/project (`Terminal MCP Pilot` / `TMPC Integration Pilot`) pointing at this repository. Restart persistence was verified. Direct ChatGPT -> Terminal MCP execution was explicitly verified while Paperclip was stopped, so Paperclip is not a dependency of Terminal MCP. Host Codex and Claude prerequisites/auth state are present. Operational scripts and runbook live in `scripts/paperclip-bootstrap.sh`, `scripts/paperclip-health.sh`, `config/paperclip.env.example`, and `docs/operations/paperclip.md`. Next integration slice is TMPC-003 direct-compatibility contract, followed by TMPC-004 native agent pilot.

## Paperclip TMPC-003 direct contract — 2026-09-30

TMPC-003 establishes an explicit independence boundary between Paperclip and Terminal MCP. `terminal_mcp/direct_contract.py` is the machine-readable contract for direct actions/tools; `docs/operations/paperclip-routing.md` documents routing and break-glass recovery. Orchestration policy v1.3.0 says Paperclip is an optional separate layer for project/issue orchestration, while direct Terminal MCP remains first-class for inspection/debugging, remote-machine operations, browser verification, targeted commands, and recovery. The same direct-contract/policy suite passed 25/25 both with Paperclip active and with Paperclip stopped. Paperclip was restored healthy after the stopped-mode test. Next slice is TMPC-004 native Claude/Codex pilot through Paperclip.

## Native Claude pilot (Paperclip TER-2) — 2026-09-30

A native Claude agent driven by the Paperclip control plane ran end-to-end
against this repository and succeeded. Full record:
`docs/paperclip-integration/pilots/CLAUDE_PILOT.md`.

- Observed branch `main`, HEAD `8c4ff34` at pilot start; rebased onto `575afb9`
  after the concurrent TER-1 run pushed TMPC-002/TMPC-003 mid-pilot.
- Verification: `pytest -q tests/test_direct_contract.py tests/test_orchestration_policy.py`
  -> **25 passed** on the rebased tree. Before the rebase,
  `tests/test_direct_contract.py` did not exist (it arrived with `575afb9`), so the
  pilot had also run the nearest equivalents — `tests/test_orchestration_policy.py`,
  `tests/test_direct_task_lifecycle.py`, `tests/test_contract_handshake.py`
  -> 44 passed.
- Nothing was deployed; no service, config, or queue row was touched.

### Facts future agents must preserve

- Paperclip provisioned this run with `PAPERCLIP_WORKSPACE_STRATEGY=project_primary`,
  i.e. the **shared primary checkout** at `/home/dell/workspace/terminal-mcp`, held
  concurrently by another Paperclip run. It is *not* an isolated workspace: TER-1 and
  TER-2 ran in the same tree at the same time and collided on `PROJECT_CONTEXT.md`.
  Agents on this path must stage only files they authored, fetch before pushing, and
  rebase rather than force-push.
- Unfinished work: to get real isolation for Paperclip coding tasks, the project's
  repository config needs a worktree/clone workspace strategy. Tracked as a
  follow-up for TMPC-007 (workspace cutover).
- Bare `python` and `timeout` are not on the Paperclip agent shell's PATH; use
  `.venv/bin/python`.
- `tests/conftest.py` repoints `XDG_STATE_HOME` at a temp dir in `pytest_configure`,
  so running the suite no longer migrates live `~/.local/state/terminal-mcp/*.db`.
- The unrelated dirty entries `.projectflow/knowledge/KNOWLEDGE_STATE.json` and
  untracked `.claude/` were deliberately left uncommitted, as before.
## Paperclip TMPC-004 native-agent gate — 2026-10-01

TMPC-004 is accepted after isolated reruns. Paperclip native Codex (TER-3/run aee5ef6f..., commit f0227dc) and Claude (TER-4/run afb108c9..., commit 5c55759) each completed on a dedicated git worktree based on origin/main, passed 25/25 focused tests, updated PROJECT_CONTEXT.md, and committed without pushing/merging/deploying. Root cause of the earlier shared-checkout pilots was instance-level enableIsolatedWorkspaces=false; it is now true while enableIsolatedWorkspacesByDefault remains false, so only projects with explicit isolation policy change behavior. Assignment already auto-wakes agents; do not also invoke heartbeat manually or duplicate runs can occur. Paperclip may now be treated as the default route for durable local Claude/Codex project work, but direct ChatGPT -> Terminal MCP remains first-class and independent. Next integration slice is TMPC-005 external Terminal MCP adapter.


## Agent-session lifecycle cleanup — 2026-10-02

### Root causes
- Nothing ever closed a finished **agent** pane: the shell reaper (`core._idle_reap_candidates`, external `~/.local/bin/session_guard.py` timer) only closes detached panes at a plain shell prompt, so merged/handed-off claude/codex sessions stayed resident for days (Dell: 22/31 GB RAM, 16/24 GB swap).
- Delete confirmation mismatch: `terminal_turn(action=delete_session)` help never mentioned `args={"confirm": true}` and the legacy `terminal_delete_session` sidecar translation dropped `confirm`, so most compact deletes hit `CONFIRMATION_REQUIRED` (audit shows repeated refusals). Internal callers were also broken: `_reclaim_idle_sessions` (capacity reaper) and `stale_sessions.cleanup_session` called delete without `confirm` and could never succeed.

### Fix
- `terminal_mcp/session_reconciler.py` (new): `classify()` + `SessionReconciler` + `SessionReconcileLoop`. Closes only `COMPLETED_CLEAN` (detached, IDLE at composer per `status.classify_status`, idle >= `idle_hours`, no active queue task/supervised task/run/lease, clean tree, HEAD contained in origin/HEAD|origin/main|origin/master|main|master, linked worktree — primary checkout only with `close_clean_primary_checkouts`) and `ORPHAN_WORKTREE_MISSING` (cwd proven absent). Preserved with reason: PROTECTED, ATTACHED, SERVICE (any non-agent command: pnpm, cloudflared, ssh…), SHELL, ACTIVE_TASK, AGENT_RECENT, AGENT_NOT_IDLE, UNKNOWN_CWD, NO_REPO, DIRTY_WORKTREE, NO_BASE_REF, UNMERGED_BRANCH, IDLE_PRIMARY_CHECKOUT. Each close re-classifies fresh, runs `deletion_preflight`, saves scrollback to `~/tmux-reaped/`, deletes via `terminal_delete_session(confirm=True, requested_by="session-reconciler")`, unwatches supervisor, audits `reconcile_agent_session`. Idempotent; bounded by `max_closes_per_run`.
- Pane state, not tmux `activity_epoch`, is the real guard: Ink agent CLIs can show a 15h-old activity stamp while actively "Working".
- Config: `session_lifecycle.agent_cleanup` (`AgentCleanupConfig` in `config.py`; default disabled + dry_run). Loop started in `server_http.py` only when enabled.
- Inspection/actions: MCP tools `terminal_session_lifecycle(session=None)` (read-only classification) and `terminal_session_reconcile(dry_run=True, confirm=False)` (real pass needs `dry_run=false` + `confirm=true`); compact `terminal_turn` actions `session_lifecycle` (target -> session) and `session_reconcile` (args `dry_run`, `confirm`).
- Confirmation: help documents `args={"confirm": true}`; `CONFIRMATION_REQUIRED` now returns `next_action`; sidecar maps legacy `confirm` -> `args.confirm`; capacity reaper and `stale_sessions.cleanup_session` pass `confirm=True`. Confirmation never bypasses attached/lease/recovery/protected/active-work blockers.

### Verification
- `tests/test_session_lifecycle_reconciler.py` (18): clean completion closed, dirty/unmerged preserved, active/protected/attached/service/shell/recent/thinking preserved, orphan closed, primary-checkout opt-in, non-repo, dry run, idempotency, preflight refusal, per-run cap, config parsing, confirmation paths (core hint, reaper, sidecar, compact routing).
- Related suites (sidecar, direct contract, policy, direct task, session lifecycle/delete safety, compact, server, transports, observer, capacity, stale cleanup): all pass except 3 pre-existing failures identical on unmodified main 4a998d0 (`test_transports.py` x2 instructions text, `test_observer.py::test_observer_exposes_no_tool_that_can_change_anything` terminal_enqueue_task).

### Deployment + live verification (Dell, 2026-10-02)
- Commit `e3ab229` fast-forwarded to `main` and pushed. `terminal-mcp-http.service` restarted (KillMode=process; tmux server is NOT in its cgroup — it lives in `terminal-node-agent.service`'s cgroup, so the node agent was deliberately NOT restarted). `/version` = `e3ab229…`, `/health/ready` ready, tunnels + node agent active, all 15 sessions kept their created timestamps.
- Effective config is `~/.config/terminal-mcp/runtime-config.yaml` (systemd drop-in overrides repo `config.yaml`); backup `runtime-config.yaml.bak-20261002-lifecycle`. Added `session_lifecycle.agent_cleanup: {enabled: true, dry_run: false, idle_hours: 2, interval_seconds: 900, max_closes_per_run: 10, agent_commands: [claude, codex], close_clean_primary_checkouts: false}`. Journal: `agent session reconciler started (dry_run=False, idle_hours=2.0, interval=900.0s)`.
- Live MCP (`127.0.0.1:8766/mcp`): disposable `tmcp-confirm-verify2-1002` — unconfirmed delete -> `CONFIRMATION_REQUIRED` + `next_action`; attached + `args.confirm=true` -> `SESSION_ATTACHED`; detached + confirm -> `deleted: true`; repeat -> `already_gone`. `session_reconcile` without confirm -> `CONFIRMATION_REQUIRED`.
- Live dry run classified 15 sessions; only `nf68-refresh-0930` and `nf73-refresh-0930` (novafactory linked worktrees, clean, branch contained in origin/main) were `COMPLETED_CLEAN`. Real pass closed exactly those two (audit `reconcile_agent_session` actor `session-reconciler`; scrollback `~/tmux-reaped/2026-10-02T09380{4,5}-nf*-refresh-0930.log`); immediate re-run closed nothing. Their worktrees were left in place (novafactory project, not ours).
- Resources: sessions 15 -> 13; RAM used 22423 -> 21664 MB (available 8757 -> 9516 MB); swap used 15776 -> 15736 MB (the two claude trees were ~233 + ~207 MB RSS).

### Open follow-ups
- HP controller (`hp-net`, `/home/kimex/workspace/terminal-mcp`) still runs `f40e6a2`, 15 commits behind main (also missing queue retirement / direct-task lifecycle / Paperclip contract). Not deployed here: its tmux server is inside `terminal-mcp-http.service`'s cgroup (KillMode=process) with live sessions; needs a deliberate deploy decision. agent_cleanup defaults off there.
- Dell node agent process still runs pre-`e3ab229` code (only affects the `next_action` hint on node-agent-routed deletes); restart only when tmux cgroup placement is handled.
- Preserved-but-idle sessions worth a human look: `nf21-run-0930`, `nf32-run-0930`, `nf52-run-0930`, `offlinepos-disabled-controls-finish-1001` (IDLE_PRIMARY_CHECKOUT, clean/merged), `memory-knowledge-complete-claude-0928` (DIRTY_WORKTREE), `social-commerce-p0-1001` (NO_REPO). Set `close_clean_primary_checkouts: true` only if primary-checkout agents should also auto-close.
- Dashboard delete routes still don't check supervised tasks (from 2026-09-30).

## Hard lifecycle rule: RECOVERY_REQUIRED -> CLEANUP_ELIGIBLE — 2026-10-02 (`d847baa`)

### Rule (code-enforced, not an operational note)
No agent session may be retained indefinitely. `terminal_mcp/session_reconciler.py` layers a persisted lifecycle state machine over the existing `classify()`:
- `CONTROLLED`: PROTECTED, ATTACHED, SHELL (shell reaper governs), ACTIVE_TASK (queue task / supervised task / active run / lease-recovery), AGENT_RECENT (< `idle_hours`), AGENT_RUNNING (agent footer shows a turn in flight), REQUIRED_SERVICE (declared in `required_services` AND verified healthy: pane alive + optional `health_url` < 500), SERVICE_RECENT.
- `RECOVERY_REQUIRED`: uncontrolled/unbound/uninspectable/UNKNOWN — idle agent with no owner and unprovable completion (DIRTY_WORKTREE, UNMERGED_BRANCH, NO_REPO, NO_BASE_REF, UNKNOWN_CWD, AGENT_NOT_IDLE incl. UNKNOWN/WAITING_INPUT, IDLE_PRIMARY_CHECKOUT) or a service pane not verified-healthy-and-required (SERVICE). Each real pass: re-probe the pane (deeper capture when UNKNOWN), re-check ownership, checkpoint unique git work. Regained control (owner appears, attach, activity, pane output hash changes, becomes provably complete) -> CONTROLLED with `recovered_at`, timer reset.
- `CLEANUP_ELIGIBLE`: grace (`recovery_grace_minutes`, default 30, range 5..1440) expired without regained control, or provably complete (COMPLETED_CLEAN / ORPHAN_WORKTREE_MISSING, immediate as before). Closed on the next real pass via the guarded `terminal_delete_session(confirm=True)` after fresh re-classification, checkpoint, preflight and scrollback capture -> `CLOSED`.
- `BLOCKED` (fail closed): checkpoint of dirty/unmerged work failed (retried every pass; closes once it succeeds) or an interactive editor is open (EDITOR_OPEN).
- `GONE`: vanished on its own. CLOSED/GONE rows pruned after 14 days.
- Worst-case lifetime of an abandoned session = `idle_hours` + grace + one interval.

### Checkpoint (preserve unique work)
`checkpoint_git()`: temp `GIT_INDEX_FILE` (read-tree HEAD, `add -u`, add untracked files outside `REGENERABLE_DIRS` like .venv/node_modules/dist/caches) -> `commit-tree` on HEAD -> `refs/terminal-mcp/checkpoints/<session>/<stamp>` + `<scrollback_dir>/checkpoints/<stamp>-<session>.patch`; worktree and real index untouched; verified by rev-parse. Clean-but-unmerged: same ref pinned at HEAD. Only-regenerable dirt -> `kind: none` (no unique work). Untracked > `checkpoint_max_untracked_mb` (200) -> BLOCKED. Reused when content unchanged. Needs git >= 2.26 (`--pathspec-from-file`).

### State/exposure
- Store: `~/.local/state/terminal-mcp/session_lifecycle.db` (`LifecycleStore`, override `TERMINAL_MCP_SESSION_LIFECYCLE_DB`), keyed by session name + tmux identity (`session_id@created_epoch`) so a reused name starts fresh; timers survive restarts. Created lazily (import-time builds don't create it).
- `terminal_session_lifecycle` / compact `session_lifecycle`: per-row `lifecycle_state`, `action` (close/recover/preserve), `lifecycle` {state, reason, classification, first_uncontrolled_at, grace_expires_at, last_observed_at, recovery_attempts, last_recovery_at, recovered_at, closed_at, checkpoint}; top-level `lifecycle_states`, `close_candidates`, `recovery_required`, `blocked`. Read-only (no store writes).
- `terminal_session_reconcile` runs record observations/timers even in dry run (no checkpoints/closes). Real pass still needs `dry_run=false` + `confirm=true`.
- `terminal_list_sessions` (local-node rows) and compact `inspect` rows carry `lifecycle`.
- Config (`AgentCleanupConfig`): new `recovery_grace_minutes`, `checkpoint_dirty_work`, `checkpoint_max_untracked_mb`, `required_services` (pattern string or `{session, health_url}`; `RequiredServiceConfig`). Example in `config.example.yaml`.
- `classify_status` is now called with the reconciler clock (`now=`).

### Tests
`tests/test_session_lifecycle_reconciler.py` 31 passed: uncontrolled->recover->keep, pane-output reset, grace expiry->cleanup (NO_REPO + UNKNOWN pane), dirty->checkpoint->cleanup (worktree/index untouched, untracked captured, patch written, checkpoint reused), unmerged pinned->cleanup, checkpoint failure->BLOCKED->retry closes, regenerable-only dirt, active task exemption, required service exempt only while healthy, recent service/editor, repeated cleanup idempotency + name reuse, restart persistence, read-only inspect/dry run, compact inspect annotation, config validation. Related suites: 421 passed, 3 failed = the same pre-existing failures on main (`test_transports.py` x2, `test_observer.py::test_observer_exposes_no_tool_that_can_change_anything`).

### Deployment (Dell, 2026-10-02 11:01)
- `d847baa` fast-forwarded to `main` and pushed; `terminal-mcp-http` restarted (tmux verified in `terminal-node-agent.service` cgroup, KillMode=process). `/version` = d847baa, `/health/ready` ready, tunnels + node agent active, every session kept its created timestamp. Journal: reconciler started (dry_run=False, idle_hours=2, interval=900s).
- `~/.config/terminal-mcp/runtime-config.yaml` (backup `runtime-config.yaml.bak-20261002-recovery`): `recovery_grace_minutes: 30`, `checkpoint_dirty_work: true`, `checkpoint_max_untracked_mb: 200`, `required_services`: `novafactory-live-0930` (health_url `http://127.0.0.1:8100/`, verified 200) and `novafactory-named-tunnel2-0929` (cloudflared up 2.5 days). Remove them when that preview is no longer needed.
- Pre-deploy read-only preview of live sessions under the rule: RECOVERY_REQUIRED would be `chrome-audit-cleanup-1001` (codex UNKNOWN pane, cwd ~, 26h idle), `facebook-policyfix-check-1632` (ssh stuck at an interactive provider picker, 18h), `memory-knowledge-complete-claude-0928` (DIRTY only by untracked `.venv` -> no unique work), `nf21/nf32/nf52-run-0930`, `offlinepos-disabled-controls-finish-1001` (IDLE_PRIMARY_CHECKOUT), `social-commerce-p0-1001` (NO_REPO, cwd ~/workspace). CONTROLLED: `cdtm-shopee-api-audit-1001` (now RUNNING), the two novafactory services, the shell, the lifecycle-fix session.
- A manual confirmed real pass via MCP was denied by the agent permission classifier and NOT performed. Reconciliation of existing sessions is therefore left to the deployed loop: first pass ~11:17 starts timers (+ checkpoints), closes follow at the first pass after the 30-min grace (~11:47-12:02). NOT yet verified live — next agent: check `terminal_session_lifecycle`, `~/tmux-reaped/`, audit `reconcile_agent_session`, and `git for-each-ref refs/terminal-mcp` in affected repos.

### Open follow-ups
- Pre-existing, unrelated: fleet projector errors `node:node:local is owned by 'dell-linux', not 'local'` (~400/day in the journal since at least 00:02 today).
- HP controller still not deployed (see previous section); remote node agents not redeployed.
- Dashboard delete routes still don't check supervised tasks.


## Live Session Monitor (`/dashboard/live`) — 2026-10-02 (branch `feat/live-session-monitor-1002`, not merged/deployed)

### What / why
Direct dispatch (`create_session` -> `send`/`send_wait`) leaves no queue row, so no task board could show what ChatGPT is running. New top-level page **Đang chạy / Live Sessions** shows every session fleet-wide, active first, auto-refreshing every 2s without reload.

### Files
- `terminal_mcp/live_sessions.py` (new): `LiveSessionMonitor.snapshot(expand=(), include_previews=True)`. Read-only aggregation over existing sources only (no new DB): `controller.terminal_list_sessions` + per-session `controller.terminal_status` (remote rows called as `node/session`), Terminal Wall's `OutputChangeTracker`/`derive_state`, `AuditStore.latest_input_index` (direct sends + creations, local node only), `QueueStore.live_task_rows`, `server.direct_task_supervisor.store.active()` (read lazily), `RunJournalStore.active_session_index`, git via status `resource.git` or `session_resource.probe_git_state(cwd)` (local only, 10s cache). 1.5s TTL cache shared by all tabs; one tracker per monitor (`server.live_session_monitor`, shared by `/dashboard` and `/app`).
- State rules (`live_state`): WAITING/OFFLINE from wall rules; raw RUNNING from a non-shell foreground command/agent footer = RUNNING; a shell prompt/agent composer back and output still >= `SETTLE_SECONDS` (4s) = IDLE (so finished work leaves RUNNING within seconds, not the wall's 90s); witnessed output change <= 90s = RUNNING; delivered input <= `INPUT_ACTIVE_SECONDS` (45s) with no finished evidence = RUNNING (`activity_source=direct_input`). Open supervised/queue task keeps a row business-active. NEW = created <= 10 min ago or seen transitioning into activity (first build adopts existing activity as baseline). `completion` from a finished task, or from an observed active->inactive transition (last non-blank tail line).
- Per-row isolation: status exceptions -> that row OFFLINE with `error`; listing failure / audit / queue / direct-task / run-journal failures -> `source_errors`, never 5xx. Unreachable nodes -> `unreachable_nodes` banner. Unreadable sessions -> RESTRICTED without any pane read.
- Tail: the 20 lines `terminal_status` already carries; `?expand=node/session,...` (max 6) adds a 120-line `terminal_tail` for expanded cards only.
- `terminal_mcp/live_sessions_page.py` (new): `LIVE_SESSIONS_HTML`; filters Đang chạy/Gần đây/Idle/Tất cả + search + node select; repaints a card only when `change_token` changes; textContent only; mobile + 1366px grid.
- Routes: `dashboard.py` `/dashboard/live`, `/dashboard/api/live-sessions` (`_read_guard`; send preview only for operator/owner role — `text_preview` is SENSITIVE_METADATA). `webauth_dashboard.py` `/app/live`, `/app/api/live-sessions` (session cookie; same monitor). Nav: `dashboard_nav.py` primary item `live` and `app-live`.
- Store helpers (read-only): `AuditStore.latest_input_index(since)`, `QueueStore.live_task_rows(since)` (single bounded query; avoids `list_all_lanes` N+1 + `_ensure_lane` writes).

### Known limits
- Direct-send preview/last-input time exists only for sessions on the controller's own node (remote nodes audit their own sends); remote rows still go active from pane evidence.
- Observed while setting up a manual harness (abandoned, not a production path): `build_default_controller` with the host runtime config reported node `local` offline, so wall and live lists were empty there. Production `server_http` builds its own ControllerService; verify during the live canary.

### Verification
- `pytest tests/test_live_sessions.py` -> 17 passed (direct send without task, previews withheld, new session appears + sorts first, RUNNING -> IDLE with completion, queue + supervised task mapping, failing status/listing/sources isolation, restricted, expand, TTL cache, `/dashboard/live` + API, `/app/live` login/rewrite, CF Access 403).
- `pytest tests/test_global_nav.py tests/test_webauth_dashboard.py tests/test_terminal_wall.py` -> 482 passed (includes route coverage for the new page).
- No live/production canary yet: next step is merge + restart `terminal-mcp-http` and run the acceptance (open `/dashboard/live`, create session + direct send a multi-step command, watch it appear/RUN/IDLE without reload, queue disabled).

## Login origin hotfix — 2026-10-02
- Fixed password-login POST 403 behind : Cloudflare Tunnel public Origin must be present in  because the origin service may see a local Host.
- Production runtime config now allows  and ; wrong-credential probe changed from 403 (Origin rejected) to 401 (auth reached), confirming the CSRF gate is no longer blocking login.
-  password was reset via ; existing web sessions were invalidated.
- Targeted  + dashboard allowed-origins config test passed (exit 0).

## Login Fetch Metadata fallback — 2026-10-02
- Browser login attempts at 15:12–15:13 still returned 403 even after public origins were configured, proving Origin/Referer can be absent through this browser+tunnel path.
- Webauth CSRF guard now accepts missing Origin/Referer only when browser Fetch Metadata reports ; missing headers without that signal and cross-site requests remain blocked.
-  covers same-origin fallback and cross-site rejection; full file passes.

## Login CSRF double-submit token — 2026-10-02 (branch `hotfix/login-csrf-token-1002`, not merged/deployed)
- Why: public HTTPS `requests` login worked (POST /login -> 303, GET /app/live -> 200), but a real browser still got 403 on POST /login before credentials were checked. Its browser/tunnel path drops Origin, Referer and Sec-Fetch-Site together, so header-only CSRF cannot be relied on for login.
- `terminal_mcp/webauth_dashboard.py`: every rendered login form (GET /login, plus the 401/403/429 re-renders) mints `secrets.token_urlsafe(32)`. The token goes into hidden field `csrf_token` and into cookie `__Host-terminal_mcp_login_csrf` (Secure, HttpOnly, SameSite=Strict, Path=/, no Domain, 2h max-age). The `__Host-` prefix blocks cookie tossing from a subdomain, and it requires Path=/, which is why the cookie is not scoped to /login.
- POST /login parses the form first. It accepts when cookie == field (`secrets.compare_digest`) **or** the existing `_origin_allowed` rule passes (same-origin Origin/Referer, allowed origins, or `Sec-Fetch-Site: same-origin`). Otherwise it returns 403 with a fresh token. A matching pair is deliberately enough even when cross-site headers are present: a cross-site page can't read the token, and the browser won't attach a Strict cookie to a cross-site request. A successful login deletes the CSRF cookie.
- `_mutation_guard` and `_origin_allowed` are unchanged. /app mutations still need Origin, and the login token is never accepted for them (a test covers this).
- Tests: 8 new tests in `tests/test_webauth_dashboard.py`. Full file: 42 passed. Related suites (webauth, live_sessions, global_nav, notes_auth, output_redaction, observer, bootstrap ingress/setup) ran 273 passed, 1 failed. The failure is `test_observer.py::test_observer_exposes_no_tool_that_can_change_anything` (`terminal_enqueue_task` is missing from the full tool set). It fails the same way on base `f3f82a4`, so it predates this change and is unrelated. Run the tests with `/home/dell/workspace/terminal-mcp/.venv/bin/python -m pytest` because system python lacks starlette.
- Next: merge, deploy, then have the real user reload /login (the old cached form has no token and still depends on the header fallback) and confirm POST /login -> 303.

## Session current-task label ("Task hiện tại") — 2026-10-02 (branch `feat/session-task-label-1002`, not merged/deployed)

### What / why
`/dashboard/live` and `/app/live` showed only the last raw send preview, which after a "y"/"continue" no longer described the work, and a session re-used for a new task kept showing stale info. Every session now carries a persisted **current task label** shown prominently under its name.

### Storage (existing audit DB, no new service/DB)
- `audit.db` migration 5: table `session_task_labels(node_id, session, summary, source, task_id, request_key, updated_at)`, PK `(node_id, session)`, replaced in place. `AuditStore.set_task_label/get_task_label/delete_task_label/task_label_index`.
- Local sessions are keyed by `controller.local_node_id`; `node/session` targets by that node. The monitor also tries `local`/`""` aliases for local rows.

### Label rule (`terminal_mcp/task_labels.py`, `TaskLabeler`) — preserve
- Explicit `title` (or `metadata.task_summary`/`metadata.title`) on send / send_wait / supervise / create_session / enqueue / start always replaces the label (`source=title`).
- `create_session` with `initial_prompt` uses the prompt summary (`initial_prompt`). Without one, it **clears** any label a same-named earlier session left, so the UI shows "Chưa gắn task".
- Durable enqueue/start uses the title, else the prompt summary (`durable_task`, with `task_id`/`request_key`). `supervise` does the same (`supervised`, with `task_id`).
- An untitled send/send_wait **never replaces** an existing label. It may set the first label of an unlabeled session, but only when the text is substantial new work: not a continuation, at least 6 words and at least 40 chars after summarizing (`prompt_fallback`). Continuations include y/yes/continue/tiếp tục/approve/ok go ahead, and anything of 3 words or fewer and 24 chars or fewer.
- Labels are written only after acceptance (SUBMIT_CONFIRMED / task_id / created). Every label write is best-effort and can never fail the real action.
- IDLE never clears a label. `delete_session` (native + compact) deletes the row. The monitor ignores a label older than the session's creation by more than 5s (an orphan from a session deleted outside MCP).
- Summarizer (deterministic, no LLM): redact → strip fences/headings/bullets/emphasis/links → first meaningful line (skip a bare "# Task"/"Goal:" label) → first sentence if ≥12 chars → cap 140 chars on a word boundary with "…".

### Wiring
- `compact_tools.py`: `task_labels` attribute. send/send_wait label after confirmation (send_wait labels **before** the wait so the monitor updates while the turn runs). supervise labels. create_session with a title overrides the prompt summary. Responses gain an additive `current_task`, and `send_task` results gain `node_id`.
- `mcp_app.py`: builds `TaskLabeler(terminal.audit)`. Hooks are in `terminal_create_session`, `terminal_enqueue_task` (which covers compact start/enqueue/long_task, still queue-gated) and `terminal_delete_session`. Exposes `server.task_labels` / `server.compact_tools`. The `terminal_turn` docstring and action schema help tell callers to pass `title="<short summary>"` and omit it for continuations.
- `orchestration_policy.py` → v1.4.0 adds the TASK LABEL rule (and a critical invariant). `docs/CHATGPT_ORCHESTRATION_POLICY.md` was regenerated.
- `live_sessions.py`: each entry has `current_task {summary, summary_withheld, updated_at, source, task_id, request_key, origin: label|task}`. Fallback is the mapped supervised/queue/run task, else `null`. Prompt-derived summaries (and supervised-task titles) are withheld when `include_previews=False` (dashboard viewer role); `title`-sourced ones are always shown. Label read failures go to `source_errors`. `change_token` includes summary + updated_at.
- `live_sessions_page.py`: a "TASK HIỆN TẠI" block under the name row: 2-line clamp, age refreshed every poll, Vietnamese source + state, "Chưa gắn task" when empty. When the label changes between polls the block flashes amber with a "TASK MỚI" badge for about 4-6s. Search also matches the label.

### Verification
- `tests/test_session_task_label.py`: 28 passed (summarizer/continuation units, explicit title persist/replace, continuation does not replace, untitled fallback only on an unlabeled session, failed send, send_wait direct path, metadata alias, remote node key, store failure isolation, compact create title, supervise, native create initial_prompt + empty create clears + failed create, queue-opt-in enqueue, queue-disabled no label, help text, live payload/IDLE keeps label/change_token, durable fallback, label beats task, orphan ignored, preview withholding, remote + OFFLINE rows, source failure, old audit without support, page UI, migration idempotency).
- Related suites (live_sessions, compact tools/turn actions, orchestration policy, direct contract/task, schema, server, transports, observer, global nav, webauth, lifecycle reconciler, audit, sidecar, delete safety): 498 passed, 3 failed. The 3 failures are the known pre-existing ones (`test_transports.py` x2, `test_observer.py::test_observer_exposes_no_tool_that_can_change_anything`), and they fail identically on base `9385a17`.
- Dashboard/sidecar/contract suites: 928 passed. `test_dashboard.py::test_dashboard_mobile_batch_no_unexpected_route_changes` also failed on base because its route allowlist lacked the live-monitor routes from 21a5874. Fixed in the follow-up commit by adding `/dashboard/live` + `/dashboard/api/live-sessions`.
- Final focused run (`test_session_task_label.py`, `test_live_sessions.py`, the route-allowlist test, `test_global_nav.py`, `test_webauth_dashboard.py`, `test_orchestration_policy.py`, `test_compact_tools.py`): **169 passed, 0 failed**. `test_dashboard_nodes.py::test_nodes_list_shows_local_node_online_after_a_get` is a host-load flake (`capacity_status` busy at load ~20). The file passed 30/30 on this branch twice at lower load.
- Not deployed and no live canary. Next: merge, restart `terminal-mcp-http`, then from a fresh ChatGPT chat `create_session` + `send_wait(title=...)` and watch the card relabel within about 2s. A follow-up send of "continue" must leave the label unchanged.

### Known limits / follow-ups
- Remote node-agents don't derive labels themselves. The controller that routes the send writes its central copy (keyed by the node it returned) and, since 2026-10-03, mirrors it to the owning node (see "Node-local task label mirror" below). Sends issued directly on a remote node's own MCP are labeled only by that node's own controller.
- Native `terminal_send_text` / dashboard sends have no `title` parameter. Only `terminal_turn` send/send_wait/supervise/create and native create/enqueue label.

## Session task label compatibility hotfix — 2026-10-03
- Production canary on 7084d54 showed intermittent loss of a new task label when callers supplied only title: task 1 persisted, task 2 could execute without updating session_task_labels. Persistence/upsert itself is correct.
- Sending the same summary in both title and metadata.task_summary updated labels reliably on back-to-back calls; an untitled continue preserved the last label.
- Contract/tool guidance now requires both fields for assignment/change and neither for continuations. metadata.task_summary remains a first-class alias, providing compatibility with cached clients that may omit/drop title.
- Regression coverage verifies metadata-only replacement and continuation preservation. Focused suite: 46 passed (tests/test_session_task_label.py tests/test_live_sessions.py).

## Node-local task label mirror — 2026-10-03 (branch `hotfix/session-task-node-sync-1003`, not merged/deployed)

### Why (production evidence)
- Dell runs its own controller + web UI (`node_id` "local", https://terminal-login.mesflow.net/app/live) AND `terminal-node-agent --node-id dell-linux --controller-url http://100.67.53.117:8766` registered with the HP controller.
- ChatGPT work assigned through the HP controller wrote `session_task_labels` only into HP's AuditStore. Dell's `/app/live` reads Dell's AuditStore, so it never showed the label. A controller-local row is not enough. The label must also live on the node that owns the tmux session.

### Data flow (preserve)
- `TaskLabeler._write` / `clear` (task_labels.py) is the single choke point. It writes the central row as before and then calls `node_sync.terminal_set_task_label(target, summary=, source=, task_id=, request_key=)` / `terminal_clear_task_label(target)`. `node_sync` is the Controller, injected in `mcp_app.py`. Every labeling path inherits the mirror: compact send/send_wait/supervise/create(title), native create_session (initial_prompt or the clear on an empty create), enqueue/start, delete. Continuations never write, so they never sync.
- Target: `node/session` when the node is known (send/create results carry the resolved `node_id`), else the bare name, which the controller resolves fleet-wide via `resolve_session`.
- `Controller.terminal_set_task_label/terminal_clear_task_label` -> `_route` -> `NodeClient.set_task_label/clear_task_label`, with a 3s timeout (`TASK_LABEL_SYNC_TIMEOUT_SECONDS`). It never raises. Offline node, old agent (404), or a client without the method all come back as `{"error": ...}`, and the labeler ignores the result. The central row is written first and is never replaced.
- `RemoteNodeClient` -> node-agent `POST|DELETE /v1/sessions/{name}/task-label` (bearer auth + throttle like every route). Body is `summary/source/task_id/request_key` only. `validate_label_payload` checks the session name, raw summary <= 2000 chars re-normalized to <= 140 and redacted, source must be a known source, and ids <= 200 chars. Extra fields are ignored. Validation errors come back as 200 `{"error": ...}` like other agent app errors. Non-object JSON gets a 400.
- `LocalNodeClient` writes directly to `TerminalService.audit`.
- Node copies are keyed `node_id="local"` (`NODE_LOCAL_LABEL_ID`). Every LiveSessionMonitor already folds "local" into its own local sessions whatever its canonical `local_node_id` is. The configured fleet id (e.g. `dell-linux`) is deliberately NOT written as a second row: it adds nothing a local monitor reads and would be one more row that can go stale.
- `LiveSessionMonitor._current_task`: for a local session it now picks the NEWEST of the exact row and the `local`/canonical aliases (before, the exact row won). So a fresh mirror from another controller is never shadowed by an older own-controller row. On HP (`hp-linux`), a local session routed through HP gets both `(hp-linux, s)` and `(local, s)` rows with the same content, and the UI shows one label.
- Node-agent `DELETE /v1/sessions/{name}` and `POST .../kill` clear the node-local label after a successful result, best-effort. Orphans are already ignored by the monitor's label-older-than-session rule.
- No new service, DB, or migration.

### Deploy notes
- Remote agents running an older build answer 404 on the new route. That is swallowed, so the mirror only starts working on a node once its node-agent is redeployed. Dell needs BOTH `terminal-mcp-http` (controller/UI monitor change) and the `dell-linux` node-agent restarted. HP's controller needs the new `node_client`/`controller` code to start sending.

### Verification (2026-10-03)
- `tests/test_session_task_label_node_sync.py` (new) -> 31 passed. Covers remote titled send (central `dell-linux` row + node `local` row via a real in-process node agent, 3s timeout), qualified target, local send, replacement on the node, continuation with no sync, NodeClientError/RuntimeError/offline/404 swallowed with the send still SUBMIT_CONFIRMED, compact and native create sync, supervise with bare-target resolution, clear mirror, endpoint auth/validation/replace/redaction/extra-field ignore, delete+kill clearing, monitor on the node store with ui id `local` and a canonical id, and newest-row-wins.
- `tests/test_session_task_label.py tests/test_live_sessions.py` -> 46 passed (unchanged).
- `test_node_agent.py test_node_client_permissions.py test_controller.py test_compact_tools.py test_compact_turn_actions.py test_compact_delete_confirmation.py test_mcp_app_wiring.py test_observer.py test_webauth_dashboard.py` -> 299 passed, 1 failed: `test_observer.py::test_observer_exposes_no_tool_that_can_change_anything`, which fails identically on base d0560a0 (pre-existing, unrelated).
- Next: merge, redeploy the HP controller + Dell `terminal-mcp-http` + the `dell-linux` (and other) node-agents, then assign a titled task via HP to a Dell session and confirm Dell `/app/live` shows it.

## 2026-10-05 — Session ownership / resurrection hotfix deployed

### Root cause
- `resolve_session` could lose a session's routing after the short in-memory location cache expired when a node heartbeat/list probe was transiently unavailable. The session runtime could still exist, but later `inspect/send/delete` calls returned `SESSION_LOCATION_UNKNOWN`.
- Session existence/ownership was being inferred from multiple partially independent sources (live node listing, cache, registry/fleet state). An incomplete probe could therefore erase routing knowledge even though there was prior positive ownership evidence.
- Deleted/missing sessions also needed generation/tombstone protection so stale inventories could not make an old runtime look live again.
- User session capacity could saturate normal slots and block repair/maintenance work.

### Deployed fix
- Main commit `29cd75d777e035717a7bed9103b62c6865f81f4f` (`fix(controller): durable session ownership; never lose a known owner`).
- Session create now records authoritative durable ownership before success is returned: owner node, generation and runtime instance id.
- Routing falls back to durable positive ownership. If the known owner cannot currently be probed, the result is `NODE_UNREACHABLE` / known-owner-unreachable, not `SESSION_LOCATION_UNKNOWN`.
- Only an authoritative successful probe of the known owner can transition a runtime to missing.
- Delete/kill records tombstone/generation state; stale observations from an older generation cannot resurrect a deleted runtime.
- Same-name recreation is treated as a new generation / instance.
- Controller/node-agent restart reconstructs routing from durable state.
- Maintenance-prefixed sessions can use reserved control capacity even when normal user-session capacity is full; this is separate from raising the normal global limit.

### Verification
- Focused final-tree regression gate: **333 passed**.
- Production live acceptance log: **21 PASS, 0 FAIL — `SUMMARY ALL PASS (21 checks)`**.
- Verified live cases include:
  - create -> cache TTL expiry (>20 s) -> inspect/send/list;
  - controller restart and node-agent restart while tmux survives;
  - temporary owner-node unavailability returns `NODE_UNREACHABLE`, never location loss;
  - explicit delete/tombstone remains deleted through reconcile/restart;
  - same-name recreation routes as a new generation/instance;
  - maintenance reserve can create control sessions above normal capacity;
  - existing historically resurrecting CDTM sessions remained absent after deploy.
- During acceptance the controller was intentionally restarted and recovered; sessions became routable again from durable ownership.
- `origin/main` was pushed to `29cd75d777e035717a7bed9103b62c6865f81f4f` before live acceptance.

### Operational state / cleanup
- Dell controller/node-agent/http services were restarted as part of live acceptance.
- Canary runtimes were deleted/made missing as expected after the acceptance sequence.
- Remaining task after this note: remove the merged hotfix worktree/branch and temporary maintenance inspection session; do not remove unrelated legacy worktrees/sessions.

## Dell Chrome DevTools MCP + Browser QA — 2026-10-09

- Dell node: Chrome 151.0.7922.108 with valid CDP at 127.0.0.1:9222 (loopback only), Node 26.7, Codex CLI 0.162.0. Existing Chrome Harness / Browser Gateway was preserved.
- Host-only Codex config: ~/.codex/config.toml now registers chrome-devtools MCP version 1.10.1 with --browser-url=http://127.0.0.1:9222, --no-usage-statistics, --no-performance-crux; original config backed up. ~/.codex/AGENTS.md now includes browser QA selection/security and fresh-pageId rule, also backed up. These are Dell host settings, not version-controlled deployment changes.
- Shared code: scripts/chrome_devtools_mcp_smoke.py is a real stdio MCP protocol test (initialize, 30 tools, new tab, DOM/JS, console, network, image screenshot, cleanup). docs/browser-qa-chrome-devtools-mcp.md is the workflow/runbook.
- Live validation: standalone MCP smoke PASS, including a 12-second held session; actual Codex exec using chrome-devtools MCP PASS after new_page -> list_pages -> take_snapshot -> evaluate_script -> close_page. Earlier Codex attempts reusing ID from new_page failed with No page found: always re-list and use current pageId. Gateway browser_verify against https://example.com PASS, HTTP 200, zero console/page/network errors.
- No HP controller deployment needed for Dell-local Codex registration. Browser Gateway remains independently operational. A separate Terminal MCP direct interactive Codex submission issue (TEXT_SENT, Enter not delivered) was observed; work proceeded via the confirmed direct shell pathway; not part of this repository change.

- Harness unit regression: python3 -m pytest -q tests/test_harness_core.py tests/test_harness_prerequisites.py -> 88 passed (2026-10-09).

## 2026-10-17 — Codex startup menu readiness regression (in progress)

- Isolated branch `fix/codex-startup-non-daemon-20261017`, based on `origin/main` `f07a0e58061531cc986f418d0812cdab549d7904` (PR #61 included). Dashboard PR #65 and the shared checkout/session remain untouched.
- Dell Codex CLI is `0.162.0`; its own `codex --help` documents `--no-daemon`. HP CLI was observed as `0.154.0` and lacks that flag. `terminal_mcp/lifecycle.py` now detects the flag from CLI help, passes it before resume args per process, and has a bounded, identity-rechecked fallback that can choose only option 1 in the exact incompatible-daemon menu. It never selects option 2. Trust/hook/tool permission prompts remain blocked.
- Codex lifecycle now reports `READY` / `TASK_READY` after a stable composer, while keeping `tool_ready=false`; unready/blocked startup stays `CREATED` or a structured `BLOCKED` state. First-turn submit and execution receipts remain separate in the supervisor.
- New regressions cover exact Dell prompt text, CLI `0.154.0`/`0.162.0` capability detection, scoped flag placement before resume args, trust blocking, task-ready receipt, stale daemon-menu scrollback, and generic `FINISHED` text not completing a supervised task. Existing issue #52 first-dispatch tests are retained.
- Verification: the focused command using isolated pinned dependencies (`uv run --no-project --with-requirements requirements-lock.txt --with pytest --with starlette==1.6.0 python -m pytest -q` plus the seven relevant test files) -> **317 passed** on current source. Full suite using the same isolated dependencies -> **9,625 passed, 115 skipped, 103 deselected, 3 failed** on the prior commit before the scrollback-only guard. Two unrelated tmux fixture tests fail because their temporary test server is gone before pane capture (`no server running`); the dashboard capacity test returned `busy` under full-suite load but passed when rerun alone. The two tmux failures also reproduce alone in this environment and do not touch changed files.
- Patched-source live smoke ran on Dell with a unique tmux socket and temporary XDG state: create returned `READY/TASK_READY`, `composer_ready=true`, `tool_ready=false`; first supervised task receipt was `SUBMIT_CONFIRMED` followed by independent `RUNNING`/`EXECUTION_ACCEPTED`. The smoke task was cancelled and its own session/socket/state were removed after evidence capture.
- Commit `abd3c2f6d5f6aba7d822403d70fe75455f26a2a7`; PR #66 is open at https://github.com/hungtranbkit/terminal-mcp/pull/66, all 7 PR checks passed. No merge/deploy yet. The live fleet reports HP, Dell Linux, and m910 online, but its node listing does not expose running source SHAs; HP is the shared server and has active sessions. Do not restart any shared service until release topology and a safe session-preserving rollout are established. Leave PR open until live create + first-task acceptance are verified against the deployed SHA.
- Latest follow-up commit `4936e4020164b5e43b9fe4b75188fc373ad7bac9` limits startup classification to current pane lines after a regression proved stale daemon menu scrollback could override a composer. The focused set now passes **317** on this source. New head CI has been queued; the earlier 7/7 result belongs to `abd3c2f`.
