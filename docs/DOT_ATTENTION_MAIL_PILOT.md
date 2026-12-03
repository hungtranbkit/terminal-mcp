# Admin Inbox / Dot attention-mail pilot (ChatGPT-first)

Status 2026-12-03, branch `feat/dot-attention-mail-pilot-20261203`, based on origin/main `1c36944`.

- **Done:** implemented, and the acceptance run passed on the HP controller using an isolated fixture.
- **Default:** OFF.
- **Not done:** not wired into any running service, no timer installed, not deployed, and **no real e-mail sent** (see "Real mail" below).

## What it is
`terminal_mcp/dot_attention.py` turns trustworthy "a human is needed" transitions into one filtered event each, held in a durable outbox, which is also the **Admin Inbox**. It offers two read paths:

1. **ChatGPT-first (official polling):**
   - `python -m terminal_mcp.dot_attention inbox [--all]` on the controller.
   - ChatGPT reaches it through the existing Terminal MCP ChatGPT connector, `terminal_turn` on the controller node.
   - It returns open items, P0 first, as filtered JSON.
   - No callback into ChatGPT or Dot exists, and none is assumed.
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
- **Delivery:**
  - At most 5 attempts, with exponential backoff from 30 s capped at 900 s; then the event is DEAD.
  - At most 20 deliveries per tick, P0 first.
  - SMTP has a `send_budget` (0..5, default 1) for real sends over the outbox's life; once it is used up, events become `BUDGET_EXHAUSTED`.
  - `last_error` stores the exception class name only.
- **Redaction:**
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

## Verification (2026-12-03)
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

## Real mail: the ONE test mail to the admin's own inbox (NOT done)
Neither the controller (HP) nor Dell has a verified sending configuration: no msmtp, sendmail or postfix, and no SMTP environment. So no real mail was sent. The test mail is sent only when all of the following hold:

1. The owner installs a sender credential themselves, in a 0600 file on the controller. Agents never collect it.
   - For example, a Gmail App Password for a dedicated sender account.
2. The owner confirms the destination is their OWN admin inbox. Nothing goes to a third party.
3. Config: `sink=smtp`, `smtp_host=smtp.gmail.com`, `smtp_starttls=true`, `send_budget=1`, and the allowlist holds only the test session.
4. One synthetic event is fed through the fixture (`scripts/dot_pilot_acceptance.py`-style). Then run `tick`, check the outbox shows `SENT`, and set `enabled=false`.
5. Check the received message in the admin inbox: its `X-TMCP-Event-Id` must equal the outbox event ID, and the headers must show SPF/DKIM pass for the From address.
6. Dot leg: only if Dot shows a receipt (its own log or reply that quotes the event ID) may the chain be reported as delivered to Dot.

## Not verified
- Real SMTP delivery and the Gmail inbox; Dot's filter or receipt; posting to the ChatGPT chat.
- ChatGPT actually polling `inbox` via `terminal_turn`.
- A supervised task on a real tmux test session; the fixture rows stand in for it.
- Any scheduler or timer; `tick`/`run` are manual.
