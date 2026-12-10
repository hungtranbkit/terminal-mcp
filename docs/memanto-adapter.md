# Memanto memory adapter (pilot, flag OFF)

Optional adapter: `terminal_mcp/memanto_adapter.py`. Pilot stack and governance gateway live in
`hungtranbkit/memanto-pilot` (Dell dev only, `127.0.0.1:18860`). This module talks to that gateway only,
never to Memanto directly, and uses the caller's own least-privilege gateway token.

## Contract
- `terminal_memory_brief(project_id, task_id, query, commit)` runs BEFORE a task. It returns current decisions, the latest checkpoint and related items with provenance, under the banner "MEMORY IS NOT LIVE TRUTH".
- `terminal_memory_checkpoint(...)` runs at task end, interrupt, handoff or progress. Fields: project/task/session/agent/node/branch/commit/source/time/status + decisions/bugs/fixes/tests/next_steps. The idempotency key is derived from the content, so a replay returns the same id.
- Calls are bounded: timeout 2.0 s by default (clamped to 0.2–10 s) with one retry.
- It fails open. `status=degraded` means continue without memory. Failed checkpoints are spooled to a 0600 outbox and replayed on the next checkpoint call. `status=denied` means the gateway ACL refused the call (403). That is not an outage.
- Memory never grants permission, dispatches, merges, deploys or edits code. Text is redacted with `redaction.redact_text` before sending.

## Enable (dev only)
```
TERMINAL_MCP_MEMANTO_ADAPTER=1
TERMINAL_MCP_MEMANTO_URL=http://127.0.0.1:18860
TERMINAL_MCP_MEMANTO_TOKEN_FILE=~/.config/memanto-pilot/tokens/<principal>.token
```
Half-configured means OFF. Rollback: unset the flag. The tools disappear from the catalog and nothing else changes.
Do NOT enable on the production controller (HP) and do not restart the production MCP for this pilot.
