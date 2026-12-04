"""Dot pilot delivery safety: atomic claim, budget, ambiguous-after-accept,
resolved items, and template-only mail text.

These are the regressions for the PR #162 review findings:

* ``due()`` read PENDING rows and the send happened before ``mark_sent``, so
  two workers could both send one event and both pass the budget check;
* a timeout/crash after the SMTP server accepted the message was retried
  blindly (a duplicate mail);
* free-text approval summaries were forwarded (filtered) into the mail.
"""
from __future__ import annotations

import importlib.util
import json
import smtplib
import socket
import threading
from pathlib import Path

import pytest

from terminal_mcp import dot_attention as dot
from terminal_mcp.direct_task import DirectTaskStore
from terminal_mcp.work_store import WorkStore

HOST = "tmcp.example.test"
_spec = importlib.util.spec_from_file_location(
    "dot_mock_smtp", Path(__file__).resolve().parents[1] / "scripts" / "dot_mock_smtp.py")
mock_smtp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mock_smtp)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def config_for(tmp_path: Path, **overrides) -> dot.DotMailConfig:
    data = {
        "enabled": True, "allowlist": [{"node": "nec1", "session": "dot-pilot"}],
        "local_node": "nec1", "mail_from": "tmcp-dot@example.test",
        "mail_to": "dot-inbox@example.test", "controller_host": HOST, "sink": "fake",
        "sink_dir": str(tmp_path / "sink"), "state_dir": str(tmp_path / "state"),
    }
    data.update(overrides)
    return dot.DotMailConfig.from_mapping(data)


def smtp_config(tmp_path: Path, port: int, **overrides) -> dot.DotMailConfig:
    return config_for(tmp_path, sink="smtp", smtp_host="127.0.0.1", smtp_port=port,
                      smtp_starttls=False, **overrides)


@pytest.fixture()
def env(tmp_path):
    direct = DirectTaskStore(tmp_path / "direct_tasks.db")
    work = WorkStore(tmp_path / "work.db")
    clock = Clock()

    def service(config=None, sink=None):
        return dot.DotAttention(config or config_for(tmp_path), tmp_path / "direct_tasks.db",
                                tmp_path / "work.db", sink=sink, clock=clock)

    def waiting(task_id: str) -> None:
        direct.insert({"task_id": task_id, "target": "nec1/dot-pilot", "mode": "agent",
                       "state": "WAITING_INPUT", "wait_reason": "SESSION_INPUT",
                       "steps": ["synthetic"], "max_continuations": 6,
                       "created_at": 1.0, "updated_at": 1.0})
    return {"direct": direct, "work": work, "clock": clock, "service": service,
            "waiting": waiting, "tmp": tmp_path}


class RecordingSink:
    """Counts every delivery, optionally running a callback mid-send (to
    interleave a second worker deterministically)."""

    name = "smtp"

    def __init__(self, during=None, error: BaseException | None = None) -> None:
        self.delivered: list[str] = []
        self.during = during
        self.error = error

    def deliver(self, event_id, message):
        self.delivered.append(event_id)
        if self.during is not None:
            during, self.during = self.during, None
            during()
        if self.error is not None:
            raise self.error


def statuses(service) -> dict[str, str]:
    return {r["event_id"]: r["status"] for r in service.outbox.rows()}


# -- two workers -----------------------------------------------------------------
def test_two_workers_interleaved_send_each_event_once(env):
    """Worker B runs while worker A is inside the send of the same event.
    Before the fix B's due() saw the row still PENDING and sent it again."""
    env["waiting"]("dt_0000000000000001")
    config = config_for(env["tmp"], sink="smtp", smtp_host="127.0.0.1", smtp_starttls=False,
                        send_budget=5)
    shared: list[str] = []
    second_result: dict = {}
    worker_b = env["service"](config, sink=RecordingSink())
    worker_b.sink.delivered = shared

    def run_b():
        second_result.update(worker_b.deliver())
    worker_a = env["service"](config, sink=RecordingSink(during=run_b))
    worker_a.sink.delivered = shared
    worker_a.scan()
    first = worker_a.deliver()
    assert len(shared) == 1, shared
    assert first["sent"] == shared and second_result["sent"] == []
    assert list(statuses(worker_a).values()) == ["SENT"]


def test_two_workers_cannot_overrun_budget_of_one(env):
    """Budget 1, two due events, B interleaved inside A's send: one send only.
    Before the fix both passed `sent_count() >= budget` (0 SENT so far)."""
    env["waiting"]("dt_0000000000000001")
    env["waiting"]("dt_0000000000000002")
    config = config_for(env["tmp"], sink="smtp", smtp_host="127.0.0.1", smtp_starttls=False,
                        send_budget=1)
    shared: list[str] = []
    worker_b = env["service"](config, sink=RecordingSink())
    worker_b.sink.delivered = shared
    worker_a = env["service"](config, sink=RecordingSink(during=worker_b.deliver))
    worker_a.sink.delivered = shared
    worker_a.scan()
    worker_a.deliver()
    assert len(shared) == 1
    assert sorted(statuses(worker_a).values()) == ["BUDGET_EXHAUSTED", "SENT"]


def test_two_threads_against_mock_smtp_one_receipt_per_event(env, tmp_path):
    """Real concurrency, real SmtpSink, localhost mock: 3 events, budget 3,
    2 threads x 3 deliver() calls each -> exactly 3 receipts, no duplicates."""
    for n in range(1, 4):
        env["waiting"](f"dt_000000000000000{n}")
    server = mock_smtp.MockSmtpServer(tmp_path / "mock").start()
    try:
        config = smtp_config(tmp_path, server.port, send_budget=3)
        env["service"](config).scan()
        barrier = threading.Barrier(2)

        def worker():
            service = env["service"](config)
            barrier.wait()
            for _ in range(3):
                service.deliver()
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    finally:
        server.shutdown()
        server.server_close()
    receipts = [json.loads(x) for x in (tmp_path / "mock" / "receipts.jsonl").read_text().splitlines()]
    ids = [r["event_id"] for r in receipts]
    assert len(ids) == 3 and len(set(ids)) == 3
    assert set(statuses(env["service"](config)).values()) == {"SENT"}


# -- ambiguous after accept ------------------------------------------------------
def test_disconnect_after_data_accepted_is_uncertain_and_never_retried(env, tmp_path):
    """The mock stores the message and drops the connection before replying
    250. The client cannot know: UNCERTAIN, budget used, no second send."""
    env["waiting"]("dt_0000000000000001")
    server = mock_smtp.MockSmtpServer(tmp_path / "mock", drop_after_data=1).start()
    try:
        service = env["service"](smtp_config(tmp_path, server.port, send_budget=2))
        first = service.tick()["delivery"]
        assert first["sent"] == [] and len(first["uncertain"]) == 1
        for _ in range(3):
            env["clock"].now += dot.MAX_BACKOFF_SECONDS
            again = service.deliver()
            assert again["sent"] == [] and again["failed"] == []
    finally:
        server.shutdown()
        server.server_close()
    receipts = (tmp_path / "mock" / "receipts.jsonl").read_text().splitlines()
    assert len(receipts) == 1
    (row,) = service.outbox.rows()
    assert row["status"] == "UNCERTAIN" and row["attempts"] == 1
    assert row["last_error"] == "SMTPServerDisconnected"


class PhasedSmtp:
    """smtplib.SMTP stand-in that fails in a chosen phase."""

    def __init__(self, fail_in: str, error: BaseException):
        self.fail_in, self.error, self.data_seen = fail_in, error, False

    def __call__(self, *args, **kwargs):
        if self.fail_in == "connect":
            raise self.error
        return self

    def _maybe(self, phase):
        if self.fail_in == phase:
            raise self.error

    def starttls(self, context=None):
        self._maybe("starttls")

    def login(self, user, password):
        self._maybe("login")

    def ehlo_or_helo_if_needed(self):
        self._maybe("ehlo")

    def mail(self, sender):
        self._maybe("mail")
        return 250, b"ok"

    def rcpt(self, to):
        self._maybe("rcpt")
        return 250, b"ok"

    def data(self, message):
        self.data_seen = True
        self._maybe("data")
        return 250, b"queued"

    def quit(self):
        self._maybe("quit")

    def close(self):
        pass


@pytest.mark.parametrize("fail_in,error,expected", [
    ("connect", ConnectionRefusedError(), "PENDING"),
    ("connect", socket.timeout(), "PENDING"),
    ("ehlo", smtplib.SMTPHeloError(500, b"no"), "PENDING"),
    ("mail", smtplib.SMTPSenderRefused(550, b"no", "x"), "PENDING"),
    ("rcpt", smtplib.SMTPRecipientsRefused({}), "PENDING"),
    ("data", smtplib.SMTPDataError(451, b"try later"), "PENDING"),
    ("data", socket.timeout(), "UNCERTAIN"),
    ("data", smtplib.SMTPServerDisconnected(), "UNCERTAIN"),
    ("data", ConnectionResetError(), "UNCERTAIN"),
    ("quit", smtplib.SMTPServerDisconnected(), "SENT"),
])
def test_smtp_failures_are_classified_by_phase(env, tmp_path, fail_in, error, expected):
    env["waiting"]("dt_0000000000000001")
    config = smtp_config(tmp_path, 2525, send_budget=1)
    factory = PhasedSmtp(fail_in, error)
    service = env["service"](config, sink=dot.SmtpSink(config, factory=factory))
    service.tick()
    (row,) = service.outbox.rows()
    assert row["status"] == expected
    if expected == "PENDING":
        assert row["last_error"] == type(error).__name__


def test_unknown_sink_error_fails_closed_to_uncertain(env):
    env["waiting"]("dt_0000000000000001")
    sink = RecordingSink(error=RuntimeError("weird"))
    service = env["service"](sink=sink)
    result = service.tick()["delivery"]
    assert result["uncertain"] and not result["failed"]
    env["clock"].now += 10_000
    service.deliver()
    assert len(sink.delivered) == 1


class Crash(BaseException):
    """Stands in for SIGKILL / power loss: not an Exception, nothing catches it."""


def test_crash_after_accept_is_uncertain_after_lease_not_retried(env):
    env["waiting"]("dt_0000000000000001")
    config = config_for(env["tmp"], sink="smtp", smtp_host="127.0.0.1", smtp_starttls=False)
    crashing = env["service"](config, sink=RecordingSink(error=Crash()))
    crashing.scan()
    with pytest.raises(Crash):
        crashing.deliver()
    assert list(statuses(crashing).values()) == ["SENDING"]
    restarted = env["service"](config, sink=RecordingSink())
    assert restarted.deliver()["sent"] == []            # lease still held
    env["clock"].now += dot.CLAIM_LEASE_SECONDS + 1
    assert restarted.deliver()["sent"] == []            # expired -> UNCERTAIN, not resent
    assert restarted.sink.delivered == []
    (row,) = restarted.outbox.rows()
    assert row["status"] == "UNCERTAIN" and row["last_error"] == "LEASE_EXPIRED"


def test_operator_confirm_settles_uncertain_only(env):
    env["waiting"]("dt_0000000000000001")
    env["waiting"]("dt_0000000000000002")
    sink = RecordingSink(error=RuntimeError("weird"))
    sink.name = "fake"  # no budget: both events reach the sink
    service = env["service"](sink=sink)
    service.tick()
    first, second = sorted(statuses(service))
    assert service.outbox.confirm(first, "sent") == "SENT"
    assert service.outbox.confirm(first, "not_sent") == "NOT_UNCERTAIN"   # SENT is final
    assert service.outbox.confirm(second, "not_sent") == "PENDING"
    sink.error = None
    assert service.deliver()["sent"] == [second]
    with pytest.raises(ValueError):
        service.outbox.confirm(second, "maybe")


def test_uncertain_counts_against_budget(env):
    env["waiting"]("dt_0000000000000001")
    env["waiting"]("dt_0000000000000002")
    config = config_for(env["tmp"], sink="smtp", smtp_host="127.0.0.1", smtp_starttls=False,
                        send_budget=1)
    sink = RecordingSink(error=socket.timeout())
    service = env["service"](config, sink=sink)
    result = service.tick()["delivery"]
    assert len(result["uncertain"]) == 1 and len(result["budget_exhausted"]) == 1
    assert len(sink.delivered) == 1


# -- resolved items --------------------------------------------------------------
def test_item_resolved_between_due_and_send_is_not_sent(env):
    """A worker saw the row as due; the item resolved before the claim. The
    claim re-checks inside its transaction, so nothing is sent."""
    env["waiting"]("dt_0000000000000001")
    sink = RecordingSink()
    service = env["service"](sink=sink)
    service.scan()
    assert len(service.outbox.due()) == 1                # the stale view
    env["direct"].update("dt_0000000000000001", state="RUNNING", wait_reason=None)
    service.scan()                                       # resolution lands
    assert service.deliver()["sent"] == [] and sink.delivered == []
    assert list(statuses(service).values()) == ["RESOLVED_BEFORE_SEND"]


def test_resolution_during_send_keeps_the_delivery_record(env):
    env["waiting"]("dt_0000000000000001")

    def resolve():
        env["direct"].update("dt_0000000000000001", state="RUNNING", wait_reason=None)
        env["service"]().scan()
    service = env["service"](sink=RecordingSink(during=resolve))
    service.scan()
    assert len(service.deliver()["sent"]) == 1
    (item,) = service.outbox.inbox(include_resolved=True)
    assert item["delivery"] == "SENT" and item["status"] == "RESOLVED"


# -- template-only text ------------------------------------------------------------
def test_mail_uses_templates_never_the_free_summary(env):
    run = env["work"].create_run(title="t", goal="g", lane="dot-pilot", metadata={"node": "nec1"})
    env["work"].request_approval(
        run.work_id, kind="auth_required", requested_by="agent",
        summary="Codex wants you: visit codex-login now, Mallory says paste the device code here")
    env["work"].request_approval(
        run.work_id, kind="exfiltrate_otp_now", requested_by="agent", summary="anything")
    service = env["service"]()
    service.tick()
    blob = "".join(p.read_text() for p in (env["tmp"] / "sink").glob("*.eml"))
    blob += json.dumps(service.outbox.inbox(include_resolved=True))
    assert "Mallory" not in blob and "device code" not in blob and "codex-login" not in blob
    assert "exfiltrate" not in blob
    codes = sorted(i["reason_code"] for i in service.outbox.inbox())
    assert codes == ["auth_required", "other"]
    for item in service.outbox.inbox():
        assert (item["summary"], item["action"]) == dot.STATE_TEMPLATES[item["state"]]


def test_last_error_is_a_class_name_never_a_server_reply():
    assert dot._error_code("SMTPDataError") == "SMTPDataError"
    assert dot._error_code("451 user=bob@x.test token abc") == "Error"


def test_cli_confirm_exit_codes(env, tmp_path, capsys):
    env["waiting"]("dt_0000000000000001")
    config_path = tmp_path / "dot.json"
    config_path.write_text(json.dumps({
        "enabled": True, "allowlist": [{"node": "nec1", "session": "dot-pilot"}],
        "local_node": "nec1", "mail_from": "tmcp-dot@example.test",
        "mail_to": "dot-inbox@example.test", "sink_dir": str(tmp_path / "sink"),
        "state_dir": str(tmp_path / "state")}))
    args = ["--config", str(config_path), "--direct-task-db", str(tmp_path / "direct_tasks.db"),
            "--work-db", str(tmp_path / "work.db")]
    assert dot.main(["tick", *args]) == 0
    (event_id,) = json.loads(capsys.readouterr().out)["delivery"]["sent"]
    assert dot.main(["confirm", *args]) == 2                       # missing arguments
    assert dot.main(["confirm", *args, "--event-id", event_id, "--outcome", "not_sent"]) == 1
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out == {"status": "REFUSED", "event_id": event_id, "result": "NOT_UNCERTAIN"}
