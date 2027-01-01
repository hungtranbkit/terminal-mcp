# TokenGuard V1 — measuring and cutting what MCP calls cost a client model

## What is measured

| Quantity | Where | Label |
|---|---|---|
| Request / response payload chars and bytes, per tool call | `tool_metrics` (`tool_calls.db`, new columns `req_chars`, `resp_chars`, `resp_bytes`): request = arguments the client sent (compact JSON, parameters left at their default not counted); response = the text the client model receives (the MCP SDK's `to_json(indent=2)`) | measured |
| Tool calls, errors, latency (p50/p95/mean) | `tool_metrics` (existing) | measured |
| Tokens | `chars / 4` of request + response JSON | **estimated** — never called "actual" |
| Actual tokens | only where a provider reports usage; the MCP tool path has none | `actual_tokens: null` + reason |
| Context growth | estimated tokens one call adds to the client context; per-conversation totals are not observable server-side | estimated |

Privacy: only numbers are stored — never payload text, pane output, prompts or
secrets. Reports aggregate by day / ISO week / month and leave session names out.
Retention: raw rows older than `TERMINAL_MCP_TOOL_METRICS_RETENTION_DAYS`
(default 400, clamped 1–3650) are deleted, at most once an hour, inside the
normal `record()` path (no timer).

```
python -m terminal_mcp.tokenguard report --period day   --buckets 7  [--markdown]
python -m terminal_mcp.tokenguard report --period week  --buckets 4
python -m terminal_mcp.tokenguard report --period month --buckets 12
```

## Adaptive routing (Code Mode `batch` / `workflow_run`)

Per operation, the server picks the cheapest safe form; it never makes an extra call:

* **unchanged** — the op equals the client's previous digest → `{unchanged: true}`;
* **rows** (compact form only, below) — a multi-row `inspect` / `task_batch_status`
  op where only some rows changed → only those rows (others
  `{target|task_id, unchanged: true}`);
* **full** — first sight, every row changed, or any doubt;
* **fallback** — any routing error → the full answer.

Blockers are **always** returned in full. The check scans the whole op answer
(pane text excluded): a blocker state (`WAITING_INPUT`, `WAITING_APPROVAL`,
`BLOCKED`, `STUCK_COMPOSER`, `DISPATCH_UNCERTAIN`, `FAILED`, `ERROR`, `NEEDS_*`,
`RECOVERY_REQUIRED`, `OFFLINE`, `UNREACHABLE`, and the queue's `PAUSED` /
`WAITING_SESSION` / `DELIVERY_UNKNOWN`, `DEGRADED`, `POST_COMPLETION_ADVISORY`) under `state` / `status` / `task_state` / `lifecycle_state`,
`input_required: true`, `requires_user_action: true`, an `attention_state` other
than `NONE`, a `health_state` other than `EXECUTION_OK`, or a non-empty
`error` / `tail_error` / `last_error` / `dispatch_blocker` anywhere in it. It is
deliberately broad: a false positive only sends that op in full. A pane whose
state is only `UNKNOWN` (for example a dead pane) is not a blocker by itself:
it is still re-sent whenever it changes.

**Compact form** — `args.since_etag` (null on the first call) replaces the digest
map in both directions with one short etag and enables row-level delta. The
etag names an immutable, content-addressed map in a bounded in-memory cache
(1024 entries, 24 h), so a lost answer cannot hide a change and an unknown etag
simply means full answers. Callers using `args.since` keep the earlier shape
(whole-op delta) — only the blocker rule is new for them.

## A/B/C on identical snapshots

`terminal_mcp/tokenguard_abc.py` replays the same check three ways through the
real `turn()` on one in-memory snapshot per round — A per-item calls, B the best
existing batched calls, C one `workflow_run` with `since_etag` — and gates each
round: A rows == B rows, C reconstructed == B, C complete (status OK, every op
delivered), and every blocker visible in C — judged by the gate's own text scan
of B's answer, independent of the router's classifier. A reads full task records
(`task_status`); B and C read the production 5-field projection
(`task_batch_status`): the A/B gate compares A projected to those fields, and the
C-vs-A figure therefore includes fields C does not return. The live runner also counts, per
cycle, replayed B reads that differ from the live answers (`replay_mismatch`);
a non-zero count means the replay is not faithful for that cycle. C is replayed on a
simulated clock advanced by each read's live latency, so Code Mode's 12 s batch
budget skips what production would (conservatively: live latencies include loopback HTTP overhead); a skipped op is charged as a
follow-up plain read (one more call and its chars; `c_budget_cut`).
Offline: `python -m scripts.benchmark.tokenguard_abc_bench FIXTURE` (idle /
partial / all-active plan).

## 24 h production measurement plan (release owner runs it)

1. **Prerequisite:** this change deployed by the release owner (the telemetry
   columns fill from then on; nothing is backfilled).
2. **Run** on the controller host, from the deployed release, as the service
   user, capped and niced:
   ```
   systemd-run --user --scope -p MemoryMax=256M -p CPUQuota=20% nice -n 10 \
     python -m scripts.benchmark.tokenguard_live_runner --out <private dir> \
       --prefix zgh- --interval 900 --duration 86400 --tasks-db <direct_tasks.db>
   ```
   * per 15-minute cycle, plain read-only `terminal_turn` calls: `list_sessions`,
     ONE `inspect targets=[...]` (default ≤ 8 panes, `--max-sessions`, hard cap
     25) and `task_status` per running task (≤ 5) — 2–7 calls per cycle,
     ~190–670 per 24 h, plus one `list_sessions` at start. Separate calls, so no
     batch budget can cut a snapshot short (measured on the production
     controller: inspect of 3 remote panes ~6–9 s). No input, no
     session/task/workflow writes, no model or paid API calls;
   * persists numbers only (chmod 600): `cycles.jsonl`, `summary.json`, `summary.md`.
3. **Abort** (SIGTERM; the runner writes its summary and exits) if a cycle
   call exceeds 10 s p50, any ZGH lane reports interference, or the host is
   under pressure. Nothing to roll back: the runner holds no state on the server.
4. **Report** after 24 h: runner `summary.md` (A/B/C by observed scenario, gates)
   plus `python -m terminal_mcp.tokenguard report --period day --buckets 2`
   (both UTC days the run spans; all terminal_turn traffic including the
   runner's own reads, which its summary counts).
5. **Rollback of the change itself:** redeploy the previous release. The new
   telemetry columns are additive and ignored by older code.
