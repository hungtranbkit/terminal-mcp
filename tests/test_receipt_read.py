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


def test_dashboard_receipt_route_requires_verified_access_and_exact_subject(read_config, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from starlette.testclient import TestClient

    from terminal_mcp import dashboard
    from terminal_mcp.core import TerminalService
    from terminal_mcp.mcp_app import build_mcp

    config = replace(read_config, dashboard=replace(
        read_config.dashboard, cloudflare_access_team_domain="test.example.com",
        cloudflare_access_audience="receipt-fixture",
    ))
    service = TerminalService(config)
    server = build_mcp(service)
    server.direct_task_supervisor = SimpleNamespace(store=Store())
    dashboard.register_dashboard(server, service)
    client = TestClient(server.streamable_http_app())
    task = "dt_" + "a" * 16
    monkeypatch.setenv("TERMINAL_MCP_PROJECTFLOW_RECEIPT_SUBJECT", "approved")
    monkeypatch.setenv("TERMINAL_MCP_PROJECTFLOW_RECEIPT_IDS", task)
    monkeypatch.setattr(dashboard, "verify_access_assertion", lambda token, **_: (
        SimpleNamespace(subject=token) if token in {"approved", "other"} else None
    ))
    path = "/dashboard/api/projectflow/receipt"
    params = {"task_id": task}
    assert client.get(path, params=params).status_code == 403
    assert client.get(path, params=params, headers={"cf-access-jwt-assertion": "other"}).status_code == 403
    allowed = client.get(path, params=params, headers={"cf-access-jwt-assertion": "approved"})
    assert allowed.status_code == 200 and allowed.json()["task_id"] == task
    assert allowed.headers["cache-control"] == "private, no-store"
