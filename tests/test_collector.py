import json
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest
import requests

from dezhi import collector

TOKEN = "fixture-collector-secret"
ORIGIN = "https://gateway.example.test"


@pytest.fixture
def settings(monkeypatch, tmp_path):
    token = tmp_path / "token"
    token.write_text(TOKEN + "\n", encoding="ascii")
    monkeypatch.setenv("DEZHI_BASE_URL", ORIGIN)
    monkeypatch.setenv("DEZHI_ROOM_ID", "fixture-room")
    monkeypatch.setenv("DEZHI_ROOM_TYPE", "PROPERTY")
    monkeypatch.setenv("DEZHI_TOKEN_FILE", str(token))
    return token


def test_fixed_request_and_snapshot(settings, tmp_path):
    url, room, token = collector.read_settings()
    session = Mock(spec=requests.Session)
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {
        "code": 100, "data": {"chargeTypeDetail": {"balance": Decimal("-0.07")}},
    }
    cents = collector.fetch_balance(session, url, room, token)
    session.get.assert_called_once_with(
        ORIGIN + "/api/applet/user/bill/roomOverviewDetail",
        params={"roomId": "fixture-room", "roomType": "PROPERTY"},
        headers={"Accept": "application/json", "token": TOKEN},
        timeout=(5, 10), verify=True, allow_redirects=False,
    )
    path = tmp_path / "readings.json"
    collector.publish_snapshot(path, cents)
    sample, = json.loads(path.read_text(encoding="utf-8"))
    assert set(sample) == {"balanceCents", "updatedAt"}
    assert sample["balanceCents"] == -7
    assert datetime.fromisoformat(sample["updatedAt"]).utcoffset() is not None


@pytest.mark.parametrize("origin", [
    "http://gateway.example.test", "https://gateway.example.test/path",
    "https://name@gateway.example.test", "https://gateway.example.test:8080",
])
def test_rejects_invalid_upstream(settings, monkeypatch, origin):
    monkeypatch.setenv("DEZHI_BASE_URL", origin)
    with pytest.raises(collector.CollectionError, match="invalid_settings"):
        collector.read_settings()


@pytest.mark.parametrize(("status", "body", "reason"), [
    (302, {}, "upstream_http_error"),
    (200, {"code": 103, "msg": TOKEN}, "token_rejected"),
    (200, {"code": 100, "data": {"chargeTypeDetail": {"balance": "0.009"}}}, "invalid_balance"),
])
def test_failure_keeps_snapshot_and_logs_safe(settings, monkeypatch, tmp_path, caplog, status, body, reason):
    path = tmp_path / "readings.json"
    path.write_text("previous", encoding="utf-8")
    monkeypatch.setattr(collector, "SNAPSHOT", path)
    session = Mock()
    session.get.return_value.status_code = status
    session.get.return_value.json.return_value = body
    monkeypatch.setattr(collector.requests, "Session", lambda: nullcontext(session))
    assert collector.main(["--once"]) == 1
    assert session.trust_env is False
    assert path.read_text(encoding="utf-8") == "previous"
    assert reason in caplog.text
    assert TOKEN not in caplog.text
