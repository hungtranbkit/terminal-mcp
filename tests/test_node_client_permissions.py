from terminal_mcp.node_client import RemoteNodeClient


def test_remote_set_permissions_sends_json_body_not_query_params():
    client = RemoteNodeClient("http://node.test:8790", "token")
    captured = {}

    def fake_request(method, path, *, params=None, body=None, timeout_seconds=None):
        captured.update(method=method, path=path, params=params, body=body)
        return {"ok": True}

    client._request = fake_request
    result = client.set_permissions(
        "worker", read=True, input=True, expected_revision=7, actor="test",
    )
    assert result == {"ok": True}
    assert captured == {
        "method": "POST",
        "path": "/v1/sessions/worker/permissions",
        "params": None,
        "body": {"read": True, "input": True, "expected_revision": 7, "actor": "test"},
    }


def test_retired_receiver_fails_pinned_request_without_legacy_fallback():
    from terminal_mcp.node_client import NodeClientError

    client = RemoteNodeClient("http://node.test:8790", "token")
    paths = []

    def request(method, path, **kwargs):
        paths.append(path)
        if path.endswith("/send-pinned"):
            raise NodeClientError("unsupported", http_status=404)
        return {"delivery_state": "SUBMIT_CONFIRMED"}

    client._request = request
    result = client.send_text("worker", "inert", True, expected_instance="a" * 64)
    assert result == {"error": "PINNED_SEND_UNSUPPORTED", "sent": False, "enter_sent": False,
                      "delivery_state": "BLOCKED"}
    assert paths == ["/v1/sessions/worker/send-pinned"]
    assert client.send_text("worker", "inert", True)["delivery_state"] == "SUBMIT_CONFIRMED"
    assert paths[-1] == "/v1/sessions/worker/send"
