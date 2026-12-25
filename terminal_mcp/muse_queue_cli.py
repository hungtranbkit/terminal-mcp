"""SSH-side CLI Muse uses to drain the muse_tasks queue (docs/MUSE_BRIDGE.md).

Every command prints one JSON object to stdout. ``claim-next`` with an
empty queue prints ``{"task": null}`` and exits 0, so a cron poller can
run it unconditionally. Refusals print ``{"error": code, "detail": ...}``
and exit 1. No network port is opened; this runs over the owner's SSH.

``decisions-list`` / ``decisions-ack`` carry the owner's "Chốt làm" /
"Chốt không làm" clicks from /dashboard/activity to Muse: list the pending
ones, act on each, then ack it by id. ``decisions-list`` first runs the
auto-chốt sweep (owner delegation 2026-12-25, default ON); ``auto-decision``
shows it and ``auto-decision --set on|off`` switches it.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from .muse_queue import TERMINAL_STATUSES, MuseQueueError, MuseTaskStore


def _read_text_arg(value: str | None, file_value: str | None,
                   stdin_flag: bool) -> str | None:
    if stdin_flag:
        return sys.stdin.read()
    if file_value:
        with open(file_value, encoding="utf-8") as fh:
            return fh.read()
    return value


def _delegation_use(store: MuseTaskStore, args: argparse.Namespace) -> dict:
    """An owner delegation is the owner's explicit approval for exactly one
    action on exactly this Muse task -- issued through the dashboard's verified
    Cloudflare Access identity, not task text. VALID records a progress
    milestone with the delegation id and issuer; it never changes status and
    never answers anything else. Idempotent per (task, action)."""
    from .delegation import DelegationError, DelegationStore
    task = store.get(args.task_id)
    if task is None:
        raise MuseQueueError("TASK_NOT_FOUND", f"no muse task {args.task_id}")
    if task.get("status") in TERMINAL_STATUSES:
        raise MuseQueueError("TASK_FINISHED", f"{args.task_id} is {task.get('status')}")
    token = sys.stdin.readline().strip()
    try:
        answer = DelegationStore().use(          # the controller's fixed store only
            token, audience="muse", action=args.action, resource=f"muse:{args.task_id}",
            use_key=f"muse:{args.task_id}:{args.action}", used_by="muse")
    except DelegationError as exc:
        answer = {"valid": False, "reason": exc.code}
    if not answer.get("valid"):
        raise MuseQueueError("DELEGATION_" + str(answer.get("reason")), "not authorized; ask the owner in Muse")
    if not answer.get("replayed"):
        d = answer.get("delegation") or {}
        store.add_progress(args.task_id, (
            f"owner delegation {d.get('id')} (issuer {d.get('issuer')}, verified via "
            f"{d.get('issuer_source')}) authorizes '{args.action}' on this task; "
            f"expires {int(d.get('expires_at') or 0)}"))
    return {"delegation": answer, "task": store.get(args.task_id)}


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

    p = sub.add_parser(
        "delegation-use",
        help="consume an owner delegation (token on stdin) for one action on this task")
    p.add_argument("task_id")
    p.add_argument("--action", required=True)

    p = sub.add_parser(
        "lane-upsert",
        help="create/update one Muse lane shown on /dashboard/activity")
    p.add_argument("--id", dest="lane_id", required=True)
    p.add_argument("--status", default="running",
                   help="running|waiting_approval|blocked|done")
    p.add_argument("--title")
    p.add_argument("--chat")
    p.add_argument("--stage")
    p.add_argument("--blocker", help="empty string clears it")
    p.add_argument("--next-step", dest="next_step", help="empty string clears it")
    p.add_argument("--detail")
    p.add_argument("--chat-id", dest="chat_id",
                   help='Muse chat UUID, or "main" for the main chat; '
                        'empty string clears it')

    p = sub.add_parser("lane-list", help="list Muse lanes, newest first")
    p.add_argument("--limit", type=int, default=100)

    p = sub.add_parser(
        "decisions-list",
        help="owner decisions from /dashboard/activity; pending (un-acked) by default")
    p.add_argument("--all", action="store_true", help="include already-acked decisions")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--json", action="store_true",
                   help="accepted for clarity; output is always JSON")

    p = sub.add_parser("decisions-ack",
                       help="mark an owner decision handled after acting on it")
    p.add_argument("--id", dest="decision_id", required=True)
    p.add_argument("--note", default=None, help="short note on what Muse did")
    p.add_argument("--by", dest="acked_by", default="muse")

    p = sub.add_parser(
        "auto-decision",
        help="show auto-chốt state; --set on|off switches it (off withdraws "
             "pending auto decisions, on auto-chốts eligible cards now)")
    p.add_argument("--set", dest="set_to", choices=("on", "off"), default=None)
    p.add_argument("--by", dest="set_by", default="cli")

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
        elif args.command == "delegation-use":
            out = _delegation_use(store, args)
        elif args.command == "lane-upsert":
            out = {"lane": store.upsert_lane(
                args.lane_id, status=args.status, title=args.title,
                chat=args.chat, stage=args.stage, blocker=args.blocker,
                next_step=args.next_step, detail=args.detail,
                chat_id=args.chat_id)}
        elif args.command == "lane-list":
            out = {"lanes": store.list_lanes(args.limit)}
        elif args.command == "decisions-list":
            # Auto-chốt sweep first, so the 10-minute sync loop picks up
            # eligible cards even when nobody has the board open. A sweep
            # failure must not hide the decisions already recorded.
            out = {}
            try:
                out["auto_created"] = [d["id"] for d in store.sweep_auto_decisions()]
            except (MuseQueueError, sqlite3.Error) as exc:
                out["auto_sweep_error"] = getattr(exc, "code", type(exc).__name__)
            out["auto_decision"] = store.get_auto_decision()
            out["decisions"] = store.list_decisions(pending_only=not args.all,
                                                    limit=args.limit)
        elif args.command == "decisions-ack":
            decision, newly = store.ack_decision(args.decision_id, acked_by=args.acked_by,
                                                 note=args.note)
            # withdrawn: the owner switched auto-chốt off before this ack --
            # the auto decision was rescinded; do not act on it.
            out = {"decision": decision, "already_acked": not newly,
                   "withdrawn": bool(decision.get("withdrawn"))}
        elif args.command == "auto-decision":
            if args.set_to is None:
                out = {"auto_decision": store.get_auto_decision()}
            else:
                result = store.set_auto_decision(args.set_to == "on",
                                                 updated_by=args.set_by)
                out = {"auto_decision": result["auto_decision"],
                       "withdrawn": [d["id"] for d in result["withdrawn"]],
                       "created": [d["id"] for d in result["created"]]}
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
