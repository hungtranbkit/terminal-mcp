# Terminal MCP side: orchestration audit and follower-TTL canary (dt_130bfb6885624c56)

The full 12-criterion matrix (ProjectFlow + Terminal MCP) is in the ProjectFlow companion PR:
`docs/audits/ORCHESTRATION_UPGRADE_AUDIT_20261204.md`.

Baseline: terminal-mcp main `5af5c0ab978c69a69cd8cb5776330d545eab7238`.

## Spec: follower TTL expiry evidence

**Problem.**
- `StartedTaskFollower.run_until_settled` returns `TTL_EXPIRED` after `ttl_seconds` (default 900).
- `_body` then released the thread and nothing else happened: no log, no event, no status.
- With `queue.enabled=false` (the default), no one ticks that task again until a restart's
  `restore_active_tasks` or a manual call. The stall was invisible.

**Runtime evidence (HP, read-only).**
- `queue.db` has no task updates since 2026-10-08. The fast-agent queue path is dormant, so the gap
  is latent.
- This is the reason the canary only adds evidence and does not change behaviour.

**Change.**
- `QueueConfig.follower_expiry_evidence: bool = False`. It is parsed strictly, and a non-bool raises.
- `StartedTaskFollower(on_expired=…)` is called once as `(session, task_id, last_status, ttl)` when
  the follower stops at TTL. Hook failures are swallowed.
- `follower_expiry_recorder(store)` writes `FOLLOWER_TTL_EXPIRED` through `QueueStore.record_event`.
  That is the existing non-transition API, so the change needs no schema change.
- `mcp_app` wires the hook **only when the flag is True**.

**Invariants (tested).**
- The task status and claim are unchanged.
- Nothing is dispatched and no other task is claimed.
- One expiry writes one event.
- Settled or cancelled tasks never record.
- The event survives a process restart.
- `restore_active_tasks` still re-follows an active opted-in task.

**Acceptance and checkpoint.**
- `tests/test_follower_expiry_evidence.py`: 7 passed.
- Related suites: 338 + 271 passed.

**Rollback.** Leave the flag unset (the default) or revert the commit.

**Not done / next.**
- Enabling the flag anywhere.
- Surfacing the event in `task_status`.
- Re-arming the follower automatically. This needs a decision, because it would extend autonomous
  ticking.

## Related P0 items owned elsewhere (not duplicated)

- STATUS_PROBE_TIMEOUT: PR #164. Merge it, then ship it in an HP packet with its 10-cold-start
  canary.
- tmux-instance fencing: draft PR #154.
- Pre-dispatch target loss: draft PR #145.
- Direct dispatch deadline and receipt truth: PR #139.

## Independent review handoff (Codex)

Review the diff `main..agent/claude/orchestration-audit-dt130-20261204` in both repos.

Questions:
1. Can the hook ever run for a task that settled between the last status read and expiry?
   `run_until_settled` re-reads the status before it returns `TTL_EXPIRED`, and the hook passes the
   status it read again.
2. Does `record_event`'s event sink (the event bus) trigger anything for `FOLLOWER_TTL_EXPIRED`?
   It should not: the drain's `ACTIONABLE_EVENT_TYPES` excludes it.
3. Is the WARNING log on the flag-OFF path acceptable?
4. Are the audit matrix verdicts supported by the cited code and tests?

Run:

```
cd ~/workspace/tmcp-orch-audit-dt130
~/workspace/terminal-mcp/.venv/bin/python -m pytest -q tests/test_follower_expiry_evidence.py
```

Do not pass `-o addopts=""`: it un-deselects the `live_cli` tests.
