"""SSH-side CLI Muse uses to drain the muse_tasks queue (docs/MUSE_BRIDGE.md).

Every command prints one JSON object to stdout. ``claim-next`` with an
empty queue prints ``{"task": null}`` and exits 0, so a cron poller can
run it unconditionally. Refusals print ``{"error": code, "detail": ...}``
and exit 1. No network port is opened; this runs over the owner's SSH.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from .muse_queue import MuseQueueError, MuseTaskStore


def _read_text_arg(value: str | None, file_value: str | None,
                   stdin_flag: bool) -> str | None:
    if stdin_flag:
        return sys.stdin.read()
    if file_value:
        with open(file_value, encoding="utf-8") as fh:
            return fh.read()
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="terminal-mcp-muse-queue")
    parser.add_argument("--db", default=None,
                        help="muse_tasks.db path (default: state dir / env)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("submit", help="enqueue a task (testing / manual)")
    p.add_argument("--prompt", required=True)
    p.add_argument("--title")
    p.add_argument("--context")
    p.add_argument("--acceptance")
    p.add_argument("--limits")
    p.add_argument("--source", default="cli")
    p.add_argument("--idempotency-key")

    p = sub.add_parser("list-queued", help="list queued tasks, oldest first")
    p.add_argument("--limit", type=int, default=20)

    sub.add_parser("count-queued",
                   help="print {\"queued\": n} only; hook-poller probe")
    sub.add_parser("claim-next", help="atomically claim oldest queued task")

    p = sub.add_parser("show", help="show one task")
    p.add_argument("task_id")

    p = sub.add_parser("heartbeat", help="refresh a claimed task's heartbeat")
    p.add_argument("task_id")

    p = sub.add_parser("set-status", help="running|waiting_approval|done|failed|cancelled")
    p.add_argument("task_id")
    p.add_argument("status")
    p.add_argument("--result", default=None)
    p.add_argument("--result-file", default=None)
    p.add_argument("--result-stdin", action="store_true")
    p.add_argument("--error", default=None)
    p.add_argument("--approval-note", default=None)

    p = sub.add_parser("progress",
                       help="record one progress milestone on a task")
    p.add_argument("task_id")
    p.add_argument("--note", default=None)
    p.add_argument("--note-stdin", action="store_true")

    p = sub.add_parser("cancel", help="cancel a non-terminal task")
    p.add_argument("task_id")

    args = parser.parse_args(argv)
    try:
        store = MuseTaskStore(args.db)
        if args.command == "submit":
            out: dict = {"task": store.submit(
                args.prompt, title=args.title, context=args.context,
                acceptance=args.acceptance, limits=args.limits,
                source=args.source, idempotency_key=args.idempotency_key)}
        elif args.command == "list-queued":
            out = {"tasks": store.list_queued(args.limit)}
        elif args.command == "count-queued":
            out = {"queued": store.count_queued()}
        elif args.command == "claim-next":
            out = {"task": store.claim_next()}
        elif args.command == "show":
            task = store.get(args.task_id)
            if task is None:
                raise MuseQueueError("TASK_NOT_FOUND", f"no muse task {args.task_id}")
            out = {"task": task}
        elif args.command == "heartbeat":
            out = {"task": store.heartbeat(args.task_id)}
        elif args.command == "set-status":
            chosen = sum(x is not None and x is not False
                         for x in (args.result, args.result_file, args.result_stdin))
            if chosen > 1:
                raise MuseQueueError(
                    "INVALID_ARGUMENT",
                    "pass only one of --result/--result-file/--result-stdin")
            result = _read_text_arg(args.result, args.result_file, args.result_stdin)
            out = {"task": store.set_status(
                args.task_id, args.status, result_md=result,
                error=args.error, approval_note=args.approval_note)}
        elif args.command == "progress":
            if (args.note is None) == (not args.note_stdin):
                raise MuseQueueError(
                    "INVALID_ARGUMENT",
                    "pass exactly one of --note/--note-stdin")
            note = sys.stdin.read() if args.note_stdin else args.note
            out = {"task": store.add_progress(args.task_id, note)}
        elif args.command == "cancel":
            out = {"task": store.cancel(args.task_id)}
        else:  # pragma: no cover - argparse enforces the set
            raise MuseQueueError("INVALID_ARGUMENT", args.command)
    except MuseQueueError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail},
                         ensure_ascii=False))
        return 1
    except (OSError, sqlite3.Error, UnicodeDecodeError) as exc:
        # Hook poller parses JSON; a traceback would break it. No path or
        # content in the detail beyond the OS/sqlite message itself.
        print(json.dumps({"error": "MUSE_QUEUE_UNAVAILABLE",
                          "detail": type(exc).__name__},
                         ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
