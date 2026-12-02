from terminal_mcp.receipt_read import scoped_receipt


class Store:
    def get(self, task_id):
        return {"task_id": task_id, "title": "private title", "receipt": "EXECUTION_ACCEPTED"}

    def active_instance(self, instance):
        return [self.get("dt_" + "a" * 16)]


def test_receipt_scope_is_exact_and_instance_view_is_constant_shape():
    allowed = "dt_" + "a" * 16
    view = dict(store=Store(), allowed_subject="approved-service", allowed_ids={allowed})
    assert scoped_receipt(**view, subject=None, task_id=allowed)[0] == 403
    assert scoped_receipt(**view, subject="approved-service", task_id="dt_" + "b" * 16)[0] == 404
    status, result = scoped_receipt(**view, subject="approved-service", task_id=allowed)
    assert status == 200 and result["title"] == "private title" and result["requester"] is None
    assert scoped_receipt(**view, subject="approved-service", instance="a" * 64) == (
        200, {"task_link": "instance_matched"},
    )
    view["allowed_ids"] = set()
    assert scoped_receipt(**view, subject="approved-service", instance="a" * 64) == (
        200, {"task_link": "source_unavailable"},
    )
