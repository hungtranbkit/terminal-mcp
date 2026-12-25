"""Code Mode for terminal_turn: several typed, allowlisted reads in one call.

A client that checks the same things over and over (sessions, a few panes,
some supervised tasks) used to spend one MCP round trip -- and one full
response in its context -- per item, every time. This module adds, inside
the one existing `terminal_turn` tool:

* ``batch``     -- up to MAX_OPS typed operations in one call. Only READ
  actions are allowlisted (BATCH_READ_ACTIONS). Every operation is executed by
  calling ``CompactTerminalTools.turn`` itself, so authorization, read grants,
  node routing, redaction, untrusted-output marking and every turn-level guard
  apply exactly as for a single call. Nothing here sends input, takes a lease
  or changes a session. No code is evaluated: operations are data.
* delta         -- every operation result carries a ``digest``. Passing the
  previous digests back (``since``) turns an unchanged result into
  ``{"unchanged": true}``. The digest ignores clock-like fields only.
* filtering     -- per operation ``include`` / ``exclude`` keep or drop pane
  lines by plain, case-insensitive substrings (no regex: bounded CPU) and
  ``max_chars`` caps each pane text further. Filtering only removes text from
  output that was already redacted downstream.
* ``describe``  -- lazy discovery: the action list, or one action's arguments,
  on demand instead of in every prompt.
* ``workflow_save`` / ``workflow_run`` / ``workflow_list`` /
  ``workflow_delete`` -- a named batch stored durably (SQLite), run by name.
  The store keeps the last digests per cursor, so a repeated check returns
  only what changed since the previous run, across reconnects and restarts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

CODE_MODE_ACTIONS = ("batch", "describe", "workflow_save", "workflow_run", "workflow_list", "workflow_delete")

#: Read-only actions a batch may contain. Anything that sends input, creates
#: or deletes, waits, or dispatches is refused with OP_NOT_ALLOWED.
BATCH_READ_ACTIONS = ("inspect", "supervise_status", "list_sessions", "list_nodes", "task_status",
                      "task_batch_status", "describe")

MAX_OPS = 20
MAX_FILTER_TERMS = 10
MAX_FILTER_TERM_CHARS = 100
MAX_OP_CHARS = 16000
MAX_BATCH_RESPONSE_CHARS = 60000
BATCH_BUDGET_SECONDS = 60.0
MAX_WORKFLOWS = 100
MAX_CURSORS_PER_WORKFLOW = 20
_OP_KEYS = frozenset({"id", "action", "target", "targets", "task_id", "task_ids", "idempotency_key",
                      "tail_lines", "compact", "include", "exclude", "max_chars", "args"})
_OP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
#: Pane-text fields a filter applies to (inspect rows carry `tail`).
_TEXT_FIELDS = frozenset({"tail", "output", "last_output"})
#: Keys that change on every read without anything having happened.
_VOLATILE_KEY = re.compile(r"(?:^|_)(?:at|age|ago|ts|time|elapsed|latency|duration|seconds|activity_s|"
                           r"checked|generated|now)(?:_|$)|last_activity", re.IGNORECASE)
_DURATION = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|m|min|mins|minutes|h|hrs|hours)\b",
                       re.IGNORECASE)


def _error(code: str, **extra: Any) -> dict[str, Any]:
    return {"status": "FAILED", "error": code, **extra}


def _terms(value: Any) -> list[str] | None:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if (not isinstance(value, list) or len(value) > MAX_FILTER_TERMS
            or any(not isinstance(t, str) or not t or len(t) > MAX_FILTER_TERM_CHARS for t in value)):
        return None
    return [t.casefold() for t in value]


def validate_ops(ops: Any) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    """(normalized ops, error). Each op gets a stable `id`."""
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPS:
        return None, _error("INVALID_OPS", detail=f"args.ops must be a list of 1..{MAX_OPS} operations",
                            max_ops=MAX_OPS)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            return None, _error("INVALID_OP", index=index, detail="each operation is an object")
        unknown = sorted(set(op) - _OP_KEYS)
        if unknown:
            return None, _error("INVALID_OP", index=index, unknown_keys=unknown, allowed_keys=sorted(_OP_KEYS))
        action = str(op.get("action") or "").strip().lower().replace("-", "_")
        if action not in BATCH_READ_ACTIONS:
            return None, _error("OP_NOT_ALLOWED", index=index, action=action or None,
                                allowed=list(BATCH_READ_ACTIONS),
                                detail="a batch holds read-only actions; send other actions on their own")
        include, exclude = _terms(op.get("include")), _terms(op.get("exclude"))
        if include is None or exclude is None:
            return None, _error("INVALID_FILTER", index=index,
                                detail=f"include/exclude: up to {MAX_FILTER_TERMS} non-empty strings of "
                                       f"<= {MAX_FILTER_TERM_CHARS} chars (plain substrings)")
        max_chars = op.get("max_chars")
        if max_chars is not None and (not isinstance(max_chars, int) or isinstance(max_chars, bool)
                                      or not 1 <= max_chars <= MAX_OP_CHARS):
            return None, _error("INVALID_FILTER", index=index, detail=f"max_chars: 1..{MAX_OP_CHARS}")
        if op.get("args") is not None and not isinstance(op.get("args"), dict):
            return None, _error("INVALID_OP", index=index, detail="args must be an object")
        target = op.get("target")
        op_id = str(op.get("id") or f"{index}:{action}" + (f":{target}" if isinstance(target, str) else ""))[:64]
        if not _OP_ID.match(op_id) or op_id in seen:
            return None, _error("INVALID_OP", index=index, detail="id: unique, [A-Za-z0-9_.:-], <= 64 chars",
                                id=op_id)
        seen.add(op_id)
        out.append({**op, "id": op_id, "action": action, "include": include, "exclude": exclude})
    return out, None


def _filter_text(text: str, include: list[str], exclude: list[str], max_chars: int | None) -> str:
    if include or exclude:
        lines = text.splitlines()
        kept = [ln for ln in lines
                if (not include or any(t in ln.casefold() for t in include))
                and not any(t in ln.casefold() for t in exclude)]
        text = "\n".join(kept)
        if len(kept) != len(lines):
            text += f"\n[filtered: kept {len(kept)} of {len(lines)} lines]"
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars] + f"\n[truncated to {max_chars} chars]"
    return text


def apply_filters(value: Any, op: dict[str, Any]) -> Any:
    include, exclude, max_chars = op["include"], op["exclude"], op.get("max_chars")
    if not (include or exclude or max_chars):
        return value
    if isinstance(value, dict):
        return {k: (_filter_text(v, include, exclude, max_chars) if k in _TEXT_FIELDS and isinstance(v, str)
                    else apply_filters(v, op)) for k, v in value.items()}
    if isinstance(value, list):
        return [apply_filters(v, op) for v in value]
    return value


def _stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in sorted(value.items()) if not _VOLATILE_KEY.search(str(k))}
    if isinstance(value, list):
        return [_stable(v) for v in value]
    if isinstance(value, str):
        return _DURATION.sub("#", value)
    return value


def digest(value: Any) -> str:
    """Change detector: clock-like keys and durations in text are ignored."""
    blob = json.dumps(_stable(value), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def run_batch(turn: Callable[..., dict[str, Any]], ops: list[dict[str, Any]], *,
              since: dict[str, str] | None = None, monotonic: Callable[[], float] = time.monotonic,
              budget_seconds: float = BATCH_BUDGET_SECONDS) -> dict[str, Any]:
    """Run validated ops in order through `turn`; never raises."""
    since = since if isinstance(since, dict) else {}
    deadline = monotonic() + budget_seconds
    results: list[dict[str, Any]] = []
    digests: dict[str, str] = {}
    used = 0
    counts = {"ok": 0, "failed": 0, "unchanged": 0, "skipped": 0}
    for op in ops:
        row: dict[str, Any] = {"id": op["id"], "action": op["action"]}
        if monotonic() > deadline:
            row.update(status="SKIPPED", error="BATCH_BUDGET_EXCEEDED")
            counts["skipped"] += 1
            results.append(row)
            continue
        kwargs = {k: op[k] for k in ("target", "targets", "task_id", "task_ids", "idempotency_key",
                                     "tail_lines", "compact", "args") if op.get(k) is not None}
        try:
            answer = turn(action=op["action"], **kwargs)
        except Exception as exc:  # noqa: BLE001 -- one op never sinks the batch
            answer = _error("OP_EXCEPTION", detail=type(exc).__name__)
        answer = apply_filters(answer, op)
        # The digest is returned once, in the top-level `digests` map.
        digests[op["id"]] = current = digest(answer)
        failed = isinstance(answer, dict) and answer.get("status") == "FAILED"
        row["status"] = "FAILED" if failed else "OK"
        if since.get(op["id"]) == current:
            row["unchanged"] = True
            counts["unchanged"] += 1
        else:
            size = len(json.dumps(answer, ensure_ascii=False, default=str))
            if used + size > MAX_BATCH_RESPONSE_CHARS:
                row.update(result_omitted=True, error="BATCH_RESPONSE_CAP",
                           detail=f"response cap {MAX_BATCH_RESPONSE_CHARS} chars reached; run this op alone")
                digests.pop(op["id"], None)    # not delivered: never report it as seen
            else:
                used += size
                row["result"] = answer
            counts["failed" if failed else "ok"] += 1
        results.append(row)
    return {"status": "OK", "action": "batch", "ops": results, "digests": digests, "counts": counts,
            "untrusted_output": True, "untrusted_fields": ["ops[].result"],
            "limits": {"max_ops": MAX_OPS, "response_chars": MAX_BATCH_RESPONSE_CHARS,
                       "budget_seconds": budget_seconds}}


# --------------------------------------------------------------------------
# Lazy discovery
# --------------------------------------------------------------------------

DESCRIBE: dict[str, str] = {
    "inspect": "target | targets[<=25], tail_lines 1..20, compact. Read-only status + bounded tail.",
    "send": "target, text, idempotency_key. Guarded direct submission.",
    "send_wait": "target, text, timeout, desired_states. Submit then one durable bounded wait.",
    "wait": "target, desired_states, timeout. One durable bounded wait; resume with resume_token.",
    "resume": "resume_token.",
    "supervise": "target, text, title, idempotency_key. Durable supervised task (dt_...).",
    "supervise_status": "task_id | idempotency_key | target. Read-only.",
    "list_sessions": "no args. Read-only.",
    "list_nodes": "no args. Read-only.",
    "task_status": "task_id. Read-only.",
    "task_batch_status": "task_ids. Read-only.",
    "batch": f"args.ops: 1..{MAX_OPS} of {{id?, action in {list(BATCH_READ_ACTIONS)}, target?, targets?, "
             "task_id?, task_ids?, idempotency_key?, tail_lines?, include?[str], exclude?[str], max_chars?}; "
             "args.since: {op id: digest} from a previous answer -> unchanged ops return {unchanged: true}.",
    "describe": "args.name: one action -> its arguments; no name -> the action list.",
    "workflow_save": "args.name, args.ops (as batch). Stores a named read-only batch durably.",
    "workflow_run": "args.name, args.cursor (default 'default'), args.full (ignore last digests). "
                    "Runs it; returns only what changed since the cursor's last run.",
    "workflow_list": "no args.",
    "workflow_delete": "args.name.",
}


def describe(name: Any, actions: tuple[str, ...], aliases: dict[str, str]) -> dict[str, Any]:
    if name in (None, ""):
        return {"status": "OK", "action": "describe", "actions": list(actions),
                "detailed": sorted(DESCRIBE), "batch_read_actions": list(BATCH_READ_ACTIONS),
                "hint": "describe with args.name=<action> for its arguments"}
    key = str(name).strip().lower().replace("-", "_")
    key = aliases.get(key, key)
    if key not in actions:
        return _error("INVALID_ACTION", allowed=list(actions))
    return {"status": "OK", "action": "describe", "name": key,
            "args": DESCRIBE.get(key, "see the terminal_turn tool description"),
            "batchable": key in BATCH_READ_ACTIONS}


# --------------------------------------------------------------------------
# Durable workflows
# --------------------------------------------------------------------------

def default_workflow_path() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "code_mode_workflows.db"


class WorkflowStore:
    """Named read-only batches plus last digests per cursor (SQLite, 0600)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_workflow_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS workflows (name TEXT PRIMARY KEY, ops TEXT NOT NULL, "
                      "created_at REAL NOT NULL, updated_at REAL NOT NULL, cursors TEXT NOT NULL DEFAULT '{}', "
                      "runs INTEGER NOT NULL DEFAULT 0, last_run_at REAL)")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def save(self, name: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
        now = time.time()
        stored = [{k: v for k, v in op.items() if v not in (None, [], {})} for op in ops]
        with self._lock, self._connect() as c:
            exists = c.execute("SELECT 1 FROM workflows WHERE name = ?", (name,)).fetchone()
            if not exists and c.execute("SELECT COUNT(*) FROM workflows").fetchone()[0] >= MAX_WORKFLOWS:
                return _error("WORKFLOW_LIMIT", max_workflows=MAX_WORKFLOWS)
            # Changing the ops resets the cursors: old digests describe other ops.
            c.execute("INSERT INTO workflows (name, ops, created_at, updated_at) VALUES (?, ?, ?, ?) "
                      "ON CONFLICT(name) DO UPDATE SET ops = excluded.ops, updated_at = excluded.updated_at, "
                      "cursors = CASE WHEN workflows.ops = excluded.ops THEN workflows.cursors ELSE '{}' END",
                      (name, json.dumps(stored, sort_keys=True), now, now))
        return {"status": "OK", "action": "workflow_save", "name": name, "ops": len(stored),
                "replaced": bool(exists)}

    def get(self, name: str) -> dict[str, Any] | None:
        with self._connect() as c:
            row = c.execute("SELECT * FROM workflows WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        return {**dict(row), "ops": json.loads(row["ops"]), "cursors": json.loads(row["cursors"])}

    def record_run(self, name: str, ops_json: str, cursor: str, digests: dict[str, str]) -> None:
        """Store this run's digests under `cursor`, only if the ops did not
        change meanwhile. Undelivered (omitted) ops keep their old digest."""
        with self._lock, self._connect() as c:
            row = c.execute("SELECT ops, cursors FROM workflows WHERE name = ?", (name,)).fetchone()
            if row is None or row["ops"] != ops_json:
                return
            cursors = json.loads(row["cursors"])
            merged = {**cursors.get(cursor, {}), **digests}
            cursors[cursor] = merged
            if len(cursors) > MAX_CURSORS_PER_WORKFLOW:
                cursors = dict(list(cursors.items())[-MAX_CURSORS_PER_WORKFLOW:])
            c.execute("UPDATE workflows SET cursors = ?, runs = runs + 1, last_run_at = ? WHERE name = ?",
                      (json.dumps(cursors), time.time(), name))

    def list(self) -> list[dict[str, Any]]:
        with self._connect() as c:
            rows = c.execute("SELECT name, ops, runs, last_run_at, updated_at FROM workflows ORDER BY name"
                             ).fetchall()
        return [{"name": r["name"], "ops": len(json.loads(r["ops"])), "runs": r["runs"],
                 "last_run_at": r["last_run_at"], "updated_at": r["updated_at"]} for r in rows]

    def delete(self, name: str) -> bool:
        with self._lock, self._connect() as c:
            return c.execute("DELETE FROM workflows WHERE name = ?", (name,)).rowcount > 0


def workflow_turn(store: WorkflowStore | None, action: str, args: dict[str, Any] | None,
                  turn: Callable[..., dict[str, Any]], *,
                  monotonic: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    if store is None:
        return _error("WORKFLOWS_UNAVAILABLE", action=action)
    args = args if isinstance(args, dict) else {}
    if action == "workflow_list":
        return {"status": "OK", "action": action, "workflows": store.list()}
    name = args.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        return _error("INVALID_NAME", action=action, detail="args.name: [a-z0-9][a-z0-9_.-]{0,63}")
    if action == "workflow_save":
        ops, err = validate_ops(args.get("ops"))
        if err:
            return {**err, "action": action}
        return store.save(name, ops)
    if action == "workflow_delete":
        if not store.delete(name):
            return _error("WORKFLOW_NOT_FOUND", action=action, name=name)
        return {"status": "OK", "action": action, "name": name, "deleted": True}
    flow = store.get(name)
    if flow is None:
        return _error("WORKFLOW_NOT_FOUND", action=action, name=name)
    cursor = args.get("cursor", "default")
    if not isinstance(cursor, str) or not _NAME.match(cursor):
        return _error("INVALID_NAME", action=action, detail="args.cursor: [a-z0-9][a-z0-9_.-]{0,63}")
    ops, err = validate_ops(flow["ops"])
    if err:
        return {**err, "action": action, "name": name}
    since = {} if args.get("full") is True else flow["cursors"].get(cursor, {})
    result = run_batch(turn, ops, since=since, monotonic=monotonic)
    store.record_run(name, json.dumps(flow["ops"], sort_keys=True), cursor, result["digests"])
    return {**result, "action": action, "name": name, "cursor": cursor, "delta_from_last_run": bool(since)}
