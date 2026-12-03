# Dot attention-mail pilot (Terminal MCP → Gmail → Dot → ChatGPT chat) — DESIGN ONLY, NOT IMPLEMENTED

Status 2026-12-03 (Dell session workspace-6d, branch `feat/dot-attention-mail-pilot-20261203` from origin/main 1c36944).
Stopped at design because the usage limit was reached. Nothing is implemented, tested, pushed or deployed.
No owner conflict was found: no branch, issue or PR mentions Dot mail; the HP start failed with dispatched=false.

## Event sources: structured stores only, never the terminal tail
- NEEDS_INPUT: `direct_task.DirectTaskStore`, rows with state=WAITING_INPUT and wait_reason in
  {SESSION_INPUT, SESSION_INPUT_BEFORE_DISPATCH}.
  - Excluded: AWAITING_EXPLICIT_COMPLETION, EXPLICIT_RESUME_REQUIRED, POST_COMPLETION_ADVISORY.
  - IDLE and ordinary prompts send nothing.
  - Identity: task_id `dt_…`, session = `target`, node taken from the target.
- NEEDS_ADMIN_APPROVAL / NEEDS_ADMIN_ACTION: `work_store.work_approvals` rows with decision=PENDING on a run whose
  `lane` is the allowlisted session.
  - Approval ids are `appr_…`.
  - A kind in an explicit admin-action set (e.g. credential or manual) maps to NEEDS_ADMIN_ACTION. Every other kind maps to APPROVAL.
- Not used:
  - `TMCP-BLOCKED` reasons, because the agent writes that free text in the pane.
  - Harness decisions, because they carry no session column.

## Stable event id
- `sha256(source|source_row_id|attention_state|transition_seq)`.
- The outbox has a UNIQUE event_id, so a retry or restart produces exactly one event.

## Outbox
- A new SQLite table next to direct_tasks.db.
- Retries are bounded: max 5, with exponential backoff, then DEAD.
- The payload is synthetic and filtered:
  - included: state, short reason code, task/node/session ids, one short action line;
  - never included: raw pane text, OTPs, credentials or customer data.
  - Pass it through `redaction.redact_text` and an allowlist of fields.

## Links
- Only the official dashboard route, `https://<configured controller host>/dashboard/work`.
- The host must equal the configured host exactly, and the scope is the approval id.
- Any other link is dropped.
- The mail never approves anything, never asks for a secret and never grants access.

## Mail
- Default OFF: `dot_mail.enabled=false`.
- The allowlist holds exactly 1 session.
- Transport for the pilot is a LOCAL FAKE SINK only: a file/maildir in the state directory. No SMTP and no public endpoint.
- From: a fixed address configured once and verified (SPF/DKIM-aligned Gmail account). Subject prefix: `[TMCP-DOT] `.
- Do not assume Dot has a webhook. Dot is expected to filter Gmail on From plus the Subject prefix.
- Exactly 1 real test mail to Dot only after all of these:
  - the owner (Hùng) explicitly says "go";
  - the fake-sink tests are green;
  - the From address is verified;
  - only the allowlisted session is in scope.

## Tests still to write
- Session mismatch sends nothing.
- IDLE or an ordinary prompt sends nothing.
- Duplicates and restarts give 1 event.
- A fake or wrong-host link is dropped.
- A sink failure is retried, and stops at the bound.

## Next actions
- Implement `terminal_mcp/dot_attention.py` (sources, outbox, fake sink, CLI `python -m terminal_mcp.dot_attention scan --once`).
- Write the tests above.
- Write the runbook.
