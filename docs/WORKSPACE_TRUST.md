# Workspace trust preflight (opt-in)

Goal: no repeated "Trust this folder?" prompts for projects the owner
designated, with no blanket trust and no global security change.

Enable per node (on the node that spawns agents):

    TERMINAL_MCP_WORKSPACE_TRUST=1
    TERMINAL_MCP_TRUSTED_PROJECT_ROOTS=/abs/main/checkout[:/abs/other]

Designated roots are the union of that variable and the existing
`session_lifecycle.fleet_readiness.trusted_project_roots`. `/`, `/tmp`,
`$HOME`, `/home`, relative and missing paths are ignored.

On every Claude/Codex session create (new session, resume, worktree,
node transfer -- the destination node runs the same create), before the
launch, `workspace_trust.preflight` validates the cwd with the existing
`agent_launch_policy.validate_project_directory`:

- realpath containment in `allowed_cwd_roots` after symlink resolution;
- the directory and its git common dir are owned by this user;
- a git project whose canonical root (the main checkout of a worktree) is
  a designated root -- a nested repository is a different identity;
- no world-writable project directory.

Only then it writes the agent's own per-path entry, for that exact path:
Claude `projects[<cwd>].hasTrustDialogAccepted = true` in `~/.claude.json`;
Codex `[projects."<toplevel>"] trust_level = "trusted"` in
`~/.codex/config.toml`. Writes are atomic, never clobber a concurrent CLI
write, keep the file mode, and are skipped when already trusted. An
explicit Codex `trust_level` other than `trusted` is the owner's choice and
is never overwritten. The create receipt carries `workspace_trust`
(`READY`, `NOT_DESIGNATED`, `BLOCKED`, `OFF`); `NOT_DESIGNATED` keeps the
ordinary behaviour (the CLI asks; TMCP surfaces the prompt as a blocker and
never answers it -- runtime `trust_folder` stays forbidden).
