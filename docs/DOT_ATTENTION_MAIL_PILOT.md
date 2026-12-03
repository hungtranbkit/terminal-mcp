# Admin Inbox / Dot attention-mail pilot (ChatGPT-first)

Status 2026-12-03, branch `feat/dot-attention-mail-pilot-20261203`, based on origin/main `1c36944`. Delivery-safety hardening is on `agent/claude/dot-pr162-hardening`, on top of head `c9fca431` (see "Verification: delivery-safety hardening").

- **Done:** implemented, and the acceptance run passed on the HP controller using an isolated fixture.
- **Default:** OFF.
- **Not done:** not wired into any running service, no timer installed, not deployed, and **no real e-mail sent** (see "Real mail" below).

## What it is
`terminal_mcp/dot_attention.py` turns trustworthy "a human is needed" transitions into one filtered event each, held in a durable outbox, which is also the **Admin Inbox**. It offers two read paths:

1. **Admin Inbox CLI (local only today):**
   - `python -m terminal_mcp.dot_attention inbox [--all]`, run on the controller by an operator.
   - It returns open items, P0 first, as filtered JSON.
   - **Gap: ChatGPT cannot poll it through the contract yet.** `terminal_turn` has no inbox action. Its vocabulary is `compact_tools.TURN_ACTIONS` (pane actions such as `inspect`/`send`, handler actions and `headless_*`), and none of them reads `dot_attention`.
     - Typing the CLI into a shell pane through `send` is not a supported path. It is free-form pane input, and the sensitive-input guards apply to it.
     - The follow-up, not done here, is a **read-only** `dot_inbox` handler action in `compact_tools.py`. It would return `Outbox.inbox()`, behind the existing connector's authorization, with no write or confirm action.
     - No public endpoint, webhook or callback is opened for this. None is assumed for ChatGPT or Dot.
2. **Mail:** one mail per event. Delivery goes to the local fake sink, or to SMTP with a hard send budget (default 1).
   - Dot is expected to filter Gmail on **From = the fixed, authenticated sender** AND the **Subject prefix `[TMCP-DOT] `**.
   - Dot has no generic webhook and none is assumed.
   - **Dot's receipt has NOT been observed.** Until Dot shows a receipt, nobody may claim that Dot received an event.

## Event sources (read-only `mode=ro`; never the terminal tail)

| Event | Source | Priority |
|---|---|---|
| NEEDS_ADMIN_ACTION | pending `work_approvals` with kind in {auth_required, login_required, credential, credential_change, secret, access, admin_action, manual_action} | **P0** |
| NEEDS_ADMIN_APPROVAL | any other pending `work_approvals` kind | P1 |
| NEEDS_INPUT | `direct_tasks` WAITING_INPUT with wait_reason SESSION_INPUT / SESSION_INPUT_BEFORE_DISPATCH | P2 |

- **AUTH_REQUIRED** enters through the official gate: `work_request_approval(kind="auth_required")`.
- The pane-text classifier `CODEX_AUTH_REQUIRED` (lifecycle.py) is deliberately **not** a source. It infers its state from the terminal tail.
- The same applies to the agent-written `TMCP-BLOCKED` reason.
- These produce nothing:
  - the run states IDLE and RUNNING;
  - the WAITING_INPUT reasons AWAITING_EXPLICIT_COMPLETION, EXPLICIT_RESUME_REQUIRED, POST_COMPLETION_ADVISORY and TARGET_BUSY.

## Guarantees (preserve)
- **Allowlist:** exactly ONE `{node, session}` pair receives mail.
  - With `watch_all=true`, every other well-formed session is recorded in the inbox as `INBOX_ONLY` and is never mailed.
- **Event ID:** `dot_` + sha256(source|row id|state|episode)[:32].
  - Episodes are persisted. Re-scans, retries and process restarts give one event, and re-entering attention gives a new event.
  - Each mail carries a `Message-ID` and an `X-TMCP-Event-Id` header with that ID.
- **Resolved:**
  - When the row leaves attention, the event gets `resolved_at` and the inbox shows `RESOLVED`.
  - An event resolved before delivery becomes `RESOLVED_BEFORE_SEND` and is never mailed.
  - An unreadable source never resolves anything.
- **Delivery: at most once per event. Exactly-once is NOT promised.**
  - SMTP cannot give exactly-once: the server can accept a message and the reply can still be lost. **`event_id` is the dedup key** for every receiver (the `X-TMCP-Event-Id` and `Message-ID` headers). Dot must drop a second mail with an event ID it has seen.
  - **Atomic claim.** A worker takes one row in a single `BEGIN IMMEDIATE` transaction. The transaction:
    - checks that the row is PENDING, unresolved and due;
    - checks the budget, counting SENT + SENDING + UNCERTAIN rows;
    - moves the row to `SENDING` with a random claim token.

    Any number of concurrent `deliver`/`tick`/`run` processes therefore send each event at most once and cannot overrun `send_budget`. Before this fix, `due()` read PENDING rows and the send happened before `mark_sent`. Two workers could then both send the same event and both pass the budget check (regressions in `tests/test_dot_delivery_safety.py`).
  - **Outcome classes:**

    | What happened | New status | Retried? |
    |---|---|---|
    | 250 to the end of DATA (QUIT failing afterwards is ignored) | `SENT` | no |
    | Failure before DATA (connect, STARTTLS, AUTH, MAIL, RCPT), or a negative reply to DATA | `PENDING` with backoff, `DEAD` after 5 attempts | yes, this is the only retried class |
    | Timeout, disconnect or reset while DATA is in flight; any unclassified sink error | `UNCERTAIN` | **never automatically** |
    | Crash or kill with the row in `SENDING`, lease 300 s expired | `UNCERTAIN` (`last_error=LEASE_EXPIRED`) | **never automatically** |

  - **UNCERTAIN uses budget.** An operator searches the admin inbox for the event ID, then runs `confirm --event-id <id> --outcome sent|not_sent`. Only `not_sent` requeues the event, and an item that was resolved meanwhile becomes `RESOLVED_BEFORE_SEND`. `confirm` refuses (exit 1) any row that is not UNCERTAIN.
  - Backoff is exponential from 30 s, capped at 900 s. There are at most 20 deliveries per tick, P0 first.
  - `send_budget` is 0..5 (default 1) for real SMTP sends over the outbox's life. Rows refused by it become `BUDGET_EXHAUSTED`.
  - `last_error` stores an exception class name or a fixed code only, never a server reply.
  - Resolution is re-checked inside the claim. An item resolved after a worker read `due()` is never sent.
- **Template-only text:**
  - Summary and action come from fixed templates per state (`STATE_TEMPLATES`).
  - The requester-written approval `summary` is **never forwarded**, not even filtered. It stays in the official Work page.
  - The reason code is the approval kind only if it is in `ADMIN_ACTION_KINDS` or `KNOWN_APPROVAL_KINDS`; any other agent-chosen kind is sent as `other`.
  - Task and work IDs must match the ID pattern, or the row is skipped.
  - No credential, log, pane text or store free text is put in a mail or in the inbox.
- **Redaction (defence in depth):**
  - Only allowlisted payload fields are kept.
  - `redact_text` runs on the text, then URLs, e-mail addresses, key=value / key: value pairs and digit runs of 4 or more are removed. Text is clipped to 160 characters.
  - The only link is `https://<controller_host>/dashboard/work`. It is validated when built and again when the mail is rendered.
  - The SMTP password is read from an owner-installed file at send time and is never stored or logged.
- **SMTP config:** a non-local SMTP host requires STARTTLS. A username requires a password file. Sinks other than `fake` and `smtp` are refused.
- **Load:**
  - One indexed SELECT per store per tick, with no pane probes.
  - `run --interval S --max-ticks N` is bounded, with an interval floor of 5 s.
  - On HP the scans covered all 480 task rows and every approval at ≤2.5 ms each, with ~26 MB RSS.

## Config (JSON; `--config` or `TMCP_DOT_MAIL_CONFIG`)
```json
{"enabled": true, "allowlist": [{"node": "hp-linux", "session": "<test session>"}],
 "local_node": "hp-linux", "mail_from": "<fixed sender>", "mail_to": "<admin inbox>",
 "controller_host": "<dashboard host or empty>", "watch_all": false,
 "sink": "fake", "sink_dir": "<dir>", "state_dir": "<dir>",
 "smtp_host": "", "smtp_port": 587, "smtp_starttls": true,
 "smtp_username": "", "smtp_password_file": "", "send_budget": 1}
```

## Verification: delivery-safety hardening (NEC1, 2026-12-03)
Branch `agent/claude/dot-pr162-hardening`, on top of PR #162 head `c9fca431`.

- `tests/test_dot_attention.py` + `tests/test_dot_delivery_safety.py`: **66 passed**.
  - Changed existing test: `FlakySink` now raises `DeliveryNotSent`, because a bare `ConnectionError` from an unknown sink is now UNCERTAIN.
- **The regressions fail on `c9fca431`** (6 of the 7 race/ambiguity/template tests):
  - Two interleaved workers sent one event twice.
  - Two threads against the mock SMTP produced 6 receipts for 3 events.
  - A dropped reply after DATA was not UNCERTAIN.
  - A crash left the row PENDING, to be resent.
  - The free approval summary reached the mail.
- **Acceptance through the real CLI** (`scripts/dot_pilot_acceptance.py --node nec1`): **27/27**. Added checks:
  - 4 concurrent `deliver` processes with budget 1 and 2 due events: exactly 1 receipt, statuses `SENT` and `BUDGET_EXHAUSTED`.
  - Mock drops the connection after storing the message: `UNCERTAIN`, not retried on two later `deliver` runs, one receipt per event.
  - `confirm` refuses without arguments and settles the UNCERTAIN event.
  - The free summary does not reach the mail or the inbox.
- **Runbook rehearsal on NEC1:** `dot_synthetic_event.py`, then `tick` ×2 and `status` against `scripts/dot_mock_smtp.py` as a separate process.
  - Result: 1 receipt, the second tick sent nothing, and `X-TMCP-Event-Id` equals the outbox ID.
- Nothing left 127.0.0.1. No credential was installed. No real mail was sent, and nothing was deployed or restarted.

## Verification (2026-12-03, earlier)
- `tests/test_dot_attention.py`: **43 passed** on Dell and **43 passed** on HP. The HP run used the controller's venv Python and an isolated copy of the branch tree.
  - New coverage: AUTH_REQUIRED as P0, resolved status, resolved-before-send, restart persistence of open and resolved episodes, outbox migration, watch_all inbox-only, the bounded run loop, the SMTP sink against a localhost mock, a 451 failure then retry, the send budget, SMTP unreachable, SMTP config guards, the password never persisted, and the CLI inbox.
- **Acceptance** `scripts/dot_pilot_acceptance.py`: **20/20** on HP.
  - It runs through the real CLI, with each call a new process. The fixture stores are built with the real store classes, and SMTP is a mock on 127.0.0.1.
  - Checks:
    - default OFF;
    - WAITING_INPUT gives NEEDS_INPUT P2;
    - AUTH_REQUIRED gives NEEDS_ADMIN_ACTION P0;
    - mismatched session and idle states stay silent;
    - dedup holds across restarts;
    - redaction lets none of 5 fake secrets leak;
    - the official link is the only link;
    - resolved status is recorded;
    - re-entry produces a new event ID;
    - a 451 failure is recorded by class only, then retried;
    - exactly one mock receipt arrives and its event ID matches;
    - the send budget caps sends.
- **Live read-only watch on HP's real stores:** 3 ticks, 0 attention items (3 tasks RUNNING), 0 mails, scans ≤2.5 ms.
- **Mutation check** (earlier version): 6 deliberate code mutations, each caught by at least one test.

## Acceptance runbook
```
# on the controller, in an isolated directory (never the release checkout)
git archive <branch> terminal_mcp scripts tests/test_dot_attention.py tests/conftest.py pyproject.toml | tar -x -C $DIR
cd $DIR && PYTHONPATH=$DIR $VENV/bin/python -m pytest -q -o addopts= tests/test_dot_attention.py
PYTHONPATH=$DIR $VENV/bin/python scripts/dot_pilot_acceptance.py --root $DIR/acceptance-<ts> --node <node>
# live, read-only coverage/load check (allowlist a session that does not exist -> no mail)
PYTHONPATH=$DIR $VENV/bin/python -m terminal_mcp.dot_attention run --interval 5 --max-ticks 3 --config live.json
```

## Runbook: Dot accepts exactly ONE synthetic event (NOT done; needs owner steps first)
Do not start until **all** of the preconditions hold. Every step is reversible, and no step touches the live task or work stores.

**Preconditions (owner, not an agent):**
1. A safe sender is confirmed.
   - It is a dedicated sender account, and its SPF/DKIM have been checked by a test from the owner's own client.
   - The owner installs its credential in a 0600 file on the controller (`smtp_password_file`). Agents never see, collect or copy it.
2. The owner confirms that `mail_to` is their OWN admin inbox, that Dot's filter is **From = that sender AND Subject prefix `[TMCP-DOT] `**, and that Dot dedups on `X-TMCP-Event-Id`.
3. This branch is reviewed. The race/UNCERTAIN fixes must be present: check that `python -m terminal_mcp.dot_attention --help` lists `confirm`.

**Steps** (on the controller, in a new isolated directory `$D`, never the release checkout; `$PY` is the controller venv's Python with `PYTHONPATH` set to the extracted tree):
```
# 1. one synthetic event in an isolated fixture (no live store is read or written)
$PY scripts/dot_synthetic_event.py --root $D/synth --node <node> --session dot-pilot-test
# 2. config: default stays OFF elsewhere; this file is the only place it is on
cat > $D/dot.json <<CFG
{"enabled": true, "allowlist": [{"node": "<node>", "session": "dot-pilot-test"}],
 "local_node": "<node>", "mail_from": "<confirmed sender>", "mail_to": "<owner's admin inbox>",
 "controller_host": "<dashboard host or empty>", "watch_all": false,
 "sink": "smtp", "smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_starttls": true,
 "smtp_username": "<sender>", "smtp_password_file": "<owner-installed 0600 file>",
 "send_budget": 1, "state_dir": "$D/state"}
CFG
A="--config $D/dot.json --direct-task-db $D/synth/fixture/direct_tasks.db --work-db $D/synth/fixture/work.db"
# 3. ONE process, ONE tick (no timer, no `run` loop)
$PY -m terminal_mcp.dot_attention tick $A
$PY -m terminal_mcp.dot_attention status $A     # expect counts == {"SENT": 1}
# 4. turn it off again: set "enabled": false (or delete $D/dot.json)
```
**Outcomes:**
- `SENT`: in the admin inbox, check that `X-TMCP-Event-Id` equals the event ID and that SPF/DKIM pass.
- `PENDING`: the send was confirmed not sent, so nothing was delivered. Read `last_error`, which holds a class name only, fix the cause, and run `deliver $A` once more. Budget is still 1.
- `UNCERTAIN`: **do not rerun.** Search the inbox for the event ID, then run `confirm $A --event-id <id> --outcome sent` or `not_sent`. Only `not_sent` allows another send.
- Any second event is refused by the budget (`BUDGET_EXHAUSTED`).

**Dot leg:** report "delivered to Dot" only when Dot shows a receipt (its log, or a reply quoting the event ID). Mail arriving in the inbox is not a Dot receipt.

**Rollback:** set `enabled=false` and delete `$D`. Nothing else was installed: no timer, no service change, no restart.

## Not verified
- Real SMTP delivery and the Gmail inbox; Dot's filter or receipt; posting to the ChatGPT chat.
- ChatGPT polling `inbox`: not possible through `terminal_turn` yet (no action; see "What it is").
- A supervised task on a real tmux test session; the fixture rows stand in for it.
- Any scheduler or timer; `tick`/`run` are manual.
