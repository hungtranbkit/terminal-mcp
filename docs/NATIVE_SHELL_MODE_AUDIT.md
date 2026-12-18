# Native Shell session mode: Terminal MCP audit and coordination (2026-12-03)

Scope: the request to add a third session mode, native Terminal Shell, beside Codex/Claude in Terminal MCP and the ProjectFlow/SSH dashboard. This document records what Terminal MCP already does, what it lacks, and the decision not to change Terminal MCP code in this round. It is audit-only: no Terminal MCP behavior changes, nothing deployed.

Baseline read: `origin/main` `1c36944` (merge of #157).

## Finding 1: Shell is already a first-class mode in Terminal MCP

| Capability | Where | Status |
|---|---|---|
| Mode choice Shell / Claude / Codex | `dashboard.py` create-session modal (`data-agent="shell"`, default) | present |
| Create plain shell (no launcher) | `lifecycle.AGENT_TYPES = ("shell","claude","codex")`, `launch_command_for("shell") is None` | present |
| Node selection (Auto + capable nodes) | `csNode` picker; `nodeCapable()`: shell runs on any node; `scheduler.choose_node(required_agent_type="shell")` | present |
| Native PTY in browser | `webterm.py` (xterm.js ↔ tmux pty), `terminal_web_terminal_access()` read/input authorization | present |
| Mobile input / paste | `#mobileInput`, **Gửi** / **Gửi + Enter**, bracketed paste only with `?2004h` (PR #157, merged) | present on main; iPhone hotfix #159 still open |
| SSH Web to fleet nodes | `node_ssh.py`, `/dashboard/nodes` → SSH Web (#128 rollout PRs #135/#147/#156 open) | present / rolling out |
| Reopen after kill | `killed_sessions.py` (`shell` needs no cwd/launcher) | present |
| Exit status for queued shell tasks | `shell_dispatch.build_shell_line()` prints `TERMINAL_MCP_SHELL_EXIT … rc=N` on non-zero | **emitted but not consumed** (finding 3) |
| Cancel | `terminal_send_keys` with `C-c` is in `sensitive_keys_require_confirmation` | present, confirmation-gated (correct) |
| Audit | `audit.db` stores SHA-256, length and a redacted preview of every input | present |

Conclusion: the third mode is a ProjectFlow gap, not a Terminal MCP gap. ProjectFlow's live PTY sessions only knew `AGENT_LAUNCHERS = {codex, claude}`. It is implemented in ProjectFlow on branch `agent/claude/native-shell-mode-20261203` (see that repo's `docs/NATIVE_SHELL_MODE.md`). ProjectFlow shells run only on the ProjectFlow host. For any other node, ProjectFlow refuses (`NODE_NOT_AVAILABLE`) and points to Terminal MCP's node picker, so there is one fleet-placement implementation, not two.

## Finding 2: the privileged / root shell policy

The existing policy does not *offer* a privileged shell through Terminal MCP, but it does not block one either. The guards below match session names and the pane's current foreground command, not the Unix UID, so:

- if Terminal MCP or a node agent runs as root, an ordinarily named shell session is a root shell;
- with input enabled, a caller can type `sudo -s` or `su` into an ordinary shell: the sensitive-command check sees the shell, not the escalation command, because it has not started yet. Whether that yields root depends on the host: the account's sudo rights for `sudo`, and the root password / PAM policy for `su`.

The effective controls are therefore host-side: run the service and node agents as an unprivileged user, do not give that account passwordless sudo, and do not let it authenticate to `su` (no shared root password; restrict `su` via PAM, e.g. `pam_wheel`). The in-product guards are:

- `core.SENSITIVE_COMMANDS = {"ssh","mysql","psql","sudo","passwd"}`: panes whose foreground command is one of these are denied input unless locally allowed.
- `permissions.SENSITIVE_SESSION_WORDS = ("root","ssh","password","secret","database")`: such session names are not creatable (`SENSITIVE_SESSION_NOT_CREATABLE`).
- `node_ssh_agent.py` never installs or enables sshd, edits policy or firewalls, or elevates.
- README: "tmux sessions must run under the same Unix user as Terminal MCP"; Safe Input "does not add an arbitrary command … facility".
- There is no approved restricted sudo broker in this repository or in ProjectFlow.

Decision: no change to these guards, and no root shell is offered or added by Terminal MCP (the host-side controls above still apply). The approved alternative is a per-command, opt-in gate in ProjectFlow (`app/services/privileged_ops.py`), default off and fail closed:

- It needs AUTH_MODE=required, plus an owner-installed root-owned broker and a closed root-owned catalog with no shell or escalation operations.
- It refuses when `sudo -n -l` shows unrestricted `NOPASSWD: ALL`.
- Approval comes from a separate OWNER, with a TTL of at most 900 s, single use, argv-only, and every step audited.

Terminal MCP does not need to change for it. Enabling it on any host needs separate explicit owner approval.

## Finding 3 (follow-up, not fixed here): non-zero shell exit status is dropped for queued tasks

`shell_dispatch.parse_shell_exit()` and `SHELL_EXIT_RE` have no caller on `main` (`grep -rn parse_shell_exit terminal_mcp tests` finds only the definition). `queue_engine.py` imports `plan_dispatch` only. A queued `execution_mode=shell` task that exits non-zero therefore prints its `SHELL_EXIT` marker, but nothing records the failure. The task can only wait for a completion marker that never comes, until its timeout.

Recommended follow-up, in its own PR because `queue_engine.py` is touched by several open PRs (#137, #139, #154, #158): on observation, call `parse_shell_exit(output, task_id=…, attempt=…, nonce=…)`, then settle the attempt as failed with `exit_code=N` and the existing nonce/attempt binding. Add a regression test where `false` produces `rc=1` and the task fails instead of timing out.

## Coordination: no overwrites

- Fresh clones from `origin/main`. No existing worktree or checkout under `/home/rag/workspace` was modified.
- `dashboard.py` (≈20k lines) and `queue_engine.py` were deliberately **not** edited. Open PRs touching them include #159, #147, #135, #134 (dashboard/webterm) and #137, #139, #154, #158 (dispatch/queue).
- ProjectFlow: new code lives in new modules (`app/services/shell_sessions.py`, `app/services/privileged_ops.py`, `app/shell_routes.py`). `app/main.py` gets about 15 hook lines. The tables are created by the services (`CREATE TABLE IF NOT EXISTS`) instead of a numbered migration, so migration numbers cannot collide with open ProjectFlow PRs.

## Canary status

- NEC1 (`rag-PC-VKL24XZG3`, uid 1000, non-root): isolated loopback ProjectFlow canary of the new mode, 21/21 checks passed (ProjectFlow PR evidence).
- Dell (`dell-latitude-5511`) and M910: **blocked, no approved access from NEC1**. NEC1 has no SSH client identity. Terminal MCP's managed node-SSH keys live on the HP controller, and calling another node's agent with NEC1's own node token is not an approved use. Nothing was attempted. To unblock: run `scripts/shell_mode_canary.py` from the ProjectFlow branch on Dell/M910 through an existing approved session (Terminal MCP Shell session on that node, or HP→Dell node SSH), or grant a scoped canary route.
