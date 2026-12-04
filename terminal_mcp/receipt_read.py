"""Scoped read-only projection of existing supervised receipts."""
import re


def scoped_receipt(store, *, subject, allowed_subject, allowed_ids, task_id=None, instance=None):
    if not allowed_subject or subject != allowed_subject:
        return 403, {"error": "RECEIPT_SCOPE_REQUIRED"}
    if (task_id is None) == (instance is None):
        return 400, {"error": "ONE_RECEIPT_SELECTOR_REQUIRED"}
    if task_id is not None:
        if not re.fullmatch(r"dt_[0-9a-f]{16}", task_id) or task_id not in allowed_ids:
            return 404, {"error": "RECEIPT_NOT_FOUND"}
        row = store.get(task_id)
        if row is None:
            return 404, {"error": "RECEIPT_NOT_FOUND"}
        return 200, {
            "source": "terminal_mcp_supervised_receipt",
            "task_id": row["task_id"], "title": row.get("title"),
            "objective": (row.get("steps") or [None])[0],
            "requester": row.get("verified_requester"), "dispatcher": row.get("dispatch_service"),
            "channel": row.get("dispatch_channel"), "assigned_at": row.get("created_at"),
            "submitted_at": row.get("submit_confirmed_at"), "execution_accepted_at": row.get("accepted_at"),
            "state": row.get("state"), "receipt": row.get("receipt"), "completed_at": row.get("completed_at"),
        }
    if not re.fullmatch(r"[0-9a-f]{64}", instance):
        return 400, {"error": "INVALID_SESSION_INSTANCE"}
    rows = [row for row in store.active_instance(instance) if row["task_id"] in allowed_ids]
    if len(rows) == 1 and rows[0].get("receipt") == "EXECUTION_ACCEPTED":
        return 200, {"task_link": "instance_matched"}
    return 200, {"task_link": "receipt_unverified" if rows else "source_unavailable"}
