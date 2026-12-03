"""Acceptance run for the Dot attention-mail pilot, through the real CLI.

Everything happens under ONE isolated directory (``--root``): fixture
stores built with the real DirectTaskStore/WorkStore classes, the pilot's
own state, the fake sink and a localhost mock SMTP server. Every CLI call
is a fresh process, so dedup is also a restart-persistence check. Payloads
are synthetic. Nothing is sent outside 127.0.0.1.

    python scripts/dot_pilot_acceptance.py --root /isolated/dir --node hp-linux

Writes ``<root>/evidence.json`` and exits 0 only when every check passes.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from terminal_mcp.direct_task import DirectTaskStore  # noqa: E402
from terminal_mcp.work_store import WorkStore  # noqa: E402

SESSION = "dot-pilot-test"
FAKE_SECRETS = ("https://evil.example", "482913", "ghp_abcdefabcdefabcdefabcdefabcdef",
                "admin@corp.test", "hunter2")


def load_mock():
    spec = importlib.util.spec_from_file_location("dot_mock_smtp", REPO / "scripts" / "dot_mock_smtp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--node", required=True)
    args = parser.parse_args()
    root = Path(args.root)
    if root.exists() and any(root.iterdir()):
        print("root must be a new empty directory", file=sys.stderr)
        return 2
    root.mkdir(parents=True, exist_ok=True)
    stores = root / "fixture"
    direct = DirectTaskStore(stores / "direct_tasks.db")
    work = WorkStore(stores / "work.db")
    checks: list[dict] = []
    calls: list[dict] = []

    def check(name: str, ok: bool, detail=None) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    def config(path: Path, **extra) -> Path:
        data = {"enabled": True, "allowlist": [{"node": args.node, "session": SESSION}],
                "local_node": args.node, "mail_from": "tmcp-dot@pilot.invalid",
                "mail_to": "admin-inbox@pilot.invalid", "controller_host": "tmcp.pilot.invalid",
                "sink": "fake", "sink_dir": str(root / "fake-sink"),
                "state_dir": str(root / "state"), **extra}
        path.write_text(json.dumps(data, indent=1))
        return path

    def cli(command: str, cfg: Path, *more: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-m", "terminal_mcp.dot_attention", command, "--config", str(cfg),
             "--direct-task-db", str(stores / "direct_tasks.db"),
             "--work-db", str(stores / "work.db"), *more],
            cwd=REPO, capture_output=True, text=True, timeout=60,
            env={**os.environ, "PYTHONPATH": str(REPO)})
        out = json.loads(proc.stdout or "{}")
        calls.append({"command": command, "rc": proc.returncode, "pid_fresh": True, "out": out})
        return out

    def task(task_id, target, state, wait_reason):
        direct.insert({"task_id": task_id, "target": target, "mode": "agent", "state": state,
                       "wait_reason": wait_reason, "steps": ["synthetic acceptance step"],
                       "max_continuations": 6, "created_at": 1.0, "updated_at": 1.0})

    fake_cfg = config(root / "dot-fake.json")

    # 0. default OFF: no config -> DISABLED
    proc = subprocess.run([sys.executable, "-m", "terminal_mcp.dot_attention", "tick",
                           "--direct-task-db", str(stores / "direct_tasks.db"),
                           "--work-db", str(stores / "work.db")], cwd=REPO, capture_output=True,
                          text=True, env={**{k: v for k, v in os.environ.items()
                                             if k != "TMCP_DOT_MAIL_CONFIG"},
                                          "PYTHONPATH": str(REPO)})
    check("default_off_disabled", json.loads(proc.stdout)["status"] == "DISABLED")

    # 1. synthetic events: WAITING_INPUT + AUTH_REQUIRED on the test session; noise elsewhere
    task("dt_a000000000000001", f"{args.node}/{SESSION}", "WAITING_INPUT", "SESSION_INPUT")
    task("dt_a000000000000002", f"{args.node}/other-session", "WAITING_INPUT", "SESSION_INPUT")
    task("dt_a000000000000003", f"{args.node}/{SESSION}", "RUNNING", None)  # IDLE/ordinary
    task("dt_a000000000000004", f"{args.node}/{SESSION}", "WAITING_INPUT",
         "AWAITING_EXPLICIT_COMPLETION")
    run = work.create_run(title="dot acceptance", goal="synthetic", lane=SESSION,
                          metadata={"node": args.node})
    auth = work.request_approval(
        run.work_id, kind="auth_required", requested_by="acceptance-agent",
        summary=("Codex login needed, see https://evil.example/login OTP 482913 "
                 "token=ghp_abcdefabcdefabcdefabcdefabcdef mail admin@corp.test pw: hunter2"))
    first = cli("tick", fake_cfg)
    check("two_events_created", len(first["created"]) == 2, first["created"])
    check("both_delivered_fake", len(first["delivery"]["sent"]) == 2)
    inbox = cli("inbox", fake_cfg)["items"]
    by_state = {item["state"]: item for item in inbox}
    check("waiting_input_is_needs_input_p2",
          by_state.get("NEEDS_INPUT", {}).get("task_id") == "dt_a000000000000001"
          and by_state["NEEDS_INPUT"]["priority"] == "P2")
    check("auth_required_is_admin_action_p0",
          by_state.get("NEEDS_ADMIN_ACTION", {}).get("reason_code") == "auth_required"
          and by_state["NEEDS_ADMIN_ACTION"]["priority"] == "P0"
          and inbox[0]["state"] == "NEEDS_ADMIN_ACTION")
    check("mismatch_and_idle_silent", {i["task_id"] for i in inbox} ==
          {"dt_a000000000000001", run.work_id})

    # 2. dedup + restart persistence: every CLI call is a new process
    again = [cli("tick", fake_cfg) for _ in range(3)]
    check("dedup_across_restarts", all(r["created"] == [] for r in again))
    emls = sorted((root / "fake-sink").glob("*.eml"))
    check("exactly_two_mails_in_sink", len(emls) == 2, [p.name for p in emls])
    event_ids = sorted(first["created"])

    # 3. redaction
    blob = "".join(p.read_text(errors="replace") for p in emls)
    blob += (root / "state" / "dot_attention.db").read_bytes().decode("latin-1")
    leaked = [s for s in FAKE_SECRETS if s in blob]
    check("redaction_no_fake_secret_leaks", not leaked, leaked)
    check("only_official_link", blob.count("https://") == blob.count(
        "https://tmcp.pilot.invalid/dashboard/work"))

    # 4. resolved status (the gate is decided by a DIFFERENT fixture actor)
    direct.update("dt_a000000000000001", state="RUNNING", wait_reason=None)
    work.decide_approval(auth["approval_id"], decision="APPROVED", decided_by="fixture-owner")
    resolved = cli("tick", fake_cfg)
    check("both_resolved", sorted(resolved["resolved"]) == event_ids and resolved["created"] == [])
    full = cli("inbox", fake_cfg, "--all")["items"]
    check("inbox_status_resolved", all(i["status"] == "RESOLVED" for i in full) and len(full) == 2)
    check("open_inbox_empty", cli("inbox", fake_cfg)["items"] == [])

    # 5. re-entry is a new event id
    direct.update("dt_a000000000000001", state="WAITING_INPUT", wait_reason="SESSION_INPUT")
    reentry = cli("tick", fake_cfg)
    check("reentry_new_event", len(reentry["created"]) == 1
          and reentry["created"][0] not in event_ids)

    # 6. delivery failure via mock SMTP: 451 once, retry, exactly one receipt, budget 1
    mock = load_mock().MockSmtpServer(root / "mock-smtp", fail_first=1).start()
    try:
        smtp_cfg = config(root / "dot-smtp.json", sink="smtp", smtp_host="127.0.0.1",
                          smtp_port=mock.port, smtp_starttls=False, send_budget=1,
                          state_dir=str(root / "state-smtp"))
        task("dt_a000000000000005", f"{args.node}/{SESSION}", "WAITING_INPUT",
             "SESSION_INPUT_BEFORE_DISPATCH")
        failed = cli("tick", smtp_cfg)
        check("smtp_first_attempt_fails_451",
              any(f["status"] == "PENDING" for f in failed["delivery"]["failed"]))
        status = cli("status", smtp_cfg)["outbox"]
        check("failure_recorded_class_only",
              any(r["last_error"] == "SMTPDataError" for r in status))
        # backoff: rewind the row's next_attempt_at instead of sleeping 30 s
        db = sqlite3.connect(root / "state-smtp" / "dot_attention.db")
        db.execute("UPDATE dot_outbox SET next_attempt_at = 0 WHERE status = 'PENDING'")
        db.commit()
        db.close()
        retried = cli("deliver", smtp_cfg)
        final = cli("status", smtp_cfg)["outbox"]
    finally:
        mock.shutdown()
        mock.server_close()
    receipts = [json.loads(line) for line in
                (root / "mock-smtp" / "receipts.jsonl").read_text().splitlines()]
    sent_ids = [r["event_id"] for r in final if r["status"] == "SENT"]
    check("smtp_exactly_one_receipt", len(receipts) == 1, receipts)
    check("smtp_receipt_matches_event", sent_ids and receipts[0]["event_id"] == sent_ids[0])
    check("smtp_budget_caps_sends", all(r["status"] in ("SENT", "BUDGET_EXHAUSTED") for r in final)
          and len(sent_ids) == 1, [(r["event_id"], r["status"]) for r in final])
    check("smtp_retry_progressed", bool(retried["sent"]) or bool(failed["delivery"]["sent"]))

    # 7. two concurrent CLI workers (separate processes), budget 1, two due
    #    events: exactly one receipt; the other event is BUDGET_EXHAUSTED.
    mock2 = load_mock().MockSmtpServer(root / "mock-smtp-race").start()
    try:
        race_cfg = config(root / "dot-race.json", sink="smtp", smtp_host="127.0.0.1",
                          smtp_port=mock2.port, smtp_starttls=False, send_budget=1,
                          state_dir=str(root / "state-race"))
        cli("scan", race_cfg)
        procs = [subprocess.Popen(
            [sys.executable, "-m", "terminal_mcp.dot_attention", "deliver", "--config",
             str(race_cfg), "--direct-task-db", str(stores / "direct_tasks.db"),
             "--work-db", str(stores / "work.db")], cwd=REPO, stdout=subprocess.PIPE,
            text=True, env={**os.environ, "PYTHONPATH": str(REPO)}) for _ in range(4)]
        race_out = [json.loads(proc.communicate(timeout=60)[0] or "{}") for proc in procs]
        calls.append({"command": "deliver x4 concurrent", "out": race_out})
        race_rows = cli("status", race_cfg)["outbox"]
    finally:
        mock2.shutdown()
        mock2.server_close()
    race_receipts = (root / "mock-smtp-race" / "receipts.jsonl").read_text().splitlines() \
        if (root / "mock-smtp-race" / "receipts.jsonl").exists() else []
    check("concurrent_cli_workers_one_receipt", len(race_receipts) == 1, len(race_receipts))
    check("concurrent_cli_budget_held",
          sorted(r["status"] for r in race_rows) == ["BUDGET_EXHAUSTED", "SENT"],
          [r["status"] for r in race_rows])

    # 8. accepted but no reply (connection dropped after DATA): UNCERTAIN,
    #    never retried; operator `confirm` settles it.
    mock3 = load_mock().MockSmtpServer(root / "mock-smtp-drop", drop_after_data=1).start()
    try:
        drop_cfg = config(root / "dot-drop.json", sink="smtp", smtp_host="127.0.0.1",
                          smtp_port=mock3.port, smtp_starttls=False, send_budget=2,
                          state_dir=str(root / "state-drop"))
        drop_first = cli("tick", drop_cfg)["delivery"]
        db = sqlite3.connect(root / "state-drop" / "dot_attention.db")
        db.execute("UPDATE dot_outbox SET next_attempt_at = 0")
        db.commit()
        db.close()
        drop_again = [cli("deliver", drop_cfg) for _ in range(2)]
        drop_rows = cli("status", drop_cfg)["outbox"]
    finally:
        mock3.shutdown()
        mock3.server_close()
    drop_receipts = (root / "mock-smtp-drop" / "receipts.jsonl").read_text().splitlines()
    uncertain_ids = [r["event_id"] for r in drop_rows if r["status"] == "UNCERTAIN"]
    check("ambiguous_after_accept_is_uncertain", len(drop_first["uncertain"]) == 1
          and all(not d["sent"] and not d["failed"] for d in drop_again), drop_first)
    drop_event_ids = [json.loads(line)["event_id"] for line in drop_receipts]
    check("ambiguous_not_retried_one_receipt_per_event",
          len(drop_event_ids) == len(set(drop_event_ids)) and uncertain_ids
          and drop_event_ids.count(uncertain_ids[0]) == 1, drop_event_ids)
    confirm_bad = cli("confirm", drop_cfg)
    check("confirm_requires_arguments", confirm_bad.get("status") == "USAGE_ERROR")
    confirmed = cli("confirm", drop_cfg, "--event-id", uncertain_ids[0] if uncertain_ids else "x",
                    "--outcome", "sent")
    check("confirm_settles_uncertain", confirmed.get("result") == "SENT", confirmed)

    # 9. template-only text: the requester's free summary never reaches mail/inbox
    tmpl_blob = "".join(p.read_text(errors="replace") for p in emls)
    check("free_summary_not_forwarded", "Codex login needed" not in tmpl_blob
          and "Codex login needed" not in json.dumps(full))

    evidence = {"node": args.node, "session": SESSION, "root": str(root),
                "event_ids": {"fake_sink": event_ids, "reentry": reentry["created"],
                              "smtp_sent": sent_ids},
                "fake_sink_files": [str(p) for p in emls],
                "mock_smtp_receipts": receipts, "checks": checks,
                "passed": sum(c["ok"] for c in checks), "total": len(checks)}
    (root / "evidence.json").write_text(json.dumps(evidence, indent=1))
    (root / "cli-calls.json").write_text(json.dumps(calls, indent=1))
    print(json.dumps({"passed": evidence["passed"], "total": evidence["total"],
                      "failed": [c for c in checks if not c["ok"]],
                      "evidence": str(root / "evidence.json")}, indent=1))
    return 0 if evidence["passed"] == evidence["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
