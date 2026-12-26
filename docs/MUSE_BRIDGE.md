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

## Muse lane status (/dashboard/activity)

Owner decision 2026-12-24: one board, `/dashboard/activity` ("Tổng hợp"),
shows what needs the owner, what is running, what is waiting and what just
finished across Muse tasks, live sessions and recent queue rows. Muse adds
**lanes**: one row per line of work it is driving (a chat, a PR, a rollout),
stored in the same `muse_tasks.db` (table `muse_lanes`, additive -- an
older release ignores it). Muse pushes status over the same SSH, no port:

```
ssh <hp> 'terminal-mcp-muse-queue lane-upsert --id pr-210 --status running \
  --title "SpecGuard round 12" --chat muse-main --stage review \
  --next-step "chờ CI xanh rồi merge" \
  --chat-id 3f2a9c1e-5b7d-4e8f-9a01-23456789abcd'
ssh <hp> 'terminal-mcp-muse-queue lane-upsert --id pr-210 \
  --status waiting_approval --blocker "cần anh duyệt merge"'
ssh <hp> 'terminal-mcp-muse-queue lane-upsert --id pr-210 --status done --blocker ""'
ssh <hp> 'terminal-mcp-muse-queue lane-list --limit 20'
```

If the entry point is not on PATH, the same CLI runs from the release
directory as `python3 -m terminal_mcp.muse_queue_cli lane-upsert ...`.

- `--status`: `running | waiting_approval | blocked | done` (anything else
  is refused with `INVALID_ARGUMENT`). `waiting_approval`/`blocked` put the
  lane in "Cần anh chốt".
- Upsert keeps `created_at`; every call refreshes the heartbeat. An omitted
  field keeps its stored value; `--blocker ""` / `--next-step ""` clear it.
- `--chat-id`: which Muse chat is running the lane, so the lane card gets
  a **"↗ Mở chat Muse"** button. A chat/thread UUID (any case; stored
  canonical lowercase) links to `hatch://thread/<uuid>`; the literal
  `main` (or the main chat's own UUID) links to `hatch://chat`. Anything
  else (a URL, free text) is refused with `INVALID_ARGUMENT` and nothing is
  written. Omitted keeps the stored value; `--chat-id ""` clears it (no
  button). The board re-validates on read, so a hand-edited bad value just
  shows no button. An existing `muse_lanes` table gains the `chat_id`
  column in place on first open (old rows: no chat_id, no button).
- **Stale after 15 minutes**: a `running` lane whose last upsert is older
  than 15 minutes is shown under "Đang chờ" with a `stale` badge, never as
  running. Muse must re-upsert (even unchanged) at least every ~10 minutes
  while a lane is genuinely active.
- Output is one JSON object (`{"lane": ...}` / `{"lanes": [...]}`), like
  every other subcommand. Do not put credentials in lane text: anyone who
  can read the dashboard sees title/chat/blocker/next_step; stage and
  detail are shown to operator/owner only.

## Owner decisions from the board ("Chốt làm" / "Chốt không làm")

Every card in "Cần anh chốt" that is a Muse task in `waiting_approval` or a
Muse lane in `waiting_approval`/`blocked` carries two buttons and a short
note (max 500 chars). A click is `POST /dashboard/api/activity/decision`
behind the dashboard's existing mutation guard (mutations enabled +
same-origin CSRF check + Cloudflare Access verification) and the
operator/owner role check; the decider recorded is the **verified Access
identity**, never a value in the request. It writes one row to table
`owner_decisions` in the same `muse_tasks.db` (additive; an older release
ignores it): kind (`task`/`lane`), id, `approve`/`reject`, note, time,
decided_by, the card's status/title at decision time.

At most one **pending** decision per card: a double click or a resend --
even one asking the opposite -- returns the first decision unchanged. The
card then shows "Anh đã chốt: làm/không làm lúc HH:MM" and the buttons go
away.

**A decided card is never shown as undecided** (owner 2026-12-26: "đã chốt
thì ẩn nút, hiện trạng thái đang chờ gì"). A task/lane still in a
decidable status whose current question already has a decision moves from
"Cần anh chốt" to **"Đang chờ"**, without buttons, showing when and how it
was decided ("Anh đã chốt: … lúc HH:MM" / "Đã auto chốt lúc HH:MM theo ủy
quyền của anh", "· Muse đã xử lý" once acked) and a `wait_reason`:

| State | wait_reason |
|---|---|
| decision pending (Muse not acked yet) | "Đã chốt — đang chờ Muse xử lý" (+ " · bước tiếp: <next_step>" for operator tier) |
| acked; blocker/next_step/stage mentions bundle / cổng quyền | "Đã chốt — đang chờ xác nhận bundle trong Muse" |
| acked; mentions bằng chứng / report / báo cáo / verify / nghiệm thu | "Đã chốt — đang chờ bằng chứng/báo cáo" |
| acked; mentions chốt riêng / ngoài trang | "Đã chốt — đang chờ chốt riêng trong Muse" |
| acked; otherwise | "Đã chốt — đang chờ: <next_step>", else "Đã chốt — đang chờ xử lý: <blocker/approval_note>", else "Đã chốt — đang chờ Muse cập nhật trạng thái" |

Below operator tier the acked reason is always the generic last one (no
blocker/next_step text). "Current question" = a pending decision (any
fingerprint), or an acked, non-withdrawn one whose fingerprint (see Auto
chốt below; computed from the raw row, not the clipped card text) equals
the card's now; a legacy row with no fingerprint matches on the
status + title it recorded. Failed tasks and sessions waiting for input
stay in "Cần anh chốt" as before.

**Muse sync loop** (on each poll, alongside `count-queued`):

```
ssh <hp> 'terminal-mcp-muse-queue decisions-list --json'   # pending, oldest first
#   {"decisions": [{"id": "dec_...", "card_kind": "task", "ref_id": "muse_...",
#                   "decision": "approve", "note": "...", "decided_by": "...",
#                   "decided_at": "...", "card_status": "waiting_approval", ...}]}
# ... act on each decision ...
ssh <hp> 'terminal-mcp-muse-queue decisions-ack --id dec_... --note "đã merge PR 300"'
```

- A decision is the owner's chốt for **exactly the item on that card**
  (`card_kind` + `ref_id`) and the question it was paused on -- `approve`:
  do the step it was waiting for; `reject`: do not do it (cancel the task /
  close or re-plan the lane and say so). It authorizes nothing else and
  never carries over to another task, lane or later step. The note is the
  owner's instruction for that step; it is not a credential.
- After acting, move the task/lane on (`set-status`, `lane-upsert`) **then**
  `decisions-ack`. Ack is idempotent (`already_acked: true` on repeat) and
  keeps the first ack's time/note. `decisions-list --all` includes acked
  decisions for history.
- Once acked, the card stays in "Đang chờ" while it waits on the same
  question; `POST .../decision` for it (e.g. from a stale tab) returns the
  existing decision with `created: false` and writes nothing -- a decision
  is never duplicated or reversed this way. Only a **new question** (the
  fingerprint changed: status, blocker/approval_note or title), or a
  withdrawn auto decision, puts the card back in "Cần anh chốt" with the
  buttons (and, with auto chốt on, it is auto-chốt'd again at once).

## Auto chốt (owner delegation 2026-12-25)

Owner, 2026-12-25 11:28, verbatim: "mấy cái cần anh chốt có thể auto chốt
không, chứ nhieu khi ko theo kip het, gio auto het di". From then on the
"Cần anh chốt" cards are approved automatically; the owner no longer has
to click. **Auto chốt is ON by default** (old and new DBs alike).

What it does:

- An eligible card -- Muse task `waiting_approval`, Muse lane
  `waiting_approval`/`blocked` -- with no pending decision gets one
  `approve` row in `owner_decisions` with `source=auto`,
  `decided_by="auto (ủy quyền chủ 25/12/2026)"`, note
  `"Auto chốt theo ủy quyền chủ 25/12/2026 — lúc <UTC ISO time>"` and the
  usual decided_at/card_status/card_title. The card shows "Đã auto chốt lúc
  HH:MM theo ủy quyền của anh" instead of the buttons. Muse handles it
  exactly like a click (same sync loop, same scope, same ack).
- **Not** auto: failed tasks (they never become "làm"), sessions waiting
  for input (the card keeps saying a person must type), and any card that
  already has a pending decision. Manual decisions are never overwritten
  or overturned.
- **No repeat for the same question.** Each decision (manual or auto)
  stores a fingerprint of the card: kind + status + blocker (lane) /
  approval_note (task) + title -- not stage/next_step/heartbeat. After
  Muse acks, a card still waiting on the same fingerprint is not auto-chốt'd
  again and stays in "Đang chờ" without buttons. A real change of
  blocker/approval_note (or title/status) is a new question and is
  auto-chốt'd again. Decisions recorded before this feature were given the
  fingerprint of their card's state at migration time.
- **Where the sweep runs** (no dependency on the page being open): every
  build of the board payload (`GET /dashboard/api/activity`) and every
  `decisions-list` (the 10-minute Muse sync loop). It is idempotent under
  concurrency (write lock + the pending unique index).

Switching it off / on:

- On the page: the "Auto chốt: Bật/Tắt" switch at the top of
  `/dashboard/activity` -> `POST /dashboard/api/activity/auto-decision`
  `{"enabled": false|true}`, same guard stack, operator/owner role and
  audit (`activity_auto_decision`) as the decision POST.
- Over SSH: `terminal-mcp-muse-queue auto-decision` prints the state;
  `auto-decision --set off|on [--by NAME]` switches it.
- **Off**: no new auto decisions; the manual buttons come back; every
  auto decision still pending (Muse has not acked it) is **withdrawn** --
  `withdrawn_at` set and closed (`acked_by=auto-off`, ack_note says why),
  never deleted. Muse must not act on a withdrawn decision:
  `decisions-list` no longer returns it, and `decisions-ack` on it answers
  `"withdrawn": true`.
- **On** again: sweeps immediately; a card whose auto decision was
  withdrawn is auto-chốt'd again. The setting is durable (`muse_settings`
  table in `muse_tasks.db`).

`decisions-list` output now also carries `auto_decision` (state),
`auto_created` (ids created by this call's sweep) and each decision's
`source` / `auto` / `withdrawn`.

Limits -- auto chốt replaces **only the owner's DUYỆT click on this
page**. It does not bypass the Muse runtime's own approval prompts, risk
gates, credential/PIN requests, or any chốt the owner gives outside this
page; it authorizes nothing beyond the step the card was paused on, the
same scope as a manual "Chốt làm".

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
