# #128 controller release packet: candidate PR149 `26b4b934` on main `aa275b95`. PREPARED ON DELL, NOT ACTIVATED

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
2. **PR149** needs a formal approval from a distinct account, then a normal merge. Main must not move, otherwise a new packet is needed.
3. B03, B04, M910 and release-lane `safe_restart` ACK comments on #128 that name this manifest, plus B04's ≤10-min UTC window and the queued-question disposition.

## Procedure
Copy the packet to HP, run `sha256sum -c IMMUTABLE_SHA256SUMS`, write `acks.json` from the real comments, then run `./preflight.sh`. Inside the window, run `./launch.sh`.
On owner failure inside the same window, run `./rollback.sh`.

---
Private packet location: Dell `~/.local/state/terminal-mcp/issue128-controller-pr149-packet-20261130/` (it contains HP preservation identities, so it is not published). IMMUTABLE_SHA256SUMS sha256 `f8711afc143eb4ebbfd5590e1e1d672c8254724e6aab00c29a7341f4835fc93d`; the file list is in `MANIFEST-private-packet.sha256sums`.
