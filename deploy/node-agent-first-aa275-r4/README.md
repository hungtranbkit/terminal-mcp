# Revision 4: HP-side gate matches qualified `node/session` task targets. r3 `8ba1a3fd…` (and r1/r2) stay unchanged
Only **`hp_side.py`** (release-lane, runs on HP in memory) and a new test file differ from r3. `node_upgrade.py`, `hp.sh`, the bundle,
every `nodes/*.json` and the activation/rollback code are **byte-identical to r3**. Node owners therefore keep using the kit they already
staged (macbook: r2 `eaba8f35…`, nec1: r3 `8ba1a3fd…`); their stage receipts and ACK manifests are unchanged. The release lane runs
`./hp.sh gate|verify|verify-attested|canary` from **this** revision.
- **Defect (r1–r3):** `gate` selected active direct tasks with `target in <this node's session names>`. A supervised task whose target
  is qualified (`macbook/pf-b19-codex-recovery-20261128`) never matched, so `gate macbook` returned PASS at 08:30Z on 1 Dec while
  `dt_cc507b083e2f4378` had been dispatched 39 s earlier (#128 7305424047).
- **Fix:** `task_node()` decides per ACTIVE task, fail-closed:
  - qualified `node/session`: exact node-id match; the session need not still be listed;
  - bare `session`: listed only on other nodes → not this node; listed on this node only → this node; listed on this node and
    another → `TASK_TARGET_AMBIGUOUS`; listed nowhere (deleted, raced, or on an unreachable node) → `TASK_TARGET_UNRESOLVED`;
  - empty, non-string, whitespace-padded, `/x`, `node/`, `node/a/b` → `TASK_TARGET_MALFORMED`.

  The per-task refusals (`TASK_PENDING_ADVANCE`, `TASK_SUBMIT_IN_FLIGHT`, `TASK_DISPATCHED_UNDER_60S`), heartbeat, lease and
  unreachable-node checks are unchanged. No gate was relaxed: the only behaviour change is additional refusals.
- **Tests:** `tests/test_gate_task_matching.py`, 21 cases driving `gate()` through a fake controller tool layer and a throwaway
  `direct_tasks.db`, with positive and negative cross-node cases. On the exact r3 source (`KIT_DIR=…-r3`) 14 fail (RED); on r4 all 36
  kit tests pass (21 new + 15 r3).
- **Rollback:** use the r3 directory (`hp.sh` is byte-identical; only the gate is stricter).

# Revision 3 (adds pinned `nodes/nec1.json` and attested verification). r1 `b583b68a…` and r2 `eaba8f35…` stay unchanged
Bundle, candidate and activation/rollback code are identical to r2. r3 differs only as follows:
- **`nodes/nec1.json`** is pinned from coordinator read-only readbacks at 11:31Z (disk-audit shell) and 12:29Z (screenremote shell):
  - host `rag-PC-VKL24XZG3`, unit `terminal-node-agent.service`, KillMode=process;
  - old `d51493db`/`2d7b9e0b` at `/home/rag/.cache/terminal-mcp/release-d51493dbf1c1`, clean;
  - ExecStart `/home/rag/terminal-mcp/.venv/bin/terminal-node-agent`; config via env `/home/rag/terminal-mcp/config.yaml` (no argv `--config`);
  - repo `/home/rag/terminal-mcp` (common git dir), venv python executable;
  - drop-ins `90-codex-sandbox-mount.conf` and `99-issue128-release-d51493.conf` (the kit drop-in `zzzz…` sorts after both);
  - `pyproject` `f638c2ef`, which equals aa275, so the venv is reused;
  - health URL from the controller registry (`100.110.169.38:8790`). The registry hostname matches.

  The bundle prerequisite `5d4ee0a` is an ancestor of `d51493db`, so the same bundle applies. The `node_agent.py` diff `d51493db→aa275` is additive (resolve-cwd plus statvfs fields).
  Preflight re-checks every field live and refuses on any drift.
- **`--attest`** (read-only, new) reports the RUNNING agent's `/proc/<MainPID>/cwd`, HEAD/tree, dirty flag and the public `/v1/health`
  `agent_generation`, which is random per process. `--activate` now embeds it in the receipt and requires `state == NEW`.
- **`./hp.sh verify-attested <node> <since> <sessions_json> <attest_json>`** (new) is for runtime-connected nodes (nec1). Their token lives in
  the controller's saved-connection store, not config, so `verify` refuses `NODE_CONFIG_OR_TOKEN_MISSING` by design.
  - It checks: a heartbeat after the restart, an **unauthenticated** `/v1/health` (no auth route, so no throttle failure and no token read)
    whose `agent_generation` must equal the attestation's, the clean aa275 tree, and old-controller sessions preserved.
  - Evidence is `CODE_IDENTITY_ATTESTED`. aa275's resolve-cwd and statvfs behaviour is proven by `compat/` and by dell-linux/m910 `verify`.
  - Live validation, read-only, 12:31Z: `--attest nodes/dell-linux.json` on Dell, then `hp.sh verify-attested dell-linux` from HP gave **PASS**.
    A tampered generation gave **REFUSE `ATTEST_GENERATION_MISMATCH`**. A public health probe of nec1 from HP returned `node_id nec1`, 0.14.0.
- **`tests/test_kit_r3.py`**: 15 offline tests (pin, ancestry, refusals, attest classification).
- **nec1 procedure** (node owner, from their own shell; no direct route from Dell):
  1. `python3 -B node_upgrade.py --verify-packet nodes/nec1.json`
  2. `--stage nodes/nec1.json` (allowed now: git objects plus a detached worktree, no restart)
  3. `--preflight nodes/nec1.json`
  4. Inside the ACKed ≤10-min window, the release lane runs `./hp.sh gate nec1`. The owner runs `--activate nodes/nec1.json` and posts the receipt's
     `attestation`. The release lane runs `./hp.sh verify-attested nec1 <epoch> <sessions> '<attestation>'` and
     `./hp.sh canary nec1 tmcp-agentcanary-nec1-<hhmmss>`. On any failure: `--rollback nodes/nec1.json`.

# Revision 2 (adds pinned `nodes/macbook.json`): revision 1 manifest `b583b68a…` is preserved unchanged
Revision 1 was used to activate dell-linux and m910, and their rollback stays bound to it. Revision 2 differs only as follows:
- **`nodes/macbook.json`** is pinned field by field from the Mac owner-lane inventory, #128 comment 7272973255:
  - host `mac-MacBookPro14-3`, old `5d4ee0a2`/`f2556e84` at `/home/mac/.cache/terminal-mcp/release-5d4ee0a29f2b`;
  - ExecStart `/home/mac/terminal-mcp/.venv/bin/terminal-node-agent`, config `/home/mac/terminal-mcp/config.yaml`;
  - health URL from the controller registry (`100.124.8.38:8790`; registry hostname matches).
  The bundle prerequisite `5d4ee0a2` equals the Mac's own HEAD, and `pyproject.toml` is unchanged.
- **Config pin:** this is now a set check. Every visible config source (env `TERMINAL_MCP_CONFIG` and/or ExecStart `--config`) must
  equal the pinned path, and having no source refuses. The inventory reported `config_path` without saying which mechanism supplies it.
- **New refusal:** `SPEC_NOT_IN_MANIFEST`. A spec has to be listed in `IMMUTABLE_SHA256SUMS`, and integrity is checked before it is read.
- **Fix:** `--activate` creates the unit's `.d` directory when it is missing, and refuses if it is a symlink. Revision 1 failed safely
  here: it raised before any change.
- **Live validation on Dell**, in `validation/`, using a throwaway loopback unit with isolated HOME, tmux and token that was removed afterwards:
  - manual `--activate` then `--rollback`: `/v1/resolve-cwd` went 404 → 200 → 404 and the running cwd went old → new → old;
  - a tampered drop-in was refused with `OWN_DROPIN_CHANGED_REFUSE_ROLLBACK`;
  - an injected post-restart failure was auto-rolled back (`AUTO_AFTER_FAILED_ACTIVATION`);
  - an unpinned spec was refused with `SPEC_NOT_IN_MANIFEST`.
  Panes and the tmux server were preserved in every case.
- **macbook procedure:** there is no direct route from Dell, so the Mac owner runs the node steps:
  - `python3 -B node_upgrade.py --verify-packet nodes/macbook.json`
  - `python3 -B node_upgrade.py --stage nodes/macbook.json` (allowed before the window: git objects plus a detached worktree, no restart)
  - `python3 -B node_upgrade.py --preflight nodes/macbook.json`
  - inside the ACKed window, `python3 -B node_upgrade.py --activate nodes/macbook.json`

  The release lane runs `./hp.sh gate macbook` immediately before activation, and `./hp.sh verify macbook <epoch> <sessions>` plus
  `./hp.sh canary macbook tmcp-agentcanary-macbook-<hhmmss>` after it. If verify or the canary fails, run `--rollback`.

# Node-agent-first upgrade kit, candidate `aa275b95` (merged main: PR142 + PR148)

**Why:** PR142 (`1d5ffe34`) makes the controller's remote create/reopen require agent
`GET /v1/resolve-cwd` and `device`/`statvfs_free_bytes`/`statvfs_free_inodes` in `/v1/repo-evidence`.
The live fleet agents (0.14.0) return 404 and omit those fields. So every agent must run this artifact
**before** any HP controller upgrade, whether that is main/PR148/PR149 or PR147. The HP controller stays on `591b411` throughout.

**Candidate:** `aa275b95c34452633987392a27a071c36c1c30ee`, tree `26c7484c5d3b8d7f079408a929185e54c74a05db`.
It is identical to the PR148 head tree, and CI on that head was 4/4 SUCCESS. `pyproject.toml` blob `f638c2ef` is
identical at every pinned old SHA, so there is no dependency change and the node's existing venv is reused untouched.
Source travels as the offline bundle `source-aa275-agent.bundle` (98,043 B, prerequisite `5d4ee0a2`).
`git bundle unbundle` writes no ref, no FETCH_HEAD and makes no network call. It is followed by `git worktree add --detach`.

## Compatibility, checked in both directions
- **Old controller → new agent:** the route set only grows. From `5d4ee0a`, three routes are added
  (`/v1/resolve-cwd`, `/v1/session-lifecycle/{action}`, `/v1/sessions/{name}/send-guarded`) and none
  are removed. The `node_agent.py` diff is insertions only, and `repo-evidence` only gains fields. Status
  classification still returns only RUNNING/UNKNOWN/WAITING_INPUT. The heartbeat code is unchanged.
- **New controller → new agent:** this is what the aa275 admission requires.
- **Isolated live test** (`compat/run_compat.sh`): a real aa275 agent process on loopback, with its own HOME and tmux socket.
  - **591b411 client:** health, create, list, status, repo-evidence, delete with confirm, and absence all PASS.
  - **aa275 client:** the same steps PASS, plus `/v1/resolve-cwd` resolved and the exact controller `valid_probe` true.
- **Agent-side suites at aa275:** 13 files, 372 passed (`node_agent*`, `node_client_permissions`, `node_registry`,
  `issue93_capacity_admission`, `pr142_*`, `status`, `adapters`, `token_rotation`, `session_lifecycle*`).

## Files
- `node_upgrade.py` runs on the node. Commands:
  - `--verify-packet`, `--inventory` (read-only, no secrets) and `--preflight` (read-only);
  - `--stage`, which writes git objects and one worktree;
  - `--activate` and `--rollback`.
- `nodes/<id>.json` pins host, unit, ExecStart, config env, the old SHA/tree/dir, the new dir and the health URL.
- `hp_side.py` with `hp.sh` runs on the controller host, in memory over ssh stdin, using the live controller code and tokens, which are never printed.
  - `gate` is read-only and refuses on: unexpired work leases; a stale heartbeat; any non-terminal supervised task on that node with
    `pending_advance`, a submit in flight, or a dispatch less than 60 s ago.
  - `verify` checks: a heartbeat after the restart, `/v1/health`, `/v1/resolve-cwd`, repo-evidence statvfs evaluated with the
    **verbatim aa275 controller predicate**, and every pre-upgrade session still listed by the old controller.
  - `canary` runs create, kill (which saves reopen metadata), reopen, then delete with confirm through the live controller, and
    verifies absence. The session name is unique, and delete always runs in `finally`.
- `upgrade_node.sh <dell-linux|m910>` orchestrates one node:
  1. gate;
  2. copy the kit and run `sha256sum -c`;
  3. stage and preflight;
  4. pre-upgrade canary;
  5. final gate;
  6. activate;
  7. verify and post-upgrade canary. A failure here triggers `--rollback`.

## Activation and rollback contract
- Preflight refuses on any of:
  - a wrong host, or the unit not active;
  - `KillMode` other than `process` (each node's tmux server lives **inside** the agent cgroup);
  - a changed ExecStart or config env;
  - effective cwd/PYTHONPATH not equal to the pinned old dir;
  - an old source that is dirty or at a different SHA;
  - a pyproject change;
  - a drop-in that would not sort last;
  - health not OK;
  - an unreadable tmux server;
  - less than 2 GiB free after the staging reserve, or MemAvailable below 512 MiB. A missing or unknown capacity reading also refuses.
- Activate:
  1. creates `zzzzzzzzzzzzzzzz-agent-aa275b95c344.conf` exclusively (WorkingDirectory + PYTHONPATH + KillMode=process);
  2. runs daemon-reload and re-checks the effective source and KillMode;
  3. restarts **only** the agent unit;
  4. waits for a new MainPID with health OK and the running cwd equal to the new dir;
  5. requires the same tmux server PID with every pane id and pid preserved.

  Any failure after the restart rolls back automatically. A failure before the restart only removes its own drop-in.
- Rollback removes only the byte-identical own drop-in, runs daemon-reload and requires the effective source to be the old dir again. It then restarts, waits for health,
  and requires the panes and the tmux server to be preserved. It refuses if the drop-in was changed or the tmux server already changed.
  It needs 0 extra bytes because the old dir is never touched. Receipts are written to `~/.cache/terminal-mcp/rollbacks/agent-aa275b95c344-<node>/`.

## Owner-run nodes (macbook, nec1)
There is no direct route from Dell. The node owner runs, read-only:
`python3 -B node_upgrade.py --inventory terminal-node-agent.service` (or the unit's real name), then posts the
JSON on terminal-mcp#128. A new kit revision then adds a pinned `nodes/<id>.json`. The owner then runs `--stage`,
`--preflight` and `--activate` in an agreed window, and the release lane runs `./hp.sh gate|verify|canary <id>` around it.
`dell-5530` and `mac17-macbook-pro` have been offline for weeks, and `win` runs a separate Windows agent. Each needs its own decision
before any controller upgrade, because the new admission refuses those nodes rather than mis-placing work.
