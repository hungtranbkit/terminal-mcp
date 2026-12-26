"""Code Mode for terminal_turn: several typed, allowlisted reads in one call.

A client that checks the same things over and over (sessions, a few panes,
some supervised tasks) used to spend one MCP round trip -- and one full
response in its context -- per item, every time. This module adds, inside
the one existing `terminal_turn` tool:

* ``batch``     -- up to MAX_OPS typed operations in one call. Only READ
  actions are allowlisted (BATCH_READ_ACTIONS). Every operation is executed by
  calling ``CompactTerminalTools.turn`` itself, so authorization, read grants,
  node routing, redaction, untrusted-output marking and every turn-level guard
  apply exactly as for a single call, and each op does exactly what the same
  single call does -- no more. No code is evaluated: operations are data.
* delta         -- the answer carries one ``digest`` per operation. Passing
  those digests back (``since``) turns an unchanged result into
  ``{"unchanged": true}``. The digest ignores clock-like keys and the short
  elapsed-time counters agents print (``12s``); anything else is a change.
  The delta base is always what the CLIENT sends: the server never marks a
  result as seen, so a lost response can never hide a change.
* filtering     -- per operation ``include`` / ``exclude`` keep or drop pane
  lines by plain, case-insensitive substrings (no regex: bounded CPU) and
  ``max_chars`` keeps only the newest characters of each pane text. Filtering only removes text from
  output that was already redacted downstream.
* ``describe``  -- lazy discovery: the action list, or one action's arguments,
  on demand instead of in every prompt.
* ``workflow_save`` / ``workflow_run`` / ``workflow_list`` /
  ``workflow_delete`` -- a named batch stored durably (SQLite, bounded), run
  by name from any client and across restarts; ``workflow_run`` takes the same
  ``since`` as ``batch``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

CODE_MODE_ACTIONS = ("batch", "describe", "workflow_save", "workflow_run", "workflow_list", "workflow_delete")

#: Read-only actions a batch may contain. Anything that sends input, creates
#: or deletes, waits, or dispatches is refused with OP_NOT_ALLOWED.
#: supervise_status is deliberately absent: it refreshes (and may advance) the
#: supervised task. task_status with a dt_ id reads the same task without
#: refreshing it.
BATCH_READ_ACTIONS = ("inspect", "list_sessions", "list_nodes", "task_status", "task_batch_status",
                      "describe")

MAX_OPS = 20
MAX_FILTER_TERMS = 10
MAX_FILTER_TERM_CHARS = 100
MAX_OP_CHARS = 16000
MAX_BATCH_RESPONSE_CHARS = 60000
#: Soft time budget for one batch: an op starts only if the time used so far
#: plus the slowest op seen so far still fits. This keeps a batch of normal
#: reads well inside the ChatGPT sidecar's 30s backend timeout, but it is NOT
#: a hard bound -- an op that turns out slow (e.g. a hung node) runs to the
#: same limits as the single call; split such checks into separate batches.
BATCH_BUDGET_SECONDS = 12.0
MAX_WORKFLOWS = 100
MAX_WORKFLOW_CHARS = 32000
MAX_OP_TARGETS = 25
MAX_OP_TASK_IDS = 100
MAX_OP_STRING_CHARS = 200
MAX_OP_ARGS_CHARS = 2000
_OP_KEYS = frozenset({"id", "action", "target", "targets", "task_id", "task_ids", "idempotency_key",
                      "tail_lines", "compact", "include", "exclude", "max_chars", "args"})
_OP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
#: Pane-text fields a filter applies to (inspect rows carry `tail`).
_TEXT_FIELDS = frozenset({"tail", "output", "last_output"})
#: Fields whose elapsed-time counters ("12s") are ignored by the digest.
_DURATION_FIELDS = _TEXT_FIELDS | {"reason", "next_action"}
#: Keys that change on every read without anything having happened.
#: Clock-like keys only: an exact name or a time-unit SUFFIX (never a prefix,
#: so `at_risk`, `status`, `state` always count).
#: `activity` is list_sessions' tmux last-output time; the pane's own inspect
#: op shows the actual change. CPU/RAM figures are real data and do count, so
#: list_nodes is rarely "unchanged" on a busy node.
_VOLATILE_KEY = re.compile(r"^(?:ts|time|now|timestamp|activity|idle_since)$|_(?:at|ts|s|ms|seconds)$")
#: Elapsed-time counters agents print: "12s", "450ms", "1m 23s", "2h 5m".
#: A lone "250m" (millicores) or "2h", and sizes such as "900M", still count.
_DURATION = re.compile(r"\b(?:\d+h[ \t]+)?(?:\d+m[ \t]+)?\d+(?:\.\d+)?(?:ms|s)\b|\b\d+h[ \t]+\d+m\b")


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
        if err := _bounds_error(op, index):
            return None, err
        op_id = op.get("id")
        if op_id is None:
            op_id = f"{index}:{action}"
        elif not isinstance(op_id, str) or not _OP_ID.fullmatch(op_id):
            return None, _error("INVALID_OP", index=index, detail="id: [A-Za-z0-9_.:-], <= 64 chars")
        if op_id in seen:
            return None, _error("INVALID_OP", index=index, detail="id: unique, [A-Za-z0-9_.:-], <= 64 chars",
                                id=op_id)
        seen.add(op_id)
        out.append({**op, "id": op_id, "action": action, "include": include, "exclude": exclude})
    return out, None


def _bounds_error(op: dict[str, Any], index: int) -> dict[str, Any] | None:
    for key in ("target", "task_id", "idempotency_key"):
        value = op.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > MAX_OP_STRING_CHARS):
            return _error("INVALID_OP", index=index, detail=f"{key}: a string of <= {MAX_OP_STRING_CHARS} chars")
    for key, limit in (("targets", MAX_OP_TARGETS), ("task_ids", MAX_OP_TASK_IDS)):
        value = op.get(key)
        if value is not None and (not isinstance(value, list) or len(value) > limit or any(
                not isinstance(v, str) or len(v) > MAX_OP_STRING_CHARS for v in value)):
            return _error("INVALID_OP", index=index,
                          detail=f"{key}: up to {limit} strings of <= {MAX_OP_STRING_CHARS} chars")
    if op.get("args") is not None and len(json.dumps(op["args"], default=str)) > MAX_OP_ARGS_CHARS:
        return _error("INVALID_OP", index=index, detail=f"args: <= {MAX_OP_ARGS_CHARS} chars of JSON")
    return None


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
        text = f"[kept the last {max_chars} chars]\n" + text[-max_chars:]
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
    """Drop clock-like SCALAR fields; blank elapsed counters in pane text only.
    Names, branches, ids and nested records are always compared in full."""
    if isinstance(value, dict):
        out = {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            if _VOLATILE_KEY.search(str(k)) and not isinstance(v, (dict, list)):
                continue
            out[k] = _DURATION.sub("#", v) if k in _DURATION_FIELDS and isinstance(v, str) else _stable(v)
        return out
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def digest(value: Any) -> str:
    """Change detector: clock-like keys and durations in text are ignored."""
    blob = json.dumps(_stable(value), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


#: A row or op in one of these states (or with input_required / an error) is a
#: blocker: it is ALWAYS returned in full, never as "unchanged".
BLOCKER_STATES = frozenset({"WAITING_INPUT", "WAITING_APPROVAL", "BLOCKED", "STUCK_COMPOSER",
                            "DISPATCH_UNCERTAIN", "FAILED", "ERROR", "NEEDS_INPUT", "NEEDS_HUMAN",
                            "NEEDS_REWORK", "NEEDS_DECISION", "RECOVERY_REQUIRED", "OFFLINE", "UNREACHABLE",
                            # queue statuses the queue service itself flags for attention
                            "PAUSED", "WAITING_SESSION", "DELIVERY_UNKNOWN",
                            "DEGRADED", "POST_COMPLETION_ADVISORY"})
#: Fields whose every value except the healthy one needs attention.
_HEALTHY = {"attention_state": "NONE", "health_state": "EXECUTION_OK"}
_STATE_KEYS = ("state", "status", "task_state", "lifecycle_state")
_PROBLEM_KEYS = ("error", "tail_error", "last_error", "dispatch_blocker")
#: Pane text is untrusted program output: never interpreted as a state.
_SKIP_KEYS = _TEXT_FIELDS | {"reason", "next_action", "detail"}
#: Multi-row results that get row-level delta: (action, list key, row id key).
_ROW_LISTS = {"inspect": ("targets", "target"), "task_batch_status": ("tasks", "task_id")}


def is_blocker(value: Any, _depth: int = 0) -> bool:
    """True if ANYWHERE in a row/op answer (bounded depth) something reports a
    state a human or the caller must act on: a blocker state under a state
    key, input_required, or a non-empty error / dispatch_blocker. Deliberately
    broad -- a false positive only costs sending that op/row in full."""
    if _depth > 8:
        return False
    if isinstance(value, list):
        return any(is_blocker(v, _depth + 1) for v in value)
    if not isinstance(value, dict):
        return False
    if value.get("input_required") is True or value.get("requires_user_action") is True:
        return True
    for key in _PROBLEM_KEYS:
        if value.get(key):
            return True
    for key in _STATE_KEYS:
        if str(value.get(key) or "").upper() in BLOCKER_STATES:
            return True
    for key, healthy in _HEALTHY.items():
        if value.get(key) and str(value[key]).upper() != healthy:
            return True
    return any(is_blocker(v, _depth + 1) for k, v in value.items()
               if k not in _SKIP_KEYS and isinstance(v, (dict, list)))


def _rows_of(action: str, answer: Any) -> tuple[list[Any], str] | None:
    spec = _ROW_LISTS.get(action)
    if spec is None or not isinstance(answer, dict) or not isinstance(answer.get("result"), dict):
        return None
    rows = answer["result"].get(spec[0])
    return (rows, spec[1]) if isinstance(rows, list) and len(rows) > 1 else None


def _route(op: dict[str, Any], answer: Any, since: dict[str, str],
           digests: dict[str, str], row_delta: bool = False) -> tuple[str, Any]:
    """Adaptive routing for one op answer -> (route, payload).

    unchanged : the whole op equals the client's previous digest (and no blocker)
    rows      : a multi-row op where only some rows changed -> only those rows
                (unchanged rows become {<id key>: ..., "unchanged": true})
    full      : everything else -- first sight, most rows changed, any doubt.
    Row digests are always recorded so the next call can use them."""
    op_id = op["id"]
    current = digests[op_id]
    listed = _rows_of(op["action"], answer) if row_delta else None
    if listed is not None:              # recorded even when the op is unchanged
        rows, key = listed
        row_digests = [digest(r) for r in rows]
        for i, d in enumerate(row_digests):
            digests[f"{op_id}#{i}"] = d
    if since.get(op_id) == current and not is_blocker(answer):
        return "unchanged", None
    if listed is None:
        return "full", answer
    same = [since.get(f"{op_id}#{i}") == d and not is_blocker(rows[i]) for i, d in enumerate(row_digests)]
    if not any(same):
        return "full", answer
    rendered = [{key: r.get(key) if isinstance(r, dict) else None, "unchanged": True} if same[i] else r
                for i, r in enumerate(rows)]
    spec = _ROW_LISTS[op["action"]][0]
    return "rows", {**answer, "result": {**answer["result"], spec: rendered}}


def run_batch(turn: Callable[..., dict[str, Any]], ops: list[dict[str, Any]], *,
              since: dict[str, str] | None = None, monotonic: Callable[[], float] = time.monotonic,
              budget_seconds: float = BATCH_BUDGET_SECONDS, row_delta: bool = False) -> dict[str, Any]:
    """Run validated ops in order through `turn`; never raises."""
    since = since if isinstance(since, dict) else {}
    started = monotonic()
    slowest = 0.0
    results: list[dict[str, Any]] = []
    digests: dict[str, str] = {}
    used = 0
    counts = {"ok": 0, "failed": 0, "unchanged": 0, "skipped": 0}
    routes = {"unchanged": 0, "rows": 0, "full": 0, "fallback": 0}
    for op in ops:
        row: dict[str, Any] = {"id": op["id"], "action": op["action"]}
        if monotonic() - started + slowest > budget_seconds:
            row.update(status="SKIPPED", error="BATCH_BUDGET_EXCEEDED")
            counts["skipped"] += 1
            results.append(row)
            continue
        kwargs = {k: op[k] for k in ("target", "targets", "task_id", "task_ids", "idempotency_key",
                                     "tail_lines", "compact", "args") if op.get(k) is not None}
        op_started = monotonic()
        try:
            answer = turn(action=op["action"], **kwargs)
        except Exception as exc:  # noqa: BLE001 -- one op never sinks the batch
            answer = _error("OP_EXCEPTION", detail=type(exc).__name__)
        slowest = max(slowest, monotonic() - op_started)
        answer = apply_filters(answer, op)
        # Digests are returned once, in the top-level `digests` map.
        digests[op["id"]] = digest(answer)
        failed = isinstance(answer, dict) and answer.get("status") == "FAILED"
        row["status"] = "FAILED" if failed else "OK"
        try:
            route, payload = _route(op, answer, since, digests, row_delta)
        except Exception:  # noqa: BLE001 -- safe fallback: the full answer, never a hidden one
            route, payload = "fallback", answer
        routes[route] += 1
        if route == "unchanged":
            row["unchanged"] = True
            counts["unchanged"] += 1
        else:
            if route == "rows":
                row["route"] = "rows"
            answer = payload
            size = len(json.dumps(answer, ensure_ascii=False, default=str))
            if used + size > MAX_BATCH_RESPONSE_CHARS:
                row.update(result_omitted=True, error="BATCH_RESPONSE_CAP",
                           detail=f"response cap {MAX_BATCH_RESPONSE_CHARS} chars reached; run this op alone")
                for key in [k for k in digests if k == op["id"] or k.startswith(op["id"] + "#")]:
                    digests.pop(key)           # not delivered: never report it as seen
            else:
                used += size
                row["result"] = answer
            counts["failed" if failed else "ok"] += 1
        results.append(row)
    return {"status": "OK", "action": "batch", "ops": results, "digests": digests, "counts": counts,
            "routes": routes,
            "untrusted_output": True, "untrusted_fields": ["ops[].result"],
            "limits": {"max_ops": MAX_OPS, "response_chars": MAX_BATCH_RESPONSE_CHARS,
                       "budget_seconds": budget_seconds}}


#: Internal: set only by with_etag -- row-level delta is part of the compact
#: (etag) form, so existing args.since clients see no change in shape.
ROW_DELTA_FLAG = "_row_delta"


class DeltaCache:
    """Content-addressed digest maps for the compact delta form (TokenGuard V1).

    `put(digests)` returns etag = hash(digests); `get(etag)` returns that exact
    map. Entries are immutable, so a lost answer cannot hide a change: the
    client's previous etag still names what it actually received. Bounded LRU
    in memory; an unknown or evicted etag simply means full answers."""

    def __init__(self, max_entries: int = 1024, ttl_seconds: float = 86400.0,
                 clock: Callable[[], float] = time.monotonic, max_digests: int = 100_000) -> None:
        self.max_entries, self.ttl, self.clock = max_entries, ttl_seconds, clock
        self.max_digests = max_digests          # total digests held (bounds memory, ~10 MiB)
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, dict[str, str]]] = {}
        self._held = 0

    def _drop(self, etag: str) -> None:
        item = self._items.pop(etag, None)
        if item is not None:
            self._held -= len(item[1])

    def put(self, digests: dict[str, str]) -> str:
        etag = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()[:20]
        if len(digests) > self.max_digests:
            return etag                         # not kept: the next call is simply answered in full
        with self._lock:
            now = self.clock()
            for old in [e for e, (t, _) in self._items.items() if now - t > self.ttl]:
                self._drop(old)
            self._drop(etag)
            self._items[etag] = (now, dict(digests))
            self._held += len(digests)
            while self._items and (len(self._items) > self.max_entries or self._held > self.max_digests):
                self._drop(next(iter(self._items)))
        return etag

    def get(self, etag: Any) -> dict[str, str]:
        if not isinstance(etag, str) or not etag:
            return {}
        with self._lock:
            item = self._items.get(etag)
            if item is None or self.clock() - item[0] > self.ttl:
                self._drop(etag)
                return {}
            self._items.pop(etag)
            self._items[etag] = item            # most recently used last
            return dict(item[1])


def with_etag(args: dict[str, Any], cache: DeltaCache | None,
              run: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """`args.since_etag` (null on the first call) selects the compact delta
    form: the client echoes one etag instead of the digest map, and the answer
    carries `etag` instead of `digests`. Without it nothing changes."""
    args = {k: v for k, v in args.items() if k != ROW_DELTA_FLAG}
    if "since_etag" not in args or cache is None:
        return run(args)
    if args.get("since") is not None:
        return _error("INVALID_SINCE", action=args.get("action"),
                      detail="pass args.since or args.since_etag, not both")
    known = cache.get(args.get("since_etag"))
    result = run({**{k: v for k, v in args.items() if k != "since_etag"}, "since": known, ROW_DELTA_FLAG: True})
    if isinstance(result, dict) and isinstance(result.get("digests"), dict):
        result = dict(result)
        digests = result.pop("digests")
        result["etag"] = cache.put(digests)
        result["delta_base"] = "known" if known else "none"
    return result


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
    "supervise_status": "task_id | idempotency_key | target. Refreshes the task (may advance it); "
                        "not batchable -- in a batch use task_status with the dt_ id.",
    "list_sessions": "no args. Read-only.",
    "list_nodes": "no args. Read-only.",
    "task_status": "task_id. Read-only.",
    "task_batch_status": "task_ids. Read-only.",
    "batch": f"args.ops: 1..{MAX_OPS} of {{id?, action in {list(BATCH_READ_ACTIONS)}, target?, targets?, "
             "task_id?, task_ids?, idempotency_key?, tail_lines?, include?[str], exclude?[str], max_chars?}; "
             "args.since: {op id: digest} from a previous answer -> unchanged ops return {unchanged: true}; "
             "or args.since_etag (null first) -> a short `etag` instead of `digests`. "
             "With since_etag multi-row ops return only changed rows; blockers always shown.",
    "describe": "args.name: one action -> its arguments; no name -> the action list.",
    "workflow_save": "args.name, args.ops (as batch). Stores a named read-only batch durably.",
    "workflow_run": "args.name, args.since or args.since_etag (as for batch).",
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
    """Named read-only batches (SQLite, 0600, bounded)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_workflow_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as c:
            c.execute("CREATE TABLE IF NOT EXISTS workflows (name TEXT PRIMARY KEY, ops TEXT NOT NULL, "
                      "created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def save(self, name: str, ops: list[dict[str, Any]]) -> dict[str, Any]:
        stored = json.dumps([{k: v for k, v in op.items() if v not in (None, [], {})} for op in ops],
                            sort_keys=True)
        if len(stored) > MAX_WORKFLOW_CHARS:
            return _error("WORKFLOW_TOO_LARGE", max_chars=MAX_WORKFLOW_CHARS)
        now = time.time()
        with self._lock, self._connect() as c:
            c.execute("BEGIN IMMEDIATE")
            exists = c.execute("SELECT 1 FROM workflows WHERE name = ?", (name,)).fetchone()
            if not exists and c.execute("SELECT COUNT(*) FROM workflows").fetchone()[0] >= MAX_WORKFLOWS:
                c.execute("ROLLBACK")
                return _error("WORKFLOW_LIMIT", max_workflows=MAX_WORKFLOWS)
            c.execute("INSERT INTO workflows (name, ops, created_at, updated_at) VALUES (?, ?, ?, ?) "
                      "ON CONFLICT(name) DO UPDATE SET ops = excluded.ops, updated_at = excluded.updated_at",
                      (name, stored, now, now))
            c.execute("COMMIT")
        return {"status": "OK", "action": "workflow_save", "name": name, "ops": len(ops),
                "replaced": bool(exists)}

    def get(self, name: str) -> list[dict[str, Any]] | None:
        with self._connect() as c:
            row = c.execute("SELECT ops FROM workflows WHERE name = ?", (name,)).fetchone()
        return None if row is None else json.loads(row["ops"])

    def list(self) -> list[dict[str, Any]]:
        with self._connect() as c:
            rows = c.execute("SELECT name, ops, updated_at FROM workflows ORDER BY name").fetchall()
        return [{"name": r["name"], "ops": len(json.loads(r["ops"])), "updated_at": r["updated_at"]}
                for r in rows]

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
    if not isinstance(name, str) or not _NAME.fullmatch(name):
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
    stored = store.get(name)
    if stored is None:
        return _error("WORKFLOW_NOT_FOUND", action=action, name=name)
    since = args.get("since")
    if since is not None and not isinstance(since, dict):
        return _error("INVALID_SINCE", action=action, detail="args.since is the `digests` object of a previous answer")
    ops, err = validate_ops(stored)
    if err:
        return {**err, "action": action, "name": name}
    return {**run_batch(turn, ops, since=since, monotonic=monotonic, row_delta=args.get(ROW_DELTA_FLAG) is True),
            "action": action, "name": name}
