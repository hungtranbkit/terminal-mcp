# P0 STATUS_PROBE_TIMEOUT dispatched=false: an IDLE Claude target on dell-linux (2026-12-13)

This is an independent Terminal MCP reliability lane, kept separate from every Zalo Hub lane. Everything was read-only: no live change, no restart, no re-dispatch, no grant change.

## Incident
- Target: `zgh-v300-backup-claude-dell-20261208`, a Claude session on dell-linux. `inspect` reported it IDLE.
- Call: `terminal_turn action=start`, request key `zgh-consolidated-pr-closure-v310-20261213`.
- Result: `FAILED STATUS_PROBE_TIMEOUT dispatched=false`, twice.

## Live runtime (verified read-only over `ssh hp-net`)
- **Controller:** `terminal-mcp-http` runs release `591b411`. Its PID is 2475095, its cwd and PYTHONPATH are `~/.cache/terminal-mcp/release-591b411fd7be-git-20261128`, and it has been active since 2026-11-28 21:16 +07.
- **Connector:** `terminal-mcp-chatgpt-v1` runs f85356b. It is a thin proxy to `http://127.0.0.1:8766/mcp`, so every `start` executes in the 591b411 code.
- **Not live:** neither #158 (merged into main 5af5c0a) nor the open #164 → #170 → #176 stack.

## Registry evidence (HP, sqlite `mode=ro`)
- `direct_tasks.db`: there is **no row** for the key. The only rows for this target are 8 earlier supervised tasks (12-12T17:11Z … 12-13T06:04Z), all with `receipt=EXECUTION_ACCEPTED` and none failed.
- `audit.db`: **0 rows** matching `v310` in `input_audit`, `idempotent_sends` and `session_task_labels`.
  - So the key is **not poisoned**: 591b411 returns before `claim_idempotency_key`.
- Journals: the controller and the connector log tool calls only as `POST /mcp` access lines. Neither logs the pre-dispatch failure, so the exact elapsed time of the two failed calls cannot be observed.
- Dell node-agent journal: 7,502 `GET /status` and 998 `GET /tail` calls for this session today, all `200 OK`. The node answers.
- Node registry: 5 nodes ONLINE (m910, dell-linux, macbook, hp-linux, nec1); m910, hp-linux and nec1 have `capacity_status=overloaded`. Four more are offline: win, which has 1,024 consecutive failures, plus dell-5530, mac17-macbook-pro and kiosk2.
- `attached=true` appears only as a listed display field in 591b411 and plays **no role** in start gating, so it is a red herring.

## Root cause, proven in source and reproduced on the exact live code
In `terminal_mcp/compact_tools.py@591b411`:
- `CompactTerminalTools._codex_direct_start` runs at about L1306.
- `observe()` → `_bounded_read(("direct-start", target), lambda: _status(target, timeout_seconds=remaining), min(remaining, 2.0))`.

Four facts combine:
1. **Fixed 2.0 s wait.** The read itself gets the whole request budget (up to 20 s). For a bare name, `ControllerService.terminal_status_bounded` → `resolve_session` has a 20 s location-cache TTL. On a miss it runs a `list_nodes()` health fan-out of up to 6 s, then a **serial** `list_sessions` on each ONLINE node, up to 3 s each (5 nodes today). A cold read measured 2.94–4.09 s on 12-02, which is longer than 2.0 s.
2. **The probe runs before the agent-type check.** So a Claude target fails exactly as a Codex target does.
3. **It fails before anything is persisted.** The result is returned before the idempotency claim, which is why there is no direct_tasks row and no audit row.
4. **The orphan reader blocks the retry.** The first call's reader keeps running for up to 20 s under the key `("direct-start", target)`. `_bounded_read` refuses any request while that key is in flight (“Do not reuse an observation begun before this request”), so an immediate retry with the same key returns `STATUS_PROBE_TIMEOUT` **without probing at all**. That explains the second failure.

Why `inspect` succeeded: `inspect` → `batch_inspect` → `self._status(target)` is called **without** a timeout, so the read is unbounded and a 3–4 s cold read still returns IDLE.

### Not directly measured
Re-timing today's per-node `list_sessions` would have needed node credentials, and that was denied by policy, so it was not done.

The latency claim rests on three things:
- the source;
- the 12-02 live measurement (PROJECT_CONTEXT, #158);
- today's fleet shape.

The reproduction does not depend on it: any cold read longer than 2.0 s gives this exact result.

## Tests (exported trees in `trees/`, shared venv, `-o faulthandler_timeout=300`, addopts untouched)
| Run | Tree | Result |
|---|---|---|
| #158's 3 incident tests | live 591b411 | **3 failed**, each with `{'status':'FAILED','error':'STATUS_PROBE_TIMEOUT','dispatched':False}` (`red1-live591-158tests.txt`) |
| `test_RED_claude_idle_…same_key_retry_fails` (new, incident-shaped: Claude, IDLE, 2.4 s cold read, timeout 20, same key twice) | live 591b411 | **reproduces**: both calls fail, reader budget `[20.0]`, only 1 reader, 0 sends |
| `test_GREEN_claude_idle_target_cold_read_passes_preflight` | live 591b411 / main e6236d2 / candidate | FAIL / **PASS** (reader budget `[6.0]`) / **PASS** |
| #164 stack incident tests (`test_codex_direct_dispatch.py`, `test_controller.py`) | main e6236d2 | **9 failed**, 13 passed (`red2b-main-176tests.txt`). The fence suite cannot collect on main because `DIRECT_START_PREFLIGHT_STALE_SECONDS` is missing |
| `codex_direct_dispatch` + `ownership_fence` + `controller` + `direct_task_admission` + `direct_task_recovery` + incident | candidate = main e6236d2 ⊕ #176 7be20696 (merge-tree 6a800313) | **182 passed**, 1 failed. The failure is the RED reproducer, expected on fixed code (`green-cand.txt`) |

The merge of #176 onto main e6236d2 conflicts **only** in `PROJECT_CONTEXT.md`. The code merges cleanly.

## Ownership and overlap
- The fix already exists and is owned by the earlier P0 lane:
  - #158 is merged;
  - #164 (`fix/direct-start-persist-before-probe-20261203`), then #170 (merged into #164's branch), then #176 (`agent/claude/pr164-atomic-initial-claim`), all OPEN and awaiting owner merge.
- The release train is gated on the owner. Main PROJECT_CONTEXT, 2026-12-12: HP still runs 591b411, and the owner must authorize the 591b411..main backlog with node agents first.
- The blocker-taxonomy spec lane (`docs/blocker-taxonomy-spec-20261213`) covers supervised BLOCKED reasons only. It does not touch this path.
- No live peer session holds #164 or #176.
- **No new source fix was written**, because it would duplicate the stack.

## Minimal proposed fix (existing, not new)
1. Update #176 with main (resolve PROJECT_CONTEXT only), then merge #164 ← #170 ← #176 into main.
2. Run an independent Codex review of the merged tree. On Dell, pipe the diff through stdin with `--skip-git-repo-check`, because the Codex sandbox fails there. Scope: `_codex_direct_start` preflight, `_bounded_read` own-reader retry, `terminal_status_bounded` owner-health bound, claim/fence CAS.
3. Run the isolated staging canary (`~/.cache/terminal-mcp/staging-probe164-20261203/run.sh`, 3 s cold-read injection). Earlier results: 591b411-era main 2/10, #158 8/10, #164 10/10.
4. Release with the node-agent-first train under the HP drop-in mechanism, then run the five-node canary.

**Interim mitigation, no code change:** on 591b411 the key is not poisoned. Retry later than the first call's request timeout, so the orphan reader has expired, and use the **qualified** target `dell-linux/zgh-v300-backup-claude-dell-20261208`. That skips the fleet scan; qualified reads took 0.08–0.31 s on 12-02. Whether to apply this, and when, is for the Zalo Hub lane owner to decide. This lane did not dispatch anything.

## Approvals required (owner)
- Merging #164, #170 and #176. Agent merges are denied by policy, and a distinct-account review is unavailable.
- The release-train window for the HP controller (591b411 → main), plus the node-agent order.

## Outcome (2026-12-13, later the same day)
- **Merged:** #176 then #164 into main **234b800** (tree 1d3ce517). The fixes come from independent Codex review R1 and R2, and R3 is PASS on exact 95bf875. CI is green.
- **Full suite:** no new deterministic failures against the main baseline.
- **Staging canary** with a 3 s cold read:
  - main 234b800: 10/10 first-try starts, 0 STATUS_PROBE_TIMEOUT, 0 duplicates;
  - 591b411: 0/10, with 8 STATUS_PROBE_TIMEOUT.
- **Not deployed.** HP still runs 591b411. The release-train gates still fail:
  - macbook and nec1 node agents are missing `/v1/resolve-cwd`;
  - HP disk is 7.55 GB free against a 10.80 GB floor.
- **Owner actions** are in the release-train Admin Action Pack. See PROJECT_CONTEXT 2026-12-13.
