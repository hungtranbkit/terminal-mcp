# #128 controller release packet **r5**: exact merged main `8bb8bbdb` (r4 `4fd9586f` kept unmodified). PREPARED ON DELL, NOT STAGED ON HP, NOT ACTIVATED

**Why r5:** #152 (bare-name `resolve_session` stays inside its deadline; health backoff exponent capped so a long-dead node is no longer re-probed on every listing) changes `terminal_mcp/controller.py` and `terminal_mcp/node_health.py`. r4's deployed runtime (`936d9b53`) no longer equals main's, so r4's gate would refuse `MAIN_RUNTIME_CHANGED_RESTAGE_REQUIRED`. r5 deploys the **exact merged main**. PR139 (open) is NOT in the candidate.
- **Candidate:** `8bb8bbdb72b11016cd01afdb68f2ed149bed90c3` (merge of #152 head `27ac2618`), tree `922a1edc`, `terminal_mcp/` `4c66ff71`, `pyproject.toml` `f638c2ef` (unchanged: no dependency change, shared venv untouched). Runtime delta from r4: `controller.py`, `node_health.py` only.
- **Bundle:** `source-8bb8bbdb.bundle` (60,855 B, SHA-256 `1844875d…`, prerequisites `591b411` + `d6a84ff`, both present in the HP repo at 08:02Z). Candidate dir `release-8bb8bbdb72b1-git-20261201`, drop-in `z…z-main-8bb8bbdb.conf`, unit `tmcp-issue128-controller-main-8bb8bbdb`.
- **Review gate:** `REQUIRED_PRS={149:4,150:2,151:4,152:4}`; each needs a formal APPROVED review on its final head from an account other than the author. This is the packet's own release gate (since the PR147 packets) and is **unchanged and unmet**. It is NOT a GitHub rule: main has no branch protection and 0 rulesets. Also: #152 final-head runtime == `4c66ff71`, candidate contained in main.
- **Node agents:** controller↔agent contract unchanged since aa275 (`terminal_mcp/` delta aa275..8bb8bbdb = controller/direct_task/node_health/status only; no new node route). The aa275 kits staged on macbook (kit r2 `eaba8f35`, receipt `efd47730…`) and nec1 (kit r3 `8ba1a3fd`, receipt `8bd3a461…`) still satisfy r5: **no restage**.
- **Not widened:** owner ACKs/window, lease gate, node compat with r3 runtime-connected attestation, capacity floors (10 GiB + 64 MiB, 1 GiB MemAvailable), preservation, rollback to `591b411`, post-restart canary are all identical to r4.

# #128 controller release packet **r4**: exact merged main `3226671a` (r3 `f3aac5d1` kept unmodified). PREPARED ON DELL, NOT ACTIVATED

**Why r4:** #151 (dead pane is `UNKNOWN`, never `IDLE`/`WAITING_INPUT`) changes `terminal_mcp/status.py`, so r3's deployed bytes (`26b4b934`) no longer equal main's runtime and r3's gate would refuse `MAIN_RUNTIME_CHANGED_RESTAGE_REQUIRED`. r4 deploys the **exact merged main** instead.
- **Candidate:** `3226671a19694f9fd97ea0d18ffdc55582394493` (merge of #151 head `8fa0fdd5`), tree `376baf5b`, `terminal_mcp/` `936d9b53`, `pyproject.toml` `f638c2ef` (unchanged, so no dependency change).
- **Bundle:** `source-3226671a.bundle` (53,074 B, SHA-256 `c5aa1d23…`, prerequisites `591b411` and `d6a84ff`, the same as r3). Candidate dir `release-3226671a1969-git-20261201`, drop-in `z…z-main-3226671a.conf`.
- **Review gate:** `REQUIRED_PRS={149:4,150:2,151:4}`. Each needs a formal APPROVED review on its final head from an account other than the author. This is the packet's own release gate and is **unchanged and unmet**; main has no GitHub branch rule. Also required: the #151 final head runtime equals `936d9b53`, and the candidate is contained in main.
- **Not widened:** owner ACKs/window, node-agent compat with the runtime-connected attestation (r3), preservation, rollback and the post-restart canary are all identical to r3.

# #128 controller release packet **r3** (r2 `ce03dd16` kept; r3 only adds attested runtime-node verification)

**r3:** an online runtime-connected node (nec1/win) passes the compat gate only with `attestations/<node>.json`, which is the node owner's kit-r3 `node_upgrade.py --attest` output. It must show the clean aa275 tree running, and its `agent_generation` must equal the live **public** `/v1/health` value. No token is read and no authenticated route is called. Without the file it refuses `NODE_AGENT_UNVERIFIED_RUNTIME_CONNECTED:<node>`. Like `acks.json`, the file is supplied at activation time.

# r2 text: PR149 `26b4b934` reconciled with PR150 against final main. PREPARED ON DELL, NOT ACTIVATED

**r2 change (supersedes r1 `f8711afc`, which is kept unmodified):** #149 and #150 conflict only in `PROJECT_CONTEXT.md`, so the final main tree
cannot be pinned before merge. The deployed bytes stay `26b4b934` (same bundle); the review gate now proves *runtime identity* with final main:
- PR148 merged as `aa275b95`; **#149 (≥4 checks) and #150 (≥2 checks)** each merged, with a formal APPROVED review from an account other than the
  author on its **final** head (`DISTINCT_ACCOUNT_APPROVAL_MISSING:<n>`), no CHANGES_REQUESTED, all checks success, merge commit contained in main;
- #149 final head `terminal_mcp/` == **`5ab5ffa6`**; final main `terminal_mcp/` == `5ab5ffa6` and `pyproject.toml` == `f638c2ef`;
- every other top-level difference from `649c0b3d` must be in `tests/`, `.github/`, `docs/`, `PROJECT_CONTEXT.md`, else `MAIN_CHANGED_RESTAGE_REQUIRED:<paths>`.
Dell verification: combined aa275 + #149 + #150 (conflict resolved), `tests/test_controller.py` + `tests/test_issue52_supervised_dispatch.py` **106 passed**.
- **Compat-gate fix:** r1 checked only config `remote_nodes`, so runtime-connected nodes from the ConnectionStore (`nec1`, `win`) were
  silently skipped, and an incompatible NEC agent would not have blocked the restart. r2 refuses `NODE_AGENT_UNVERIFIED_RUNTIME_CONNECTED:<node>`
  for any such node that is online. The packet does not read their saved token files. Lifting this needs either nec1 declared in config with a
  `token_env`, or explicit authority to verify it with the controller's saved credential in memory.
`test_packet_r2.py` covers the new gates (r3: 33 tests).

## r1 text (still accurate except the review gate above)

**Candidate:** `26b4b934e3365f8dd73c343aef030b65b9b1af16`, tree `649c0b3d3804005a53204b13b319e832b0267904`. This is the PR149 head, and its base is main
`aa275b95`, so it includes PR142, PR138 and PR148. **Rollback** goes to the live `591b411fd7be…` (tree `4d644cfa`), whose release dir is never touched.
It excludes the PR147 lane and its Dell ssh_route change, which stay separate and on hold.
`pyproject.toml` is identical, so the shared venv is untouched. Source travels as the offline bundle `source-26b4b934.bundle` (44,763 B; prerequisites `591b411` and `d6a84ff`, both already on HP).

It is derived from the PR147 rev1 packet. It keeps every gate (ACKs naming this manifest, the ≤10 min UTC window, leases, 34 unit files plus the
Environment hash, config `d7bd7366`, preservation, KillMode, capacity, owner shells, managed-SSH no-regression and automatic rollback), with these changes:
- **Review gate**, which refuses unless all of the following hold:
  - PR149 is merged at the exact head;
  - PR148 is merged as `aa275b95`;
  - main contains the candidate and main's tree equals `649c0b3d`;
  - there are at least 4 check-runs on the head, all successful, and no CHANGES_REQUESTED;
  - **a formal APPROVED review exists on the exact head from an account other than the PR author** (`DISTINCT_ACCOUNT_APPROVAL_MISSING`).
  Comments do not count.
- **Node-agent compatibility (new):** every registry-online remote node has to answer `/v1/resolve-cwd` and statvfs repo-evidence that satisfies
  the candidate's own admission predicate, otherwise `NODE_AGENT_INCOMPATIBLE:<node>`. It is checked before the restart and again after it.
- **Create-path canary (new):** after the restart, create → kill → reopen → delete runs on `dell-linux` through the new controller. Any failure triggers the
  automatic rollback to `591b411`.
- **Baselines** were recaptured read-only on 2026-11-30 at about 08:4xZ. Units, Environment and config are unchanged since 29 Nov, with 9 panes. Capacity at capture was
  10,941,198,336 B available, about 136 MB over the floor after the 64 MiB reserve, and 1.66 GiB MemAvailable.

## Gates still open at creation (none can be satisfied by this packet's author)
1. **macbook** and **nec1** agents still run 0.14.0 and return 404, so the gate refuses. They need the node-agent kit r2 (`ops/node-agent-first-aa275-20261130`,
   `deploy/node-agent-first-aa275-r2/`) applied with owner ACKs and windows.
2. **#149 and #150** each need a formal approval from a distinct account on their final heads, then normal merges. Runtime on main must not move.
3. B03, B04, M910 and release-lane `safe_restart` ACK comments on #128 that name this manifest, plus B04's ≤10-min UTC window and the queued-question disposition.

## Procedure
Copy the packet to HP, run `sha256sum -c IMMUTABLE_SHA256SUMS`, write `acks.json` from the real comments, then run `./preflight.sh`. Inside the window, run `./launch.sh`.
On owner failure inside the same window, run `./rollback.sh`.
