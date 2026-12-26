"""Dem loi goi tung MCP tool -- diem mu cuoi cung cua audit.

`input_audit` chi ghi cac hanh dong GHI (send_text/create_session/...), va no
ghi ten hanh dong LOI chu khong phai ten tool: `terminal_send_task` va
`terminal_send_text` deu hien ra la "send_text". Cac loi goi DOC
(`terminal_tail`, `terminal_status`, `terminal_batch_inspect`) khong duoc ghi
o dau ca -- ma do gan nhu chac chan la nhom dong nhat.

Hau qua do duoc 2026-09-21: mot hoi thoai ChatGPT lai terminal truc tiep tich
tu 377 khoi "Called tool", trong khi mot hoi thoai giao viec cho session Claude
chi co 7. Khong the biet 377 do la tail-poll, la churn session, hay gi khac,
nen moi toi uu deu la doan. Module nay ghi dung mot dong moi loi goi tool.

Nguyen tac: KHONG BAO GIO lam hong mot loi goi tool. Moi loi ghi deu nuot.
"""
from __future__ import annotations

import functools
import inspect
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCAL = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT    NOT NULL,
    tool        TEXT    NOT NULL,
    session     TEXT,
    ok          INTEGER NOT NULL,
    latency_ms  REAL,
    action      TEXT,
    req_chars   INTEGER,
    resp_chars  INTEGER,
    resp_bytes  INTEGER
);
CREATE INDEX IF NOT EXISTS tool_calls_ts   ON tool_calls(timestamp);
CREATE INDEX IF NOT EXISTS tool_calls_tool ON tool_calls(tool);
"""

# terminal_turn la mot tool nhung nhieu hanh vi: inspect, send, send_wait,
# wait, resume. Chung khac nhau ca ve chi phi lan y nghia -- send_wait chan
# cho toi khi lenh chay xong, inspect thi khong -- nen gop chung vao mot ten
# tool lam moi con so trung binh thanh vo nghia. Do duoc 2026-09-21:
# terminal_turn p50 3.0s nhung p90 23.1s va max 61.5s, va khong the noi
# nhung lan 60 giay do la send_wait dung nghia hay mot duong khac dang bo
# qua sync_wait_budget_ms (20s theo chinh phan hoi cua no).
_ACTION_KEYS = ("action", "desired_states", "mode")

# TokenGuard V1: kich thuoc payload (chi so, KHONG luu noi dung) de do token
# ma client model phai doc. Giu toi da N ngay (mac dinh 400), xoa toi da moi
# gio mot lan ngay trong record() -- re, khong can timer rieng.
DEFAULT_RETENTION_DAYS = 400
_PRUNE_EVERY_SECONDS = 3600.0

# Doi so nao dang ra ten session, theo thu tu uu tien.
_SESSION_KEYS = ("session", "target", "name", "binding", "session_name")


def default_path() -> Path:
    override = os.environ.get("TERMINAL_MCP_TOOL_METRICS_DB")
    if override:
        return Path(override).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return base / "terminal-mcp" / "tool_calls.db"


class ToolMetricsStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(SCHEMA)
            self._migrate(connection)
            connection.commit()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _migrate(self, connection: sqlite3.Connection) -> None:
        """Them cot `action` vao db da ton tai. ALTER TABLE tren SQLite la
        thao tac metadata, khong viet lai bang, nen an toan voi db dang chay."""
        cols = {r[1] for r in connection.execute("PRAGMA table_info(tool_calls)")}
        # Two servers (full + observer) may migrate the same db at once: a
        # column the other one just added is fine, anything else is not.
        for col, kind in (("action", "TEXT"), ("req_chars", "INTEGER"), ("resp_chars", "INTEGER"),
                          ("resp_bytes", "INTEGER")):
            if col not in cols:
                try:
                    connection.execute(f"ALTER TABLE tool_calls ADD COLUMN {col} {kind}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def record(self, tool: str, session: str | None, ok: bool,
               latency_ms: float, action: str | None = None, *,
               req_chars: int | None = None, resp_chars: int | None = None,
               resp_bytes: int | None = None) -> None:
        try:
            with closing(self._connect()) as connection:
                connection.execute(
                    "INSERT INTO tool_calls (timestamp, tool, session, ok, latency_ms, action,"
                    " req_chars, resp_chars, resp_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (datetime.now(timezone.utc).isoformat(), tool, session,
                     int(ok), round(latency_ms, 2), action, req_chars, resp_chars, resp_bytes))
                connection.commit()
                self._maybe_prune(connection)
        except Exception:
            pass          # do luong khong bao gio duoc lam hong viec that

    def _maybe_prune(self, connection: sqlite3.Connection) -> None:
        now = time.monotonic()
        last = getattr(self, "_last_prune", None)
        if last is not None and now - last < _PRUNE_EVERY_SECONDS:
            return
        self._last_prune = now
        self.prune_older_than(retention_days(), connection=connection)

    def prune_older_than(self, days: float, *, connection: sqlite3.Connection | None = None) -> int:
        cutoff = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).isoformat()
        try:
            if connection is not None:
                cur = connection.execute("DELETE FROM tool_calls WHERE timestamp < ?", (cutoff,))
                connection.commit()
                return cur.rowcount
            with closing(self._connect()) as conn:
                cur = conn.execute("DELETE FROM tool_calls WHERE timestamp < ?", (cutoff,))
                conn.commit()
                return cur.rowcount
        except Exception:
            return 0

    def prune(self, keep_rows: int = 200_000) -> int:
        try:
            with closing(self._connect()) as connection:
                cur = connection.execute(
                    "DELETE FROM tool_calls WHERE id NOT IN "
                    "(SELECT id FROM tool_calls ORDER BY id DESC LIMIT ?)",
                    (keep_rows,))
                connection.commit()
                return cur.rowcount
        except Exception:
            return 0

    def summary(self, since_sec: float = 3600) -> list[dict[str, Any]]:
        cutoff = datetime.fromtimestamp(time.time() - since_sec, timezone.utc).isoformat()
        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    "SELECT tool, COUNT(*) n, SUM(ok=0) loi, ROUND(AVG(latency_ms),1) ms"
                    " FROM tool_calls WHERE timestamp >= ?"
                    " GROUP BY tool ORDER BY n DESC", (cutoff,)).fetchall()
            return [{"tool": r[0], "calls": r[1], "errors": r[2], "avg_ms": r[3]}
                    for r in rows]
        except Exception:
            return []


def retention_days() -> float:
    try:
        days = float(os.environ.get("TERMINAL_MCP_TOOL_METRICS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))
    except ValueError:
        days = DEFAULT_RETENTION_DAYS
    return min(max(days, 1.0), 3650.0)


def client_text(value: Any) -> str:
    """The text a client model actually receives for a tool result: the MCP
    SDK sends non-string results as pydantic_core.to_json(result,
    fallback=str, indent=2) (mcp/server/mcpserver/utilities/func_metadata.py)."""
    if isinstance(value, str):
        return value
    try:
        import pydantic_core
        return pydantic_core.to_json(value, fallback=str, indent=2).decode()
    except Exception:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def payload_size(value: Any, *, response: bool = False) -> tuple[int, int] | None:
    """(chars, utf-8 bytes); None if not measurable. A response is sized as
    the client-visible text (client_text); a request as the compact JSON
    arguments a client sends. Only numbers are kept, never the payload."""
    try:
        text = client_text(value) if response else (value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), default=str))
        return len(text), len(text.encode("utf-8", "replace"))
    except Exception:
        return None


def sent_arguments(kwargs: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    """The arguments a client actually sent: the MCP SDK calls a tool with
    every parameter filled in, so drop the ones still at their default."""
    sent = {}
    for name, value in kwargs.items():
        try:
            if name in defaults and value == defaults[name]:
                continue
        except Exception:  # noqa: BLE001 -- uncomparable: count it
            pass
        sent[name] = value
    return sent


def _action_of(kwargs: dict[str, Any]) -> str | None:
    """Hanh vi cu the ben trong mot tool da nang."""
    for key in _ACTION_KEYS:
        value = kwargs.get(key)
        if isinstance(value, str) and value:
            return value[:40]
        if isinstance(value, (list, tuple)) and value:
            return ",".join(str(v) for v in value)[:40]
    return None


def _session_of(kwargs: dict[str, Any]) -> str | None:
    for key in _SESSION_KEYS:
        value = kwargs.get(key)
        if isinstance(value, str) and value:
            return value[:120]
    return None


def instrument(server: Any, store: ToolMetricsStore) -> None:
    """Boc `server.tool` sao cho MOI tool dang ky sau day deu duoc dem.

    Boc mot lan o day thay vi sua 280 cho dang ky. functools.wraps giu
    __name__/__doc__/__annotations__ va dat __wrapped__, nen inspect.signature
    ma FastMCP dung de dung schema van nhin thay ham goc.
    """
    original = server.tool

    def counting_tool(*t_args: Any, **t_kwargs: Any) -> Callable:
        decorate = original(*t_args, **t_kwargs)

        def wrap(fn: Callable) -> Callable:
            try:
                defaults = {name: p.default for name, p in inspect.signature(fn).parameters.items()
                            if p.default is not inspect.Parameter.empty}
            except (TypeError, ValueError):
                defaults = {}

            @functools.wraps(fn)
            def inner(*args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                ok = True
                result: Any = None
                try:
                    result = fn(*args, **kwargs)
                    return result
                except Exception:
                    ok = False
                    raise
                finally:
                    # Bat o CA day, khong chi trong store.record: mot store
                    # hong (dia day, quyen sai, bi thay the) khong duoc phep
                    # lam hong mot loi goi tool that.
                    try:
                        latency = (time.perf_counter() - started) * 1000
                        req = payload_size(sent_arguments(kwargs, defaults))
                        resp = payload_size(result, response=True) if ok else None
                        store.record(fn.__name__, _session_of(kwargs), ok, latency,
                                     _action_of(kwargs),
                                     req_chars=req[0] if req else None,
                                     resp_chars=resp[0] if resp else None,
                                     resp_bytes=resp[1] if resp else None)
                    except Exception:
                        pass
            return decorate(inner)

        return wrap

    server.tool = counting_tool
