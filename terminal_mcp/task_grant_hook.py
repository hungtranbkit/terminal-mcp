"""Provider hook entry point for task-scoped grants (flag OFF by default).

    python -m terminal_mcp.task_grant_hook --db DB --grant tg_... --task T --agent claude pretooluse
    python -m terminal_mcp.task_grant_hook ... permission-request

``pretooluse``: prints a Claude Code PreToolUse decision (allow/deny/ask) or
nothing. Printing nothing with exit 0 means "no decision": the provider's own
policy applies, normally a prompt to a human.

``permission-request``: OBSERVE ONLY. Records the provider's consent request
with its exact operation and scope so it can be routed to the admin inbox,
then prints nothing, which leaves the provider's dialog in place. It never
answers a prompt.

Fail-safe: when the flag is off, the input is malformed, the store is
unavailable or anything raises, the hook prints nothing and exits 0.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, TextIO

from . import task_grants as tg

MAX_STDIN = 256 * 1024


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="task_grant_hook", add_help=False)
    parser.add_argument("--db", required=True)
    parser.add_argument("--grant", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("event", choices=("pretooluse", "permission-request"))
    return parser.parse_args(argv)


def _context(args: argparse.Namespace, payload: dict[str, Any]) -> tg.CallContext:
    tool_input = payload.get("tool_input")
    return tg.CallContext(
        grant_id=args.grant, task_id=args.task, agent=args.agent,
        cwd=payload.get("cwd") if isinstance(payload.get("cwd"), str) else None,
        tool_name=str(payload.get("tool_name") or ""),
        tool_input=tool_input if isinstance(tool_input, dict) else {},
    )


def run(argv: list[str], stdin: TextIO, stdout: TextIO, environ: dict[str, str] | None = None) -> int:
    try:
        if not tg.enabled(environ):
            return 0
        args = _parse_args(argv)
        raw = stdin.read(MAX_STDIN + 1)
        if len(raw) > MAX_STDIN:
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        store = tg.TaskGrantStore(args.db)
        ctx = _context(args, payload)
        command = ctx.tool_input.get("command") if isinstance(ctx.tool_input.get("command"), str) else None
        if args.event == "permission-request":
            decision = tg.evaluate(store, ctx)
            grant = store.get(args.grant)
            store.record_consent_request(
                grant=grant, grant_id=args.grant, task_id=args.task, agent=args.agent,
                tool=ctx.tool_name, operation=decision.operation, command=command,
                scope={"worktree": grant.worktree if grant else None,
                       "repo": grant.github_repo if grant else None,
                       "cwd": ctx.cwd, "file_path": ctx.tool_input.get("file_path"),
                       "policy_reason": decision.reason},
            )
            return 0
        decision = tg.evaluate(store, ctx)
        store.record_decision(decision, tool=ctx.tool_name, command=command,
                              grant_id=args.grant, task_id=args.task, agent=args.agent)
        if decision.decision == tg.NONE:
            return 0
        if args.agent == "codex" and decision.decision != tg.DENY:
            # Codex hooks cannot "ask", and an "allow" is not confirmed to keep
            # the Codex sandbox; for Codex this hook only ever denies.
            return 0
        json.dump({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision.decision,
            "permissionDecisionReason": f"[{tg.POLICY_VERSION} {args.grant}] {decision.reason}",
        }}, stdout)
        return 0
    except Exception:  # noqa: BLE001 -- fail safe to the provider's own prompt
        return 0


def main() -> None:
    sys.exit(run(sys.argv[1:], sys.stdin, sys.stdout))


if __name__ == "__main__":
    main()
