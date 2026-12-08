"""客户端单测：信封解析、错误映射、鉴权重放。"""

from __future__ import annotations

import pytest

from dezhi.client import GatewayClient
from dezhi.errors import ApiError, AuthError, EndpointNotFound, ParamError


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text or ("" if payload is None else str(payload))
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def make_client(responses, **kwargs):
    session = FakeSession(responses)
    client = GatewayClient("https://x.test/api", min_interval=0, session=session, **kwargs)
    return client, session


def test_success_unwraps_data():
    client, _ = make_client([FakeResponse(payload={"code": 100, "msg": "ok", "data": {"a": 1}, "success": True})])
    assert client.get("web/x") == {"a": 1}


def test_auth_error_code_103():
    client, _ = make_client([FakeResponse(payload={"code": 103, "msg": "请先登录", "data": None})])
    with pytest.raises(AuthError) as exc:
        client.get("web/x")
    assert exc.value.code == 103


def test_param_error_code_999():
    client, _ = make_client([FakeResponse(payload={"code": 999, "msg": "参数不能为空", "data": None})])
    with pytest.raises(ParamError):
        client.post("web/x", data={})


def test_spring_404_maps_to_endpoint_not_found():
    body = {"timestamp": 1, "status": 404, "error": "Not Found", "path": "/api/web/x"}
    client, _ = make_client([FakeResponse(status_code=404, payload=body)])
    with pytest.raises(EndpointNotFound):
        client.get("web/x")


def test_unauthorized_triggers_one_refresh_then_replays():
    responses = [
        FakeResponse(payload={"code": 103, "msg": "请先登录", "data": None}),
        FakeResponse(payload={"code": 100, "msg": "ok", "data": {"ok": True}, "success": True}),
    ]
    client, session = make_client(responses, on_unauthorized=lambda c: "new-token")
    assert client.get("web/x") == {"ok": True}
    assert len(session.calls) == 2
    assert session.calls[1][2]["headers"]["token"] == "new-token"


def test_business_error_not_retried():
    client, session = make_client([FakeResponse(payload={"code": 500, "msg": "boom", "data": None})])
    with pytest.raises(ApiError):
        client.get("web/x")
    assert len(session.calls) == 1
