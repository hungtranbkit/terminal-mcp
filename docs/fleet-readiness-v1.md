# Trusted-task launch gate (fleet readiness) — opt-in, default OFF

Rescope of #132: only the launch gate. The evidence bundle, installer
readiness modes and the apply/trust-registration path from #132 are
deliberately not included; readiness repair stays with ProjectFlow's runner.

With no `fleet_readiness` config (the default, `{}`) or `enabled: false`,
session creation is unchanged: no workspace is selected, no runner is
probed and no prompt handling differs. This gate is separate from the
task-scoped grants of #171 (`TERMINAL_MCP_TASK_GRANTS`, also default OFF);
neither flag enables the other, and this gate grants no MCP read/input
rights by itself — the existing grant/binding guards must still pass.

When the owner explicitly enables it, only an exact server-configured
workspace is routed through ProjectFlow's pinned readiness runner.
Anything else keeps the ordinary launch path. For a selected workspace,
creation fails closed (`TRUST_REQUIRED` / `BLOCKED`, nothing spawned or
typed) unless all of these hold: agent is codex/claude, `grant_mode` is
`read_send`, the binding exactly matches the configured entry and is not
already bound, an initial prompt is present, no resume is requested, the
canonical project root is in `trusted_project_roots` and inside
`allowed_cwd_roots`, and the runner source verifies against the pinned
40-hex `source_sha` (clean tree, tracked blob bytes, no untracked or
ignored importable code, fresh private bytecode cache). No permission
bypass flags are added by this gate, and the existing `codex_yolo`
extra args are not passed to the runner launch.

The runner waits at a private per-attempt dispatch gate; the gate receipt
is released only after the real read/input grants and binding succeed.
`SUBMITTED` means accepted spawn only — `execution_confirmed` stays
false until independent output/readback proves the task ran. Do not
redispatch on `EXECUTION_UNKNOWN` or `STATUS_PROBE_TIMEOUT`; the request
key is stable per workspace/binding/task_id and a changed prompt under
the same key is rejected.

Example (paths/SHA/repo/binding must be owner-verified; enabling is a
separate owner decision, not part of this change):

```yaml
session_lifecycle:
  enabled: true
  allowed_cwd_roots: [/home/operator/workspace]
  fleet_readiness:
    enabled: true
    source: /home/operator/releases/projectflow
    source_sha: FULL_40_HEX_VERIFIED_COMMIT
    python: /home/operator/releases/projectflow/.venv/bin/python
    trusted_project_roots: [/home/operator/workspace/project]
    workspaces:
      - workspace: /home/operator/workspace/task-worktree
        state: /home/operator/.local/state/projectflow/fleet-v1
        repo: OWNER/REPOSITORY
        binding: exact-task-binding
        task_id: owner-task-version-1
        scope: local
        runtime: native
```

Known limit: the dashboard create form does not send prompt/binding, so
an opted-in workspace is safely blocked there; the MCP/core
`create_session` path carries the full fields.
