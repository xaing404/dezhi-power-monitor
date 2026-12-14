"""健壮性测试（P3）：429 退避、熔断、token 加密。"""

from __future__ import annotations

import json

import pytest
import requests

from dezhi.auth import TokenStore
from dezhi.client import CircuitBreaker, GatewayClient
from dezhi.errors import CircuitOpenError, TransportError
from dezhi import secure


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.text = text or ("" if payload is None else str(payload))

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, items):
        self.items = list(items)
        self.calls = 0

    def request(self, *a, **kw):
        self.calls += 1
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        return item


def make(items, **kw):
    session = FakeSession(items)
    client = GatewayClient("https://x.test", min_interval=0, session=session, **kw)
    return client, session


def test_429_waits_at_least_60s_and_retries_once(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("dezhi.client.time.sleep", lambda s: slept.append(s))

    ok = FakeResponse(payload={"code": 100, "msg": "ok", "data": {"a": 1}, "success": True})
    client, session = make([
        FakeResponse(429, headers={"Retry-After": "30"}, text="rate"),
        ok,
    ])

    assert client.get("api/applet/x") == {"a": 1}
    assert session.calls == 2
    assert slept and slept[0] >= 60.0, "429 必须至少退避 60s"


def test_429_twice_does_not_loop(monkeypatch):
    monkeypatch.setattr("dezhi.client.time.sleep", lambda s: None)
    client, session = make([
        FakeResponse(429, headers={}, text="rate"),
        FakeResponse(429, headers={}, text="rate"),
    ])
    with pytest.raises(TransportError) as exc:
        client.get("api/applet/x")
    assert exc.value.status == 429
    assert session.calls == 2, "只允许重试一次"


def test_circuit_opens_after_three_failures():
    client, session = make([requests.ConnectionError("boom")], max_retries=0)
    for _ in range(3):
        with pytest.raises(TransportError):
            client.get("api/applet/x")
    calls_before = session.calls

    with pytest.raises(CircuitOpenError):
        client.get("api/applet/x")
    assert session.calls == calls_before, "熔断后不应再发请求"


def test_circuit_resets_on_success():
    ok = FakeResponse(payload={"code": 100, "msg": "ok", "data": 1, "success": True})
    client, _ = make([requests.ConnectionError("boom"), requests.ConnectionError("boom"), ok],
                     max_retries=0)
    for _ in range(2):
        with pytest.raises(TransportError):
            client.get("api/applet/x")
    assert client.get("api/applet/x") == 1
    assert client.breaker.failures == 0


def test_breaker_cooldown_half_open():
    now = [1000.0]
    breaker = CircuitBreaker(threshold=2, cooldown=600, clock=lambda: now[0])
    breaker.record_failure(); breaker.record_failure()
    with pytest.raises(CircuitOpenError):
        breaker.guard()

    now[0] += 601
    breaker.guard()  # 冷却结束，允许试探
    assert breaker.failures == 0


def test_business_error_does_not_open_circuit():
    """999 是参数问题，不是基础设施故障，不应触发熔断。"""
    client, _ = make([FakeResponse(payload={"code": 999, "msg": "参数不能为空", "data": None})])
    for _ in range(5):
        with pytest.raises(Exception):
            client.get("api/applet/x")
    assert client.breaker.failures == 0


@pytest.mark.skipif(not secure.available(), reason="DPAPI 仅 Windows")
def test_dpapi_roundtrip():
    blob = secure.protect(b"hello-token")
    assert blob and b"hello-token" not in blob
    assert secure.unprotect(blob) == b"hello-token"


@pytest.mark.skipif(not secure.available(), reason="Windows DPAPI 加密格式")
def test_token_store_not_plaintext(tmp_path):
    path = tmp_path / "token.json"
    store = TokenStore(path)
    store.save("SECRET-TOKEN-123", username="u")

    raw = path.read_text(encoding="utf-8")
    assert "SECRET-TOKEN-123" not in raw, "落盘内容不能出现明文 token"
    assert store.load()["token"] == "SECRET-TOKEN-123"


@pytest.mark.skipif(not secure.available(), reason="Windows DPAPI 迁移")
def test_token_store_migrates_legacy_plaintext(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"token": "OLD-PLAIN", "saved_at": 1}), encoding="utf-8")
    store = TokenStore(path)
    assert store.load()["token"] == "OLD-PLAIN"
    assert "OLD-PLAIN" not in path.read_text(encoding="utf-8"), "读到旧格式应自动迁移"


def test_stale_token_still_used_when_no_credentials(tmp_path):
    """TTL 只是本地启发值：没有密码可重登时，应先用旧 token 试一次。"""
    import json as _json
    from dezhi.auth import Authenticator
    from dezhi.config import DEFAULTS

    path = tmp_path / "token.json"
    TokenStore(path).save("STALE-TOKEN", username="")

    data = _json.loads(path.read_text(encoding="utf-8"))
    data["saved_at"] = 1_000_000_000  # 很久以前
    path.write_text(_json.dumps(data), encoding="utf-8")

    cfg = _json.loads(_json.dumps(DEFAULTS))
    cfg["auth"]["token_file"] = str(path)
    cfg["auth"]["username"] = ""
    cfg["auth"]["password"] = ""

    client = GatewayClient("https://x.test", min_interval=0)
    auth = Authenticator(client, cfg)
    assert auth.bootstrap() == "STALE-TOKEN"
    assert client.token == "STALE-TOKEN"


def test_missing_token_points_to_token_config(tmp_path):
    """没有 token 也没有密码时，报错应指向补充 token，而不是让人去配账号密码。"""
    import json as _json
    from dezhi.auth import Authenticator
    from dezhi.config import DEFAULTS
    from dezhi.errors import ApiError

    cfg = _json.loads(_json.dumps(DEFAULTS))
    cfg["auth"]["token_file"] = str(tmp_path / "none.json")
    cfg["auth"]["username"] = ""
    cfg["auth"]["password"] = ""

    client = GatewayClient("https://x.test", min_interval=0)
    auth = Authenticator(client, cfg)
    with pytest.raises(ApiError) as exc:
        auth.ensure()
    message = str(exc.value)
    assert "DEZHI_TOKEN" in message, "报错应提示补充 token"
    assert "无法登录" not in message, "不应把主因说成账号密码登录失败"
