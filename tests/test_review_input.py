from datetime import timedelta
import json
from decimal import Decimal
from unittest.mock import Mock

import pytest

from dezhi import secure
from dezhi.auth import TokenStore
from dezhi.balance import BalanceService
from dezhi.client import GatewayClient, CircuitBreaker
from dezhi.config import DEFAULTS
from dezhi.errors import ApiError, CircuitOpenError, ConfigError, ParseError, TransportError
from dezhi.models import Room
from dezhi.service import DezhiService
from dezhi.stats import fetch_unit_price, fetch_trend


@pytest.mark.parametrize("payload", [
    {"chargeTypeDetail": {"todayElectricUsed": "3.5", "unitPrice": "0.55"}},
    {"chargeTypeDetail": {"balance": None}, "remainingAmount": "7"},
    {"balance": "4", "remainingAmount": "3"},
    {"billTypeDetail": {"balance": "5"}}, {"buyElecTypeDetail": {"balance": "6"}},
    {"data": {"dataList": [{"remainingAmount": 1}, {"remainingAmount": 2}]}},
    {"balance": None, "surplusMoney": "4"}, {"balanceFen": "1.5"}, {"balance": False},
    {"balance": "12.3.4"}, {"balance": "1-2"}, {"balance": "5 kWh"},
    {"balance": "NaN"}, {"balance": "Infinity"}, {"balance": "1e999"},
    {"balance": 0, "online": False}, {"balance": 3, "unit": "kWh"},
    {"data": {"unit": "kWh", "balance": 3}},
    {"chargeTypeDetail": {"balance": 0, "deviceStatus": "offline"}},
    {"communicationCode": "different", "balance": 1},
    {"chargeTypeDetail": {"roomId": "different", "balance": 1}},
])
def test_unsafe_responses_never_saved(review_cfg, payload, tmp_path, caplog):
    service = DezhiService(review_cfg)
    payload = {"communicationCode": "sample", "SECRET-FIELD": "PRIVATE-RAW", **payload}
    service.client.request = Mock(return_value=payload)
    with pytest.raises(ParseError) as err:
        service.balance()
    assert service.store.last("sample") is None
    diagnostic = "".join(p.read_text() for p in (tmp_path / "failures").glob("*.json"))
    assert diagnostic
    for sentinel in ("PRIVATE-RAW", "SECRET-FIELD"):
        assert sentinel not in str(err.value) + diagnostic + caplog.text


@pytest.mark.parametrize("key,raw,expected", [
    ("balanceFen", "1234", "12.34"), ("balance", "-0.15", "-0.15"),
    ("balance", 0, "0"), ("balance", "￥1,203.45", "1203.45"),
])
def test_currency_path_units(review_cfg, key, raw, expected):
    assert BalanceService(Mock(), review_cfg).parse(
        {"chargeTypeDetail": {key: raw}}).amount == Decimal(expected)


def test_room_conflict_unmatched_and_duplicate(review_cfg):
    svc = DezhiService(review_cfg)
    svc.client.request = Mock()
    with pytest.raises(ConfigError):
        svc.balance(room_code="other")
    svc.client.request.assert_not_called()
    svc.cfg["room"]["id"] = ""
    item = {"roomId": "A", "roomType": "PROPERTY", "communicationCode": "sample"}
    for items in ([dict(item, communicationCode="other", electricNumber="sample")],
                  [item, dict(item, roomId="B")], [item, dict(item, communicationCode="other")]):
        svc.client.get = Mock(return_value={"roomInfoList": items})
        with pytest.raises(ParseError):
            svc.balance()
    svc.client.request.assert_not_called()
    assert svc.store.last("sample") is None


@pytest.mark.parametrize("error", [ApiError(999, "bad input"), TransportError("rejected")])
def test_failure_does_not_probe_alternatives(review_cfg, error):
    review_cfg["endpoints"]["balance_candidates"] = ["second"]
    service = DezhiService(review_cfg)
    service.client.request = Mock(side_effect=error)
    with pytest.raises(type(error)):
        service.balance()
    assert service.client.request.call_count == 1


def test_price_cache_and_trend_follow_resolved_room(review_cfg, ledger, sample, instant):
    client = Mock()
    review_cfg["stats"]["unit_price"] = None
    review_cfg["room"].update(code="", id="", type="")
    room = sample(1).room
    other = Room(room_code="other", room_id="B", room_type="PROPERTY")
    client.get.side_effect = ["0.55", "0.21", {}, "-3"]
    for target, expected in [(room, "0.55"), (other, "0.21"), (room, "0.55")]:
        assert fetch_unit_price(client, review_cfg, ledger, room=target, now=instant) == Decimal(expected)
    fetch_trend(client, review_cfg, room=room)
    assert [call.kwargs["params"]["roomId"] for call in client.get.call_args_list] == ["A", "B", "A"]
    assert fetch_unit_price(client, review_cfg, ledger, room=room, now=instant + timedelta(days=2)) is None
    for fixed in ("-3", "NaN", "Infinity", "0.55元/度"):
        review_cfg["stats"]["unit_price"] = fixed
        assert fetch_unit_price(client, review_cfg, ledger, room=room) is None
    review_cfg["stats"]["unit_price"] = 0
    assert fetch_unit_price(client, review_cfg, ledger, room=room) == 0


@pytest.mark.parametrize("base,path,verify", [
    ("http://meter.example.invalid", "detail", True),
    ("https://meter.example.invalid", "https://other.invalid/detail", True),
    ("https://meter.example.invalid", "https://meter.example.invalid:444/detail", True),
    ("https://meter.example.invalid", "detail", False),
    (DEFAULTS["gateway"]["base_url"], "detail", True),
])
def test_block_unsafe_authenticated_target_before_transport(base, path, verify):
    session = Mock()
    client = GatewayClient(base, session=session, verify_tls=verify)
    client.token = "local-demo"
    with pytest.raises(ConfigError):
        client.get(path)
    session.request.assert_not_called()


def test_repeated_circuit_opening():
    clock = Mock(return_value=0)
    breaker = CircuitBreaker(threshold=2, cooldown=5, clock=clock)
    for cycle in range(3):
        breaker.guard()
        breaker.record_failure()
        breaker.record_failure()
        with pytest.raises(CircuitOpenError):
            breaker.guard()
        clock.return_value += 5


def test_cache_protection_failure_preserves_existing_file(tmp_path, monkeypatch):
    path = tmp_path / "cache"
    original = json.dumps({"saved_at": 123, "token": "fixture-only"})
    path.write_text(original)
    store = TokenStore(path)
    monkeypatch.setattr(secure, "IS_WINDOWS", True)
    monkeypatch.setattr(secure, "protect", lambda *_: None)
    assert store.load()["saved_at"] == 123
    with pytest.raises(ApiError):
        store.save("replace")
    assert path.read_text() == original
    monkeypatch.setattr(secure, "protect", lambda *_: b"protected")
    store.load()
    assert json.loads(path.read_text())["saved_at"] == 123
    assert "fixture-only" not in path.read_text()


def test_id_only_resolution_uses_communication_code_across_report_and_alerts(review_cfg):
    from dezhi.alert import AlertPolicy
    review_cfg["room"].update(code="")
    review_cfg["stats"]["unit_price"] = None
    service = DezhiService(review_cfg)
    original = {"roomId": "A", "communicationCode": "sample", "roomType": "PROPERTY"}
    service.client.get = Mock(side_effect=[{"roomInfoList": [
        {"roomId": "B", "electricNumber": "sample", "communicationCode": "other",
         "roomType": "PROPERTY"}, original]}, "0.55", {}])
    service.client.request = Mock(return_value={
        "roomId": "A", "chargeTypeDetail": {"balance": 2, "todayElectricUsed": 2}})
    report = service.report()
    assert service.client.request.call_args.kwargs["params"] == {"roomId": "A", "roomType": "PROPERTY"}
    assert all(c.kwargs["params"]["roomId"] == "A" for c in service.client.get.call_args_list[1:])
    assert report["room"]["room_code"] == "sample"
    assert report["today_spend"] == "1.10"
    assert service.store.last("sample") and not service.store.last("other")
    service.client.get = Mock(return_value={"roomInfoList": [original]})
    item = service.balance()
    assert AlertPolicy(review_cfg, service.store).process(item)[0].room_code == "sample"


def test_bad_dpapi_cache_and_non_windows_age(tmp_path, monkeypatch):
    path = tmp_path / "cache"
    store = TokenStore(path)
    monkeypatch.setattr(secure, "protect", lambda *_: None)
    monkeypatch.setattr(secure, "IS_WINDOWS", False)
    store.save("fixture")
    original = path.read_bytes()
    monkeypatch.setattr(store, "_write", Mock(side_effect=AssertionError("unexpected rewrite")))
    assert store.load()["saved_at"] == store.load()["saved_at"]
    assert original == path.read_bytes()
    for data in ([], {"enc": "dpapi", "blob": "%%%"}, {"token": 42}):
        path.write_text(json.dumps(data))
        assert store.load() is None


def test_authenticated_request_does_not_follow_redirect(review_cfg):
    session = Mock()
    session.request.return_value.status_code = 307
    client = GatewayClient(review_cfg["gateway"]["base_url"], session=session)
    client.token = "demo"
    with pytest.raises(TransportError):
        client.get("balance")
    assert session.request.call_count == 1
    assert session.request.call_args.kwargs["allow_redirects"] is False
