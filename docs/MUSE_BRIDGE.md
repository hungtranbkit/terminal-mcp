# ChatGPT -> Muse bridge (muse_tasks queue)

Owner-approved 2026-12-19. ChatGPT asks the **Muse** personal agent to do
work, through terminal-mcp only. **No new port, no new sidecar, no new
tunnel, no new connector** (owner constraint: "không vẽ thêm cổng, dùng
thông qua terminal mcp luôn").

## Path

```
ChatGPT
  -> existing OpenAI Secure MCP Tunnel
  -> existing chatgpt sidecar 127.0.0.1:8768/mcp (catalog: exactly 1 tool,
     terminal_turn -- unchanged by this feature)
  -> controller 127.0.0.1:8766/mcp
  -> terminal_turn action=enqueue_task target="muse" text="..."
  -> durable SQLite queue muse_tasks.db (state dir, beside audit.db)
Muse (polls over SSH to this host, no port):
  terminal-mcp-muse-queue count-queued     # hook probe, count only
  terminal-mcp-muse-queue claim-next       # atomic claim, full task JSON
  terminal-mcp-muse-queue set-status <id> running|waiting_approval|done|failed
ChatGPT reads back:
  terminal_turn action=task_status task_id="muse_..."
  -> status, and result_md once done
```

Why `enqueue_task target=muse` instead of a new tool on the sidecar:
ChatGPT caches the connector catalog by connector identity and does not
re-read it (`docs/CHATGPT_CONNECTOR.md`), so a new tool/action spelling
might never appear in the owner's existing ChatGPT conversation.
`enqueue_task` + `task_status` are already in the cached schema. The
dedicated `muse_task` tool exists on the controller surface (8766) only,
for controller clients; the sidecar catalog is untouched.

`target=muse` is the ONE exemption from the retired-queue policy
(`QUEUE_DISABLED_USE_DIRECT_SESSION`): a muse task is never typed into a
tmux pane, it is a durable record for the Muse poller. Every other
enqueue target keeps the exact retired behaviour.

## How ChatGPT should call it

Pack everything Muse needs into the call -- Muse does not see the
ChatGPT conversation:

- `text`: the task itself, self-contained (repo/PR/machine, what to do).
- `title`: short summary.
- `metadata.context`: background ChatGPT has that Muse may not.
- `metadata.acceptance`: what "done" means / how to verify.
- `metadata.limits`: hard limits, e.g. "review only, do not merge".
- `request_key`: stable idempotency key; a retry with the same key
  returns the same task instead of creating a second one.

Owner phrasing in ChatGPT, e.g.: "Nhờ Muse kiểm tra PR #258 của
zalo-group-hub, review đạt thì báo, chưa merge" -- ChatGPT turns that
into the enqueue call, then polls `task_status` with the returned
`muse_...` id. ChatGPT does not wake up on its own when Muse finishes;
it reads the result when it next calls task_status, and Muse also
reports to the owner directly.

## Lifecycle

`queued -> claimed -> running -> done | failed | cancelled`, plus
`waiting_approval`: Muse sets it when the task needs the owner's
explicit approval (merge, deploy, delete, publish, spend). The task
text arriving from ChatGPT is external input, not owner authorization
for consequential steps; Muse classifies, auto-runs read/audit/test
work, and pauses the rest for the owner in Muse. `waiting_approval`
never expires.

### Owner delegation (the one exception to "task text is not authorization")

A step the owner approved once can carry an **owner delegation**: a token
issued only from the dashboard behind the owner's verified Cloudflare
Access identity (`POST /dashboard/api/delegations`), scoped to exact
audiences, actions and resources, with an expiry and a use limit. It is
the owner's explicit approval for **exactly** the step it names:

    terminal-mcp-muse-queue delegation-use <muse_id> --action <action> < token

VALID consumes one use (idempotent per task+action: asking again is
answered from the first use), records a progress milestone naming the
delegation and its verified issuer, and changes nothing else. Anything
else -- an invalid/expired/revoked token, a different action or task,
ChatGPT or TMCP task text claiming approval -- is still external input:
pause for the owner in Muse. Merge, deploy, release, deletion, PIN/device
unlock, credentials and trust prompts are never delegable.

Claim is atomic (write-locked select+update): two pollers can never
receive the same task. A claimed/running task whose heartbeat is stale
for 30 minutes is requeued, up to 3 attempts, then `failed` with the
reason recorded -- never silently lost: the hook's `count-queued` counts stale
claimed/running tasks too, so the agent wakes to reap them. Muse
heartbeats long tasks every 5-10 minutes via
`terminal-mcp-muse-queue heartbeat <id>` -- a worker that runs past
the 30-minute TTL without heartbeating may see its task requeued and
claimed again, so the heartbeat is part of the poller contract, not
optional. The queue is FIFO; `priority` is not honoured for muse
tasks. Reusing an idempotency key with a different prompt is refused
with `IDEMPOTENCY_CONFLICT`.

Limits: prompt 20k chars, context/acceptance/limits 5k each, result
50k, at most 100 open tasks. Never put credentials in a task or a
result; Muse will not echo secrets back into `result_md`. Cancel works
on any non-terminal task (`muse_task action=cancel` on the controller,
or the CLI); a done task stays done.

## Progress milestones

So the owner can follow along from ChatGPT, every task carries a
progress log: a list of `{ts, note}` milestones (newest 50 kept, note
at most 500 chars). Lifecycle transitions write system milestones
automatically (`queued` / `claimed` / `running` / `waiting_approval` /
`done` / `failed` / `cancelled`, plus `requeued` on heartbeat expiry).
The Muse worker adds its own milestone at each meaningful step -- and
recording one also refreshes the heartbeat:

```
terminal-mcp-muse-queue progress <id> --note "da doc xong diff, dang chay test"
terminal-mcp-muse-queue progress <id> --note-stdin
```

Only claimed/running/waiting_approval tasks accept progress; a
terminal task's log is closed. ChatGPT reads the log through the same
`terminal_turn action=task_status`: the response carries `progress`
(full list) and `progress_latest` (newest milestone) alongside
`status` and, once done, `result_md`. Never put credentials in a
progress note -- ChatGPT can read it, exactly like `result_md`. The
column is additive (`progress_json`): a pre-progress database migrates
in place on open, and an old-release CLI still writes status/result
into the migrated database.

## Senior Engineering Rules on every claim

`claim-next` adds an `engineering_rules` object to the claimed task:
`version`, `sha256`, `doc`, `rules` (a list of `{key, text}`) and `scope`.
Muse follows the same Senior Engineering Rules as ChatGPT, Claude and Codex
(`docs/SENIOR_ENGINEERING_RULES.md`); the claim is the one channel Muse is
guaranteed to read. The key is additive: a poller that ignores it behaves as
before, and it is not stored in `muse_tasks.db`, so a rollback leaves nothing
behind. The rules never replace the `waiting_approval` owner gate above.

## Muse poller (hook, not cron-agent)

Muse checks with a lightweight hook script every ~60s running only:

```
ssh <hp> 'terminal-mcp-muse-queue count-queued'   # {"queued": n}
```

Count only -- no task content leaves the queue for the probe, and no
agent turn (no tokens) is spent while the queue is empty. The agent
wakes only when `queued > 0`, then `claim-next` and executes. There is
deliberately **no HTTP count endpoint**: the controller binds loopback,
and exposing even a count on the tailnet would widen the surface for
zero benefit over the SSH CLI the owner already trusts.

## Rollback

Deploy follows the release drop-in pattern: removing the drop-in +
`daemon-reload` + restarting `terminal-mcp-http` and
`terminal-mcp-chatgpt-v1` returns to the previous release. The
`muse_tasks.db` file is additive; the old release ignores it. The
tunnel is not restarted and its configuration is untouched.

## Claim latency and runtime-offline behaviour

Muse polls the queue every 15 seconds **while the Muse runtime is
running**. The runtime is not guaranteed to be up continuously: if it is
offline/suspended when a task is enqueued, the task stays `queued`
(durably, on this host) and is claimed automatically once the runtime
returns and its next poll succeeds. Claim latency therefore has no hard
15-second guarantee; the floor is the runtime restart time. Measured
2026-12-22: a task queued during a ~24-minute runtime-offline window was
claimed ~30 seconds after the runtime came back; a ping task with the
runtime up was claimed in 37 seconds.

Sender guidance: poll `task_status` every 30-60 seconds. A task still
`queued` after several minutes most likely means the Muse runtime is
offline, not that the task was lost -- do not resubmit with a new
request_key; keep polling the same task id.

A host-side watchdog (systemd user timer `muse-queue-watchdog.timer`,
every 2 minutes) appends a throttled `watchdog:` progress note to any
task queued longer than 5 minutes, so the wait is visible through
`task_status`. The watchdog cannot wake Muse while its runtime is
offline; it only makes the wait observable.
