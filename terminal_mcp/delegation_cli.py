"""terminal-mcp-delegation: how a RECEIVING agent checks an owner delegation.

    terminal-mcp-delegation verify --audience claude --action rerun_tests \
        --resource repo:owner/name < token
    terminal-mcp-delegation use --audience claude --action rerun_tests \
        --resource repo:owner/name --use-key <step-id> --used-by <agent> < token

The token is read from stdin only (never argv, so it never shows in ps or
shell history). There is deliberately NO issue/revoke command: those exist
only behind the dashboard's verified Cloudflare Access identity.
Exit 0 only when the answer is VALID; anything else exits 3 (fail closed).
"""
from __future__ import annotations

import argparse
import json
import sys

from .delegation import DelegationError, DelegationStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="terminal-mcp-delegation")
    parser.add_argument("--db", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "use"):
        p = sub.add_parser(name)
        p.add_argument("--audience", required=True)
        p.add_argument("--action", required=True)
        p.add_argument("--resource", required=True)
        if name == "use":
            p.add_argument("--use-key", required=True)
            p.add_argument("--used-by", required=True)
    args = parser.parse_args(argv)
    token = sys.stdin.readline().strip()
    try:
        store = DelegationStore(args.db)
        if args.command == "verify":
            out = store.verify(token, audience=args.audience, action=args.action, resource=args.resource)
        else:
            out = store.use(token, audience=args.audience, action=args.action, resource=args.resource,
                            use_key=args.use_key, used_by=args.used_by)
    except DelegationError as exc:
        out = {"valid": False, "reason": exc.code}
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0 if out.get("valid") else 3


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
