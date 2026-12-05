# pf-fence-v1: receiver fencing of the ProjectFlow supervisor lease

Status: implemented behind `TERMINAL_MCP_PF_FENCE=1`, **default OFF**. Stacked on #154 (`session-pin-v1`).
Spec: ProjectFlow #137, `docs/audits/ORCHESTRATION_UPGRADE_AUDIT_20261204.md` §5.1, dependency **D2**.
Consumer: ProjectFlow #138 (`app/services/tmcp_dispatch_bridge.py`).

## Why

ProjectFlow re-checks its own supervisor lease before it dispatches. That check is local. The lease
can be lost after the check and before the receiver acts on the input. Only the receiver can close
that gap. #154 pins the tmux *instance*; it does not fence the *caller*. This contract fences the caller.

## Contract

- **Capability surface (read-only).** `terminal_turn action="supervise_capabilities"` returns
  `{"status":"OK","capabilities":[...]}`. It reads, ticks and creates nothing.
  - `session-pin-v1`: managed input is pinned to a receiver-verified tmux instance (#154).
  - `pf-fence-v1`: only when `TERMINAL_MCP_PF_FENCE=1`.
- **Fenced supervise.** `terminal_turn action="supervise" ... args.fence={"authority","generation","holder"}`.
  - `authority` must be listed in `TERMINAL_MCP_PF_FENCE_AUTHORITIES` (default `projectflow-supervisor`).
  - `generation` is an integer in `1 .. 2^63-1` (not a bool).
  - `holder` is 1–128 characters from `[A-Za-z0-9._:@/-]`.
  - Anything else gives `INVALID_FENCE`. With the flag OFF a fence gives `FENCE_UNSUPPORTED`.
    In both cases nothing is persisted and nothing is sent.
- **Stale check in the insert transaction.** In the same `BEGIN IMMEDIATE` transaction that would
  insert the `dt_*` row, the receiver compares the generation with the high-water mark stored for that
  authority (`direct_task_fences`, in the same `direct_tasks.db`, so it survives restart):
  - lower: `{"status":"FAILED","error":"FENCE_STALE","fence":{"authority","current"}}`. No row, no
    dedup view of an existing key, no send;
  - otherwise the mark is raised and the reply echoes `fence: {"authority", "accepted": generation}`.
    That includes de-duplicated replies and `TARGET_HAS_ACTIVE_SUPERVISED_TASK`.
- **Deposed holder.** The task stores the fence it was accepted under. Once the authority's mark
  passes that generation:
  - `claim_dispatch` (the compare-and-swap before every step or continuation send) refuses the claim
    inside its transaction, so no input is sent;
  - the task is frozen in `WAITING_INPUT` / `FENCE_SUPERSEDED`, with no observation-driven transitions
    and no stuck-composer Enter;
  - its view shows `fence.superseded: true`, computed live.
- **Adoption.** The current holder repeats `supervise` with the **same** `idempotency_key`, the same
  request and its own fence. This is the de-duplicated path, so nothing is resent. The task then
  carries the new generation and continues. A different request under the same key gets
  `IDEMPOTENCY_CONFLICT` and does not adopt.
- **Unfenced callers** are unchanged, whatever the flag says.

## Known limits

- The authority name is an allowlist, not bound to an authenticated principal. Any caller who may
  already `supervise` could raise the mark and park PF tasks: a denial of service, not an input
  injection. Follow-up: bind the authority to the PF service principal (`DispatchPrincipal.service`).
- ProjectFlow D1 (`orchestration_leases.fence_generation`) does not exist yet. The bridge stays
  blocked with `FENCE_AUTHORITY_UNAVAILABLE` until it does.

## Rollback

Leave `TERMINAL_MCP_PF_FENCE` unset, or revert. The added columns and table are nullable or unused
when the flag is OFF.
