"""Create exactly ONE synthetic attention event in an isolated fixture store.

For the Dot acceptance of the first real mail: the pilot then reads this
fixture (``--direct-task-db``/``--work-db``) instead of the controller's live
stores, so no real task, session or approval is touched or invented.

    python scripts/dot_synthetic_event.py --root /new/empty/dir --node hp-linux \\
        --session dot-pilot-test

Prints the fixture paths and the task id as JSON. Refuses a non-empty root.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from terminal_mcp.direct_task import DirectTaskStore  # noqa: E402
from terminal_mcp.work_store import WorkStore  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--node", required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    root = Path(args.root)
    if root.exists() and any(root.iterdir()):
        print(json.dumps({"status": "REFUSED", "error": "root must be a new empty directory"}))
        return 2
    fixture = root / "fixture"
    direct = DirectTaskStore(fixture / "direct_tasks.db")
    WorkStore(fixture / "work.db")  # empty: no approvals
    task_id = "dt_synthetic" + time.strftime("%H%M%S", time.gmtime()) + "0001"
    now = time.time()
    direct.insert({"task_id": task_id, "target": f"{args.node}/{args.session}", "mode": "agent",
                   "state": "WAITING_INPUT", "wait_reason": "SESSION_INPUT",
                   "steps": ["synthetic Dot acceptance event"], "max_continuations": 1,
                   "created_at": now, "updated_at": now})
    print(json.dumps({"status": "OK", "task_id": task_id,
                      "direct_task_db": str(fixture / "direct_tasks.db"),
                      "work_db": str(fixture / "work.db")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
