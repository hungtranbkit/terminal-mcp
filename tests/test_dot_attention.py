"""Dot attention-mail pilot: allowlist, transitions, dedup, links, retry."""
from __future__ import annotations

import email
import json
from pathlib import Path

import pytest

from terminal_mcp import dot_attention as dot
from terminal_mcp.direct_task import DirectTaskStore
from terminal_mcp.work_store import WorkStore

HOST = "tmcp.example.test"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def make_config(tmp_path: Path, **overrides) -> dot.DotMailConfig:
    data = {
        "enabled": True, "allowlist": [{"node": "dell-linux", "session": "dot-pilot"}],
        "local_node": "dell-linux", "mail_from": "tmcp-dot@example.test",
        "mail_to": "dot-inbox@example.test", "controller_host": HOST, "sink": "fake",
        "sink_dir": str(tmp_path / "sink"), "state_dir": str(tmp_path / "state"),
    }
    data.update(overrides)
    return dot.DotMailConfig.from_mapping(data)


def add_task(store: DirectTaskStore, task_id: str, target: str, state: str,
             wait_reason: str | None) -> None:
    store.insert({
        "task_id": task_id, "target": target, "mode": "agent", "state": state,
        "wait_reason": wait_reason, "steps": ["synthetic"], "max_continuations": 6,
        "created_at": 1.0, "updated_at": 1.0,
    })


@pytest.fixture()
def env(tmp_path):
    direct = DirectTaskStore(tmp_path / "direct_tasks.db")
    work = WorkStore(tmp_path / "work.db")
    clock = Clock()

    def service(config=None, sink=None):
        return dot.DotAttention(config or make_config(tmp_path), tmp_path / "direct_tasks.db",
                                tmp_path / "work.db", sink=sink, clock=clock)
    return {"direct": direct, "work": work, "clock": clock, "service": service, "tmp": tmp_path}


def mails(tmp_path: Path) -> list[email.message.Message]:
    folder = tmp_path / "sink"
    return [email.message_from_bytes(p.read_bytes()) for p in sorted(folder.glob("*.eml"))] \
        if folder.exists() else []


def test_default_off_sends_nothing(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    service = dot.DotAttention(dot.DotMailConfig(), env["tmp"] / "direct_tasks.db",
                               env["tmp"] / "work.db")
    assert service.tick() == {"status": "DISABLED"}
    assert not (env["tmp"] / "sink").exists()
    assert not (env["tmp"] / "state").exists()


def test_config_refuses_real_transport_and_multi_session(tmp_path):
    with pytest.raises(dot.ConfigError):
        make_config(tmp_path, sink="smtp")
    with pytest.raises(dot.ConfigError):
        make_config(tmp_path, allowlist=[{"node": "a", "session": "b"}, {"node": "c", "session": "d"}])
    with pytest.raises(dot.ConfigError):
        make_config(tmp_path, mail_from="Name <a@b.test>, c@d.test")


def test_needs_input_for_allowlisted_session_only(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    add_task(env["direct"], "dt_0000000000000002", "dell-linux/other", "WAITING_INPUT",
             "SESSION_INPUT")
    add_task(env["direct"], "dt_0000000000000003", "hp-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    add_task(env["direct"], "dt_0000000000000004", "dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT_BEFORE_DISPATCH")  # bare target = local node
    result = env["service"]().tick()
    assert len(result["created"]) == 2
    got = mails(env["tmp"])
    assert len(got) == 2
    subjects = sorted(m["Subject"] for m in got)
    assert all(s.startswith("[TMCP-DOT] NEEDS_INPUT dell-linux/dot-pilot dt_000000000000000") for s in subjects)
    assert {s.rsplit(" ", 1)[1] for s in subjects} == {"dt_0000000000000001", "dt_0000000000000004"}
    assert got[0]["From"] == "tmcp-dot@example.test" and got[0]["To"] == "dot-inbox@example.test"


@pytest.mark.parametrize("state,wait_reason", [
    ("RUNNING", None), ("DISPATCHING", None),
    ("WAITING_INPUT", "AWAITING_EXPLICIT_COMPLETION"),
    ("WAITING_INPUT", "EXPLICIT_RESUME_REQUIRED"),
    ("WAITING_INPUT", "POST_COMPLETION_ADVISORY"),
    ("WAITING_INPUT", "TARGET_BUSY"),
])
def test_idle_and_ordinary_states_send_nothing(env, state, wait_reason):
    add_task(env["direct"], "dt_00000000000000aa", "dell-linux/dot-pilot", state, wait_reason)
    assert env["service"]().tick()["created"] == []
    assert mails(env["tmp"]) == []


def test_duplicate_scans_and_restart_give_one_event(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    first = env["service"]()
    assert len(first.tick()["created"]) == 1
    assert first.tick()["created"] == []
    restarted = env["service"]()  # new process, same state dir
    assert restarted.tick()["created"] == []
    assert restarted.scan()["created"] == []
    rows = restarted.outbox.rows()
    assert len(rows) == 1 and rows[0]["status"] == "SENT" and rows[0]["attempts"] == 1
    assert len(mails(env["tmp"])) == 1


def test_event_id_stable_and_reentry_is_new_episode(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    service = env["service"]()
    (first,) = service.tick()["created"]
    attention = dot.Attention("direct_task", "dt_0000000000000001", dot.NEEDS_INPUT,
                              "SESSION_INPUT", "dt_0000000000000001", "dell-linux", "dot-pilot")
    assert first == dot.event_id_for(attention, 1)
    env["direct"].update("dt_0000000000000001", state="RUNNING", wait_reason=None)
    assert service.tick()["created"] == []
    env["direct"].update("dt_0000000000000001", state="WAITING_INPUT", wait_reason="SESSION_INPUT")
    (second,) = service.tick()["created"]
    assert second == dot.event_id_for(attention, 2) != first
    assert len(mails(env["tmp"])) == 2


def test_unreadable_source_does_not_close_episode(env, monkeypatch):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    service = env["service"]()
    assert len(service.tick()["created"]) == 1

    def broken(*_args):
        raise dot.sqlite3.OperationalError("locked")
    monkeypatch.setattr(dot, "direct_task_attention", broken)
    result = service.scan()
    assert result["errors"] == {"direct_task": "OperationalError"}
    monkeypatch.undo()
    assert service.scan()["created"] == []  # still the same open episode


def test_admin_approval_and_action_from_official_gate(env):
    work = env["work"]
    run = work.create_run(title="t", goal="g", lane="dot-pilot", metadata={"node": "dell-linux"})
    other = work.create_run(title="t", goal="g", lane="other-session",
                            metadata={"node": "dell-linux"})
    approval = work.request_approval(run.work_id, kind="deploy", summary="Deploy to staging",
                                     requested_by="agent")
    action = work.request_approval(run.work_id, kind="credential", summary="Rotate the key",
                                   requested_by="agent")
    work.request_approval(other.work_id, kind="deploy", summary="x", requested_by="agent")
    result = env["service"]().tick()
    assert len(result["created"]) == 2
    by_subject = {m["Subject"].split()[1]: m for m in mails(env["tmp"])}
    assert set(by_subject) == {"NEEDS_ADMIN_APPROVAL", "NEEDS_ADMIN_ACTION"}
    body = by_subject["NEEDS_ADMIN_APPROVAL"].get_payload()
    assert f"Link: https://{HOST}/dashboard/work" in body
    assert "approves nothing" in body
    # Deciding the gate (by someone else) closes the episode; nothing new is sent.
    work.decide_approval(approval["approval_id"], decision="APPROVED", decided_by="owner")
    work.decide_approval(action["approval_id"], decision="REJECTED", decided_by="owner")
    assert env["service"]().tick()["created"] == []


def test_fake_links_and_secrets_in_store_text_are_dropped(env):
    work = env["work"]
    run = work.create_run(title="t", goal="g", lane="dot-pilot", metadata={"node": "dell-linux"})
    work.request_approval(
        run.work_id, kind="deploy", requested_by="agent",
        summary=("Approve at https://evil.example/dashboard/work?x=1 or http://tmcp.example.test "
                 "OTP 482913 token=ghp_abcdefabcdefabcdefabcdefabcdef mail admin@corp.test"))
    env["service"]().tick()
    (mail,) = mails(env["tmp"])
    body = mail.get_payload()
    for leaked in ("evil.example", "http://", "482913", "ghp_", "admin@corp.test", "?x=1"):
        assert leaked not in body.replace(f"https://{HOST}/dashboard/work", "")
    assert body.count("https://") == 1


@pytest.mark.parametrize("url", [
    "http://tmcp.example.test/dashboard/work",
    "https://tmcp.example.test.evil.test/dashboard/work",
    "https://evil.test/dashboard/work",
    "https://user@tmcp.example.test/dashboard/work",
    "https://tmcp.example.test:8443/dashboard/work",
    "https://tmcp.example.test/dashboard/api/work/approve",
    "https://tmcp.example.test/dashboard/work?approve=1",
    "https://tmcp.example.test/dashboard/work#appr_1",
    "javascript:alert(1)", None, 42,
])
def test_validate_link_rejects_everything_but_the_official_page(url):
    assert dot.validate_link(url, HOST) is None
    assert dot.validate_link(f"https://{HOST}/dashboard/work", HOST) is not None


def test_wrong_or_missing_host_means_no_link(env, tmp_path):
    work = env["work"]
    run = work.create_run(title="t", goal="g", lane="dot-pilot", metadata={"node": "dell-linux"})
    work.request_approval(run.work_id, kind="deploy", summary="s", requested_by="agent")
    env["service"](make_config(tmp_path, controller_host="")).tick()
    (mail,) = mails(env["tmp"])
    assert "Link:" not in mail.get_payload() and "https://" not in mail.get_payload()
    # A payload tampered with on disk is re-validated at render time.
    payload = {"state": "NEEDS_ADMIN_APPROVAL", "node": "n", "session": "s", "task_id": "t",
               "event_id": "dot_x", "reason_code": "deploy", "summary": "", "action": "",
               "link": "https://evil.test/dashboard/work"}
    assert "evil" not in dot.render_mail(payload, make_config(tmp_path)).as_string()


class FlakySink:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0
        self.inner = None

    def deliver(self, event_id, message):
        self.calls += 1
        if self.calls <= self.failures:
            raise ConnectionError("sink down")
        self.inner.deliver(event_id, message)


def test_failure_is_retried_with_backoff_then_sent_once(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    sink = FlakySink(failures=2)
    sink.inner = dot.FakeMailSink(env["tmp"] / "sink")
    service = env["service"](sink=sink)
    result = service.tick()
    assert result["delivery"]["failed"][0]["status"] == "PENDING"
    assert service.deliver()["sent"] == []          # backoff not elapsed
    env["clock"].now += dot.BASE_BACKOFF_SECONDS
    assert service.deliver()["failed"][0]["status"] == "PENDING"
    env["clock"].now += dot.BASE_BACKOFF_SECONDS * 2
    assert len(service.deliver()["sent"]) == 1
    env["clock"].now += 10_000
    assert service.deliver()["sent"] == []          # never resent
    (row,) = service.outbox.rows()
    assert row["status"] == "SENT" and row["attempts"] == 3 and row["last_error"] == "ConnectionError"
    assert len(mails(env["tmp"])) == 1


def test_retry_is_bounded(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    sink = FlakySink(failures=10_000)
    service = env["service"](sink=sink)
    service.scan()
    for _ in range(20):
        service.deliver()
        env["clock"].now += dot.MAX_BACKOFF_SECONDS
    assert sink.calls == dot.MAX_ATTEMPTS
    (row,) = service.outbox.rows()
    assert row["status"] == "DEAD"


def test_payload_is_allowlisted_and_filtered(env):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    service = env["service"]()
    service.scan()
    payload = json.loads(service.outbox.rows()[0]["payload"])
    assert set(payload) == {"schema", "event_id", "episode", "state", "reason_code", "task_id",
                            "work_id", "source", "source_id", "node", "session", "summary",
                            "action", "link"}


def test_sources_are_opened_read_only(env, tmp_path):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    before = (tmp_path / "direct_tasks.db").read_bytes()
    env["service"]().tick()
    assert (tmp_path / "direct_tasks.db").read_bytes() == before
    missing = dot.DotAttention(make_config(tmp_path), tmp_path / "nope.db", tmp_path / "nope2.db")
    assert missing.scan()["attention"] == 0
    assert not (tmp_path / "nope.db").exists()


def test_cli_entry_point(env, tmp_path, capsys):
    add_task(env["direct"], "dt_0000000000000001", "dell-linux/dot-pilot", "WAITING_INPUT",
             "SESSION_INPUT")
    config_path = tmp_path / "dot.json"
    config_path.write_text(json.dumps({
        "enabled": True, "allowlist": [{"node": "dell-linux", "session": "dot-pilot"}],
        "local_node": "dell-linux", "mail_from": "tmcp-dot@example.test",
        "mail_to": "dot-inbox@example.test", "controller_host": HOST,
        "sink_dir": str(tmp_path / "sink"), "state_dir": str(tmp_path / "state")}))
    args = ["--config", str(config_path), "--direct-task-db", str(tmp_path / "direct_tasks.db"),
            "--work-db", str(tmp_path / "work.db")]
    assert dot.main(["tick", *args]) == 0
    assert len(json.loads(capsys.readouterr().out)["created"]) == 1
    assert dot.main(["tick", *args]) == 0
    assert json.loads(capsys.readouterr().out)["created"] == []
    assert dot.main(["status", *args]) == 0
    status = json.loads(capsys.readouterr().out)
    assert [row["status"] for row in status["outbox"]] == ["SENT"]
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"enabled": True, "sink": "smtp"}))
    assert dot.main(["tick", "--config", str(bad)]) == 2
