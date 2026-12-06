# pf-fence-v2: a time bound on the ProjectFlow supervisor fence

**Status:** proposal implementation. It is stacked on #172 (`pf-fence-v1`) and sits behind `TERMINAL_MCP_PF_FENCE_V2=1`, which defaults to **OFF** and requires the v1 flag. The live protocol is unchanged: v1 callers and the v1 wire shape behave exactly as before.

**Design and coordination:** terminal-mcp#172 comment 7432510427, linked from PF #140 and #138 and from TMCP #154.

## Problems it closes (#172 review 7431722466)

**F3.** The v1 high-water mark means "the newest generation seen **here**". It does not mean "the lease is still held". A holder whose PF lease has expired is still admitted until its successor's first fenced call reaches this receiver. The mark is also per controller store.

**F4.** The linearization point is the claim commit. The tmux write happens after the claim, so a takeover that lands between claim and write does not stop that write.

## Contract

**1. Fence shape.** `{"authority","generation","holder","not_after"}`.
- `not_after` is the PF lease `expires_at` in epoch seconds: a finite, positive number that is not a bool.
- A v2 receiver refuses an untimed fence with `FENCE_NOT_AFTER_REQUIRED`.
- A v1-only receiver refuses `not_after` with `INVALID_FENCE`, because the v1 shape is exact.
- `not_after > now + max_lease` (default 3600 s) gives `INVALID_FENCE`.

**2. Admit (before the high-water mark is touched).**
- When `now + skew + send_budget >= not_after`, the receiver returns `FENCE_EXPIRED`. No row is written, the mark is untouched, nothing is sent.
- This is the same floor every claim uses, so no task is admitted that could never be dispatched.

**3. Storage.** `direct_tasks.fence_not_after` is durable across restart.
- **Renew:** the same key and request, at the same generation, with a later `not_after`. It takes the dedup path, raises the bound with `MAX` (never lowers it), and sends nothing.
- **Adoption:** a higher generation replaces the bound.

**4. Claim (CAS).** `claim_dispatch` (every step and continuation) and `claim_recovery` (Enter-only recovery) both add the predicate `fence_not_after IS NULL OR fence_not_after > now + skew + send_budget`.

**5. Frozen while expired.** A task past its bound keeps its execution `state`, gets `wait_reason=FENCE_EXPIRED`, and has no observation-driven transition and no input. After a renew or an adoption it resumes where it was. The view shows `fence.not_after` and `fence.expired`.

**6. Send deadline (F4).** Every timed send carries `deadline = not_after - skew`. It is checked:
- in the supervisor right before the send call, which returns `SEND_DEADLINE_PASSED` and `receipt NOT_SENT`;
- in core, inside the fenced tmux write itself (`TmuxClient.send_text_pinned` / `send_keys_pinned` call it after `load-buffer`, immediately before the fenced paste or key), for the **first actual** pane write of that send, whatever write path comes first (text, keys, or the Codex watchdog's injection), on the writing host's clock. That gives `SEND_DEADLINE_PASSED` with `sent=false` and `enter_sent=false`:
  - a write that writes nothing (the empty text of an Enter-only recovery) does not consume the check, so the recovery Enter is checked;
  - on the Codex watchdog path the check runs after the durable submission record, immediately before the injection;
  - a timed send without a pin is refused (`SEND_DEADLINE_REQUIRES_PIN`), never sent ungated;
  - the Enter after text that is already typed is not withheld, because withholding it would strand the text;
- on remote nodes, through the **new** endpoint `/send-pinned-deadline`. An old node answers 404, which becomes `PINNED_DEADLINE_UNSUPPORTED`, and the client never falls back to `/send-pinned`. A deadline without a pin is refused (`SEND_DEADLINE_REQUIRES_PIN`) and never silently dropped;
- for a timed recovery Enter, through the same deadline-carrying pinned path. The unpinned `activate` path is not used.

**7. Capability.** `pf-fence-v2` is advertised only when both flags are on.

## Safety condition, and what PF must do

PF D1 must mint generation g+1 only when `now >= fence_not_after(g) + G`, with `G >= 2*skew + send_budget`. Here `fence_not_after(g)` is the highest `expires_at` ever handed out for generation g; a release does not lower it.

If clock skew between PF, the controller and the node is at most `skew`, then:
- a deposed holder's last first-write happens before `not_after - skew` on the writer's clock;
- the successor's generation exists only after `not_after + G` on the PF clock.

The write windows therefore never overlap. PF must also renew in-flight keys before `not_after - skew - send_budget`, using the same key and request; renewing never sends.

## Defaults

| Setting | Default |
|---|---|
| `skew` | 5 s |
| `send_budget` | 25 s |
| `max_lease` | 3600 s |

These are constructor parameters of `DirectTaskSupervisor`.

## Limits

- **Clock skew must be bounded.** With an unbounded skew, a time bound cannot fence. That would need a per-write round trip to the authority.
- **The node HTTP timeout must be ≤ `send_budget`.**
- **The node's check runs on the node's clock.** That clock counts toward `skew`.
- **Gate-to-write pause must be ≤ `send_budget` (typed residual `F4_RESIDUAL_WRITE_PAUSE`).** The deadline is checked in the writing process right before it asks the tmux server for the fenced write; tmux cannot evaluate the time itself (`if-shell -F` does not expand time formats, verified on tmux 3.6). A write that starts at the deadline still lands before the successor can exist as long as the pause between the check and tmux executing the write is at most `send_budget`, because `G >= 2*skew + send_budget`. An unbounded pause (a process stopped for longer than `send_budget`) is not covered by a time-bound fence; closing it needs a write-time round trip to the authority, which is out of scope here.
- **v1 superseded parking is unchanged.** It still moves the state to `WAITING_INPUT/FENCE_SUPERSEDED`; v2's expiry parking keeps the state instead.

## F4 residual assessment (`F4_RESIDUAL_WRITE_PAUSE`), phase 5

**What the time bound actually protects.**
- Admission requires `now + skew + budget < not_after`. The node gate refuses the **first** pane write once `now >= not_after - skew` on the node's own clock.
- A successor mints g+1 only at `max(expires_at, not_after) + G`, where `G >= 2*skew + send_budget`.
- So a deposed holder's **gated first write** lands before the successor's first write, provided every write of the same send lands within `send_budget` after the gate.
- How long the controller→node HTTP call or the watchdog takes before the gate is **not** a safety input. A late send is refused at the gate (fail closed). It costs only liveness.

**Writes after the gate.**

| Write | How it is bounded |
|---|---|
| The first write (paste or keys) | Gated inside the fenced tmux write |
| Every later write of the same send (Enter, retry Enter, Escape+Enter), on any path | **Fenced at the point of write:** a write at or after `send_deadline + send_budget` on the node clock is withheld (`SEND_WINDOW_EXPIRED`, delivery UNKNOWN, never retried under the key). This is the guarantee, whatever the path or its timing. |
| Predicted window (advisory) | Codex verified path: `per_run_attempts * (watchdog timeout + poll)`; legacy path: settle + verify polls + Enter intervals. If it exceeds `TERMINAL_MCP_PF_FENCE_SEND_BUDGET` (default 25), the timed send is refused before any write (`SEND_WINDOW_EXCEEDS_BUDGET`), so a config that cannot fit strands no text |
| Background SubmissionSweeper Enters | **None** for supervised sends: `codex-pinned:` submissions are skipped, and recovery is the supervisor's fenced `claim_recovery`, which goes through the gate again |
| Supervisor recovery Enter (empty text + Enter) | Gated: the empty write does not consume the gate |

**Finding.** This repo's `config.yaml` sets `submit.codex.max_enter_attempts: 6`. That gives a window of 6 * (5.0 + 0.4) = **32.4 s > 25 s**, so timed sends to Codex panes are refused under that config.

**Go/no-go for enabling v2 on a node.** Choose one:
- set `submit.codex.max_enter_attempts <= 4`, which gives 21.6 s; or
- raise `TERMINAL_MCP_PF_FENCE_SEND_BUDGET` on the node **and** PF's `supervisor_receiver_send_budget_seconds`, and with them G.

Either way it is an admin config decision. No default was changed.

**Residual that remains (not claimed safe).** A whole-process pause (SIGSTOP, VM freeze or swap storm) that falls *between a write's own clock check and the tmux write itself* and lasts longer than the remaining window is not covered. That interval is microseconds of code, but an unbounded pause is still possible there. tmux cannot evaluate time at the write: `if-shell -F` has no clock, as checked on tmux 3.6. Closing that gap needs a per-write round trip to the authority, for example a lease check over the PF surface, which is a design change and out of scope here.

**Assumptions.**
- |clock skew| <= `skew` between PF and every node.
- No pause longer than `send_budget` between the gate and the writes of one send.
- Generic `terminal_turn send` and `send_keys` to the same pane are **not** fenced. That is by design (only supervised work is PF-owned), and operators must not hand-type into a PF-owned pane during a takeover.

## Rollback

Leave `TERMINAL_MCP_PF_FENCE_V2` unset, or revert. The new column is nullable, and rows without `not_after` keep v1 behaviour.
