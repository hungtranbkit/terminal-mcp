# Dot attention-mail pilot (Terminal MCP → mail → Dot → private ChatGPT chat)

Status 2026-12-03, Dell session workspace-6d. Branch `feat/dot-attention-mail-pilot-20261203`, based on origin/main `1c36944`.

- **Implemented:** `terminal_mcp/dot_attention.py`. Tests: `tests/test_dot_attention.py`.
- **Default OFF.** Delivers to a LOCAL FAKE SINK only. The module contains no SMTP code, no HTTP endpoint and no scheduler hook.
- **Not done:** not wired into any running service, not deployed, no real mail sent, no PR.

## Design (preserve)
- **Event sources:** structured stores, opened read-only (`mode=ro`). The terminal tail is never read.
  - `direct_tasks`, `dt_…`: rows in WAITING_INPUT with wait_reason `SESSION_INPUT` or `SESSION_INPUT_BEFORE_DISPATCH` give **NEEDS_INPUT**.
    - These produce nothing: IDLE, RUNNING, AWAITING_EXPLICIT_COMPLETION, EXPLICIT_RESUME_REQUIRED, POST_COMPLETION_ADVISORY, TARGET_BUSY.
  - `work_approvals` with decision PENDING, on a run whose `lane` is the allowlisted session (node from `metadata.node`, otherwise `local_node`):
    - a kind in {credential, credential_change, secret, access, admin_action, manual_action} gives **NEEDS_ADMIN_ACTION**;
    - every other kind gives **NEEDS_ADMIN_APPROVAL**.
    - The requester cannot decide its own gate; that rule is enforced in `work_store`.
  - Deliberately excluded:
    - the free-text `TMCP-BLOCKED` reason, because the agent writes it in the pane;
    - harness decisions, because they have no session column.
- **Allowlist:** exactly ONE `{node, session}` pair, matched exactly. A bare target means `local_node`. Any other session, or the same session on another node, sends nothing.
- **Identity:**
  - `event_id = "dot_" + sha256(source|source_id|state|episode)[:32]`.
  - The episode counter increases only when a row *enters* attention. It is persisted in `state_dir/dot_attention.db`.
  - The outbox primary key is event_id, so re-scans, retries and restarts give one event.
  - An unreadable source does not close an episode.
  - Each mail carries `Message-ID: <event_id@tmcp-dot.invalid>` and an `X-TMCP-Event-Id` header.
  - Re-entering attention after leaving it is a new event. Known limit: a leave-and-return that happens between two scans counts as one episode.
- **Outbox:**
  - Delivery is at most 5 attempts. Backoff is 30 s × 2^n, capped at 900 s, and the row is DEAD after the 5th failure.
  - `last_error` stores the exception class name only.
- **Payload:** these fields only: schema, event_id, episode, state, reason_code, task_id, work_id, source, source_id, node, session, summary, action, link.
  - Free text goes through `redact_text`.
  - URLs, e-mail addresses, key=value pairs and digit runs of 4 or more (OTP-like) are removed, and the text is clipped to 160 characters.
  - Raw logs or pane text are never included.
- **Link:** only `https://<controller_host>/dashboard/work`, the official Work page that holds the gate.
  - It is validated twice: when it is built and when the mail is rendered. Requirements: https, exact host, no port, no userinfo, no query or fragment, allowlisted path.
  - If `controller_host` is not configured, there is no link.
  - Links found in store text are always removed.
- **Mail:**
  - `From` is one fixed address from the config. `To` is one fixed address, Dot's inbox.
  - Subject: `[TMCP-DOT] <STATE> <node>/<session> <task_id>`.
  - The body says it approves nothing and never asks for a password, code or secret.
- **Dot:** no generic webhook is assumed. Dot is expected to filter Gmail on **From = the fixed, authenticated sender** AND **Subject starting with `[TMCP-DOT] `**, then post the body into the private ChatGPT chat.

## Config (JSON, path from `--config` or `TMCP_DOT_MAIL_CONFIG`)
```json
{"enabled": true,
 "allowlist": [{"node": "dell-linux", "session": "<test session>"}],
 "local_node": "dell-linux",
 "mail_from": "<fixed sender>", "mail_to": "<Dot inbox>",
 "controller_host": "<controller dashboard host or empty>",
 "sink": "fake", "sink_dir": "<dir>", "state_dir": "<dir>"}
```
The config is refused when: `sink` is anything other than `fake`, there is more than one allowlist entry, a field is unknown, or an address is not one plain address.

## Verification done (2026-12-03, Dell)
- `pytest tests/test_dot_attention.py`: **31 passed**. The tests cover:
  - default OFF;
  - config refusals;
  - session/node mismatch;
  - 6 IDLE/ordinary states that must not send;
  - duplicates and restart giving one event;
  - re-entry giving a new episode;
  - an unreadable source not closing an episode;
  - approval and action from the real `WorkStore` gate, with the decided gate closing;
  - fake links and secrets dropped, and 11 malformed links rejected;
  - a tampered payload re-validated;
  - retry with backoff then sent once, and the bounded retry ending DEAD;
  - the payload field allowlist;
  - sources opened read-only;
  - the CLI.
- **Mutation check:** 6 single-line mutations, each caught by at least one test: wait-reason filter, allowlist, link query/fragment check, episode dedup, retry bound, OTP filter.
- **Real entry point, read-only, against the live Dell stores** (`~/.local/state/terminal-mcp/{direct_tasks,work}.db`):
  - `python -m terminal_mcp.dot_attention tick --config <scratch>` returned attention=0 with no errors;
  - without a config it returned `DISABLED`.
- Not run: the full repository suite, which is ~19 min and already red at HEAD (see memory). Ruff is not installed in the venv.

## Acceptance runbook (real entry point, fake sink, synthetic payload)
1. On the controller host that owns the stores, write the config above with a dedicated test tmux session, `sink=fake`, and `sink_dir`/`state_dir` in a private directory. Do not change production config.
2. Baseline: `python -m terminal_mcp.dot_attention tick --config cfg.json`. Expect `created: []`.
3. NEEDS_INPUT:
   - Start a supervised direct task on the test session through the normal MCP tool (`supervise_start` / direct task), using a synthetic prompt that makes the agent ask a question.
   - When `supervise_status` shows `WAITING_INPUT` with `SESSION_INPUT`, run `tick`. Expect exactly 1 created event and 1 `.eml` in `sink_dir`.
   - Run `tick` twice more and restart nothing. Still 1.
4. Mismatch: the same steps on any other session give 0 events.
5. Approval:
   - Run `work_create` with lane = the test session, then `work_request_approval` with kind=deploy and a synthetic summary that contains a fake URL and a 6-digit number.
   - `tick` gives 1 NEEDS_ADMIN_APPROVAL mail. The body has no fake URL and no digits; the link is the official page or absent.
   - The OWNER decides the gate in `/dashboard/work`. The agent never does.
6. Failure/retry: point `sink_dir` at a non-writable directory and run `tick`. `status` shows attempts=1 PENDING. Restore the directory, wait ≥30 s, run `deliver`. Expect SENT, with exactly one `.eml`.
7. Inspect each `.eml`: From/To fixed, Subject prefix `[TMCP-DOT] `, no raw pane text.

## Conditions for the ONE real test mail to Dot (not done; owner only)
A real send needs a separate, reviewed transport. It is not in this branch; `sink` can only be `fake`. All of the following must hold first:
1. Hùng explicitly says go for one mail.
2. The fake-sink acceptance above has passed on the controller.
3. The sender (From) is a fixed Gmail/Workspace account with SPF/DKIM aligned, and Dot's filter is configured on exactly that From plus the `[TMCP-DOT] ` prefix.
4. The allowlist holds only the test session, and the payload is synthetic.
5. The owner installs the sender credential. Agents never install it.
6. Exactly one event is delivered, then the pilot is set back to `enabled=false`.

## Not verified
- Behaviour on the HP controller's stores, and a live supervised task on a real test session.
- Dot's Gmail filter and the posting to ChatGPT.
- Any real SMTP path, which does not exist.
- No scheduler or systemd timer: `tick` is manual.
