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

## Authority bound to the authenticated service

- `TERMINAL_MCP_PF_FENCE_AUTHORITIES="projectflow-supervisor=<client_id>[|<client_id>...]"`.
- A fenced `supervise` is accepted only when the server-built `DispatchPrincipal` has:
  - `channel == "mcp"`;
  - a `service` (the SDK-validated OAuth `client_id`) that is bound to that authority.
- Caller arguments (`args.principal`, `args.service`, …) are ignored.
- These are refused **before** the high-water mark is read or raised, so an unauthorized caller cannot
  advance the generation and depose PF:
  - no trusted identity on the transport (stdio, no token, a token without `client_id`):
    `FENCE_PRINCIPAL_REQUIRED`;
  - a service that is not bound: `FENCE_PRINCIPAL_NOT_AUTHORIZED`;
  - an authority listed without a service: every fenced call is refused.

## Known limits

- ProjectFlow must call TMCP with an OAuth client whose `client_id` the admin binds here. Configuring it
  is an admin action. Until then every fenced call fails closed.

## Rollback

Leave `TERMINAL_MCP_PF_FENCE` unset, or revert. The added columns and table are nullable or unused
when the flag is OFF.
