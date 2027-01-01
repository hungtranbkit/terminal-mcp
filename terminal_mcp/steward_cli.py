"""terminal-mcp-steward: run or inspect the Spec & Task Steward by hand.

    terminal-mcp-steward reconcile --db STEWARD.db [--direct-db D] [--muse-db M]
        [--repo owner/name=/abs/checkout ...] [--target-repo prefix=owner/name ...]
        [--trace-since EPOCH] [--cycles N] [--batch-limit N] [--daily]
    terminal-mcp-steward check-candidate --db STEWARD.db --repo owner/name=/abs/checkout
        --head REF [--base REF]       (base default: last accepted release)
    terminal-mcp-steward accept-release --db STEWARD.db --repo owner/name=/abs/checkout --ref REF --by WHO
    terminal-mcp-steward retire --db STEWARD.db --repo owner/name --feature ID --approval REF --by WHO
    terminal-mcp-steward report --db STEWARD.db
    terminal-mcp-steward health --db STEWARD.db

`reconcile` is ALWAYS dry_run: it reads the task databases read-only,
writes only to --db, and never asks Muse or anyone else. It is what the
canary runs against a copy-free view of the live registry.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .ci_resolver import make_ci_resolver, parse_allowlist
from .spec_steward import GhPrResolver, SpecSteward, StewardConfig, StewardStore


def _pairs(values: list[str], what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for value in values or []:
        key, sep, path = value.partition("=")
        if not sep or not key or not path:
            raise SystemExit(f"--{what} expects key=value, got {value!r}")
        out[key] = path
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="terminal-mcp-specguard")
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("reconcile")
    rec.add_argument("--db", required=True)
    rec.add_argument("--direct-db")
    rec.add_argument("--muse-db")
    rec.add_argument("--repo", action="append", default=[])
    rec.add_argument("--target-repo", action="append", default=[])
    rec.add_argument("--trace-since", type=float, default=0.0)
    rec.add_argument("--cycles", type=int, default=1)
    rec.add_argument("--batch-limit", type=int, default=200)
    rec.add_argument("--daily", action="store_true")
    chk = sub.add_parser("check-candidate")
    chk.add_argument("--db", required=True)
    chk.add_argument("--repo", required=True)
    chk.add_argument("--head", required=True)
    chk.add_argument("--base")
    acc = sub.add_parser("accept-release")
    acc.add_argument("--db", required=True)
    acc.add_argument("--repo", required=True)
    acc.add_argument("--ref", required=True)
    acc.add_argument("--by", required=True, help="who accepted this release (release owner)")
    ret = sub.add_parser("retire", help="release owner: record that a feature is retired on purpose")
    ret.add_argument("--db", required=True)
    ret.add_argument("--repo", required=True, help="owner/name")
    ret.add_argument("--feature", required=True)
    ret.add_argument("--approval", required=True, help="existing approval reference (dlg_…, scope:…)")
    ret.add_argument("--by", required=True)
    for name in ("report", "health"):
        sub.add_parser(name).add_argument("--db", required=True)
    args = parser.parse_args(argv)

    if args.cmd == "reconcile":
        repos = _pairs(args.repo, "repo")
        config = StewardConfig(enabled=True, mode="dry_run", batch_limit=max(1, min(args.batch_limit, 5000)),
                               trace_since=args.trace_since, repos=repos,
                               target_repos=_pairs(args.target_repo, "target-repo"))
        allowed = parse_allowlist(os.environ.get("TERMINAL_MCP_CI_REPOS"))
        steward = SpecSteward(StewardStore(args.db), config, direct_db=args.direct_db, muse_db=args.muse_db,
                              pr_resolver=GhPrResolver(allowed) if allowed else None,
                              ci_resolver=make_ci_resolver(os.environ), muse_submit=None)
        runs = [steward.run_cycle(kind="daily" if args.daily and n == 0 else "cycle")
                for n in range(max(1, min(args.cycles, 10)))]
        print(json.dumps({"runs": runs, "report": steward.report()}, indent=2, sort_keys=True, default=str))
        return 0 if all(r["status"] in ("ok", "skipped_overlap") for r in runs) else 1
    if args.cmd == "check-candidate":
        repos = _pairs([args.repo], "repo")
        steward = SpecSteward(StewardStore(args.db), StewardConfig(enabled=True, repos=repos))
        result = steward.check_release(next(iter(repos)), args.head, args.base)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 2 if result.get("error") else (1 if result.get("findings") else 0)
    if args.cmd == "accept-release":
        repos = _pairs([args.repo], "repo")
        steward = SpecSteward(StewardStore(args.db), StewardConfig(enabled=True, repos=repos))
        repo = next(iter(repos))
        try:
            sha = steward.accept_release(repo, args.ref, args.by)
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}))
            return 2
        print(json.dumps({"accepted": sha, "ref": args.ref, "repo": repo, "by": args.by}))
        return 0
    if args.cmd == "retire":
        import time
        try:
            StewardStore(args.db).record_retirement(args.repo, args.feature, args.approval, args.by, time.time())
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}))
            return 2
        print(json.dumps({"retired": args.feature, "repo": args.repo, "approval": args.approval, "by": args.by}))
        return 0
    steward = SpecSteward(StewardStore(args.db), StewardConfig(enabled=True))
    print(json.dumps(steward.report() if args.cmd == "report" else steward.health(), indent=2,
                     sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
