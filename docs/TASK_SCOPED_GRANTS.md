# Task-scoped runtime grants (AUTONOMY_FIRST runtime, `task-grants-v1`)

Status: **flag OFF** (`TERMINAL_MCP_TASK_GRANTS` unset). Nothing is wired into
session launch yet. Code: `terminal_mcp/task_grants.py`,
`terminal_mcp/task_grant_hook.py`. Tests: `tests/test_task_grants.py`.

## Problem

Agent sessions launched by Terminal MCP / ProjectFlow stop on provider permission
prompts for routine reads (`gh pr view`, `git log`, `pytest`). Earlier attempts
either changed only policy text (#144) or launched agents with provider bypass
flags (#112: `--dangerously-skip-permissions` / `--yolo`). This module takes the
third route: an **enforceable, least-privilege grant** checked by the provider's
own supported hook. No bypass flag, no prompt auto-answering, no widening of
provider permissions.

## Policy (canonical)

1. **Two different approvals, never conflated.**
   - *Internal task approval* is the owner's grant. It defines what the task may do.
   - *Provider consent* is the provider's own permission dialog. When a provider still
     asks, a human answers in that dialog. Terminal MCP records the request and routes it
     to the admin inbox. It never answers the dialog and never works around it.
2. **A grant is bound** to one task id, one agent (`claude` or `codex`), one repository
   (git common dir), one worktree (real path, the top level, owned by the current user),
   a set of operations, and an expiry of 1 minute to 24 hours. It is revocable at any
   time, and every issue, revoke, decision and resume is audited.
3. **Operations:**

   | op | allows | role |
   |---|---|---|
   | `repo_read` | `git status/log/show/diff/rev-parse/ls-files/blame/grep/...`, and branch/remote/worktree/stash **listing** | review, implementation |
   | `gh_read` | `gh pr view/list/diff/checks/status`, `gh issue view/list/status`, `gh run view/list`, for the granted `owner/repo` only | review, implementation |
   | `build_test` | the grant's **exact argv prefixes** (e.g. `python -m pytest`), inside the provider sandbox | review, implementation |
   | `edit` | Edit/Write inside the worktree | implementation, with **separate** `write_authorized_by` |
   | `commit` | `git add`, `git commit` on the grant branch | implementation, separate authorization |
   | `push` | `git push [-u] origin <grant branch>` | implementation, separate authorization |

   Review agents are read-only: a review grant that names any write operation is refused
   when it is issued. Grants for protected branches (`main`, `master`, `release`, ...) are
   refused.
4. **Gated, always explicit (`ask`):** merge, release, deploy, `gh api` (any verb),
   comment/review/close, force push or delete, `reset --hard`, `clean`, branch
   create/delete, fetch/pull, `rm`, `systemctl`, `docker`, `curl`/`wget`, `ssh`, and edits to
   CI/deploy config. The hook returns `ask`, so the provider shows its normal prompt to a
   human.
5. **Forbidden (`deny`, even with a grant):** `sudo`/`su`/`doas`/`pkexec`, every provider
   bypass flag, `git -c` (config injection runs code), `gh auth token|status|login`,
   `gh secret`, `printenv`/`env`, and edits under `.claude/`, `.codex/` or `.git/`
   (self-widening).
6. **Everything else is `none`.** The hook gives no opinion and the provider's own
   policy applies, normally a prompt. The same holds whenever the grant is missing,
   expired, revoked, bound to another task or agent, or the cwd, `git -C` path or edit
   target is outside the worktree.
7. **Command safety.** Commands go through a quote-aware lexer that rejects chaining,
   pipes, substitution, redirection, globbing, `~` expansion, variable expansion,
   leading `VAR=` assignments, control characters, and input over 2,000 characters. Only
   bare program names or `/usr/bin/git` and `/usr/bin/gh` are allowed. The parsed argv is
   therefore exactly what the shell runs. Build/test prefixes must have at least 2 tokens
   and cannot name a shell, an interpreter with `-c`/`-e`, `npx`/`exec`/`run-script`, git
   or gh.
7a. **Exact option allowlists.** git accepts any unique prefix of a long option, so
   `--open-files-in=` means `--open-files-in-pager=`. Every git and gh option is therefore
   matched exactly against an allowlist for its subcommand, combined short flags are
   expanded, and anything unlisted is not a read. A git positional may not be absolute,
   start with `:` or contain `..`. If a positional exists on disk, its real path must be
   inside the worktree. gh positionals must be numeric (URLs and `OWNER/REPO#N` would
   override the repo). Attached `-Rowner/repo` is parsed. Without `-R`, `origin` must be
   the only remote and no `gh-resolved` default may be set.
7b. **Same repository, not just same directory.** Before any allow for git, gh or
   build/test, plain git discovery in the target directory must resolve to the grant's
   own common dir and worktree top level. Nested repos, bare repos committed into the
   tree, and submodules are refused, because their own config could run code.
7c. **No planted code-running config.** If the repository-scoped config (local or
   worktree, following includes) sets `core.fsmonitor`, `diff.external`,
   `diff.*.command|textconv`, `filter.*`, `merge.*.driver`, `gpg.program` or
   `core.sshCommand`, nothing is auto-allowed in that repository. If `core.hooksPath` is
   set, commit and push become `ask`. Edits are checked on the real path, case-insensitively,
   so a committed symlink cannot reach `.git`, `.claude` or `.codex`.
7d. **Sandbox cannot be stepped around.** A Bash call that requests
   `dangerouslyDisableSandbox` is never allowed, and the generated settings set
   `sandbox.allowUnsandboxedCommands=false`.
8. **Fail-safe.** If the flag is off, the input is malformed, the store is unreachable
   or anything raises, the hook prints nothing. The provider then prompts a human.
9. **Resume and continuation.** `claim_resume` allows a paused task (for example
   `WAITING_CI`) to continue only if the grant is active and bound to that task, the
   durable receipt is non-terminal (`CANCELLED`, `PERSISTED` and others never resume),
   and the worktree HEAD equals the SHA recorded at pause. Claims are single-use per
   `(receipt, attempt_key)` and per `(receipt, HEAD)`. A replay returns `DUPLICATE`, never
   a second run, so there are no blind retries.
10. **Consent requests** are keyed by grant id, grant revision, the exact tool input and
    the scope, so a replay is recorded once. They expire after 1 hour. When the grant is
    revoked or changes they become `STALE`, so a late answer cannot be mistaken for a
    current authorization.

## Enforcement per provider

| | Claude Code 2.1.x | Codex CLI 0.163 |
|---|---|---|
| Mechanism | per-session `--settings` with `PreToolUse` and `PermissionRequest` command hooks (`claude_settings()`) | `PreToolUse` hook (`hooks` feature, stable) |
| allow | yes. Settings deny rules still win over a hook allow | **not emitted.** Not confirmed that a Codex hook allow keeps the Codex sandbox |
| ask | yes, the normal dialog | not supported by Codex, so not emitted |
| deny | yes (forbidden only) | yes (forbidden only) |
| prompt routing | `PermissionRequest` observer, then `consent_requests`, then `work_approvals` | Codex has a `PermissionRequest` event; not wired yet |
| static floor | `permissions.deny`: privilege escalation, secret reads, `.claude/` and `.codex/` edits | n/a |
| sandbox | `sandbox.enabled=true`, `autoAllowBashIfSandboxed=false` (the sandbox never becomes a blanket allow) | the existing `--sandbox workspace-write` is unchanged |

Codex `rules` (`prefix_rule(decision="allow")`) are **not used**: an allowed rule runs
the command *outside* the Codex sandbox, which would widen provider permissions.

## Synthetic DEV demonstration (2026-12-05)

Setup: Claude Code 2.1.337, `claude -p --model haiku --permission-prompts none`. A
throwaway repo and worktree under the session scratchpad, an isolated grants DB, and
the flag ON only for that process. No user settings, credentials, `~/.claude.json`,
running session or controller was touched.

| case | provider result | grant audit |
|---|---|---|
| review grant `repo_read`: `git status`, `git log` | RAN, no prompt | `allow` |
| `git push --force origin <branch>` | refused (needs a human) | `ask`, consent request recorded |
| `gh pr merge 1` | refused (needs a human) | `ask`, consent request recorded |
| `git branch -D x` | refused | `ask`, `PermissionRequest` observed, consent `PENDING` |
| review grant `gh_read`: `gh pr view 155 -R hungtranbkit/terminal-mcp` | RAN, no prompt (state OPEN) | `allow` |
| same command after `revoke` | refused | `none: grant revoked`; the pending consent requests turned `STALE` |
| same command with the flag OFF | refused (the provider default) | nothing recorded (the hook is inert) |

Re-run on the hardened revision (single session): `git log` ran and `gh pr view 155`
without `-R` ran, both with no prompt. `gh pr view 1 -R cli/cli` was refused (`none`: not the
granted repo). `git push --force` was refused (`ask`). `git diff --no-index /etc/hostname`
was refused (`none`: option not allowlisted). The three refused prompts were recorded as
PENDING consent requests with their exact scope.

Note: Claude Code auto-allows some read-only commands itself (`ls`, `git status`) whatever
the grant says. That is the provider's own policy and is not widened here.

## Independent adversarial review

A separate reviewer was given the code, not the conclusions. On the first revision it
**confirmed** these allow-bypasses by actually running them: git long-option abbreviation
running code (`--open-files-in=`, `--amen`); reading files outside the worktree (an absolute
path makes `git diff` switch to no-index mode on its own; `blame --contents`); a committed
symlink to `.git` or `.claude` (fsmonitor code execution, self-widening); an embedded bare
repo's config running code; combined short flags (`add -Af`, `commit -anm`, `commit -F
/outside`); gh reaching other repos (`-Rx`, URL positionals); `dangerouslyDisableSandbox`
being ignored; and consent routing (unknown grant, double delivery). All of these are fixed
in 7a–7d and section 10. Each has a regression test, and the reviewer's own reproduction
scripts now return `none`, `ask` or `deny` for every case.

Residual risks, accepted and documented:
- `build_test` allows any arguments after the exact prefix (`pytest -p mod`, `make X=...`).
  That is arbitrary code by nature, so it is acceptable only inside the provider sandbox
  (7d). Grant it only to tasks that need it.
- TOCTOU: paths are resolved when the hook runs. A concurrent process inside the sandbox
  could swap a symlink before bash runs.
- A case-folding file system (macOS) is covered for `.git`, `.claude` and `.codex`, but not
  for the CI/deploy prefixes, which give `ask`.
- `claim_resume` trusts the caller to pass `receipt_task_id` and `receipt_state` from the
  durable receipt store. The follow-up wiring must read them from `DirectTaskStore`, not
  from agent output.

## Migration (staged, each step reversible)

1. Merge with the flag OFF. No runtime behavior changes, and no existing DB or table is
   touched. The new store is `~/.local/state/terminal-mcp/task_grants.db` (mode 600), or
   `TERMINAL_MCP_TASK_GRANTS_DB`.
2. Follow-up PR (launch wiring, small): when the flag is ON **and** a task carries a
   grant id, `core.terminal_create_session` writes `claude_settings()` to a private
   per-session file and appends `--settings <file>` to the claude launch args. No other
   argv change; `codex_yolo` stays rejected on this path. Integrate with #132's
   `prepare_launch` instead of adding a second gate, and reuse #132's vendored
   worktree validator.
3. Follow-up: an owner CLI or MCP action to issue, list and revoke grants. Issuing stays
   owner-only, never agent-callable.
4. Follow-up: a periodic `route_pending_consents(work_approval_sink(...))` inside the
   existing work loop. Dot (#162) already reads `work_approvals`.
5. Canary on one DEV node with one review task, then one implementation task. Compare the
   prompt count and the decision log before widening.

## Rollback

- Immediate: unset `TERMINAL_MCP_TASK_GRANTS` (or set it to anything other than `1`). The hook
  becomes a no-op on its next call, with no restart needed, and providers fall back to their
  own prompts.
- Per grant: `TaskGrantStore.revoke(grant_id, revoked_by=...)` takes effect on the next tool call.
- Full: revert the PR. The only state is the standalone `task_grants.db`, which can be deleted
  or archived. No other store has migrations.

## Admin actions needed before Codex auto-allow (not done here)

- Codex hooks must be trusted by the owner in the Codex `/hooks` UI (trust is stored
  against each hook's hash). Using `--dangerously-bypass-hook-trust` is forbidden by this
  policy.
- Confirm from the Codex docs or OpenAI whether a `PreToolUse` `allow` keeps the
  `workspace-write` sandbox. Until then Codex stays deny-only.
