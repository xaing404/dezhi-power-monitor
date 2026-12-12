"""解析层单测：余额字段定位必须对各种返回结构都稳。"""

from __future__ import annotations

from decimal import Decimal

import pytest

from dezhi.balance import BalanceService, dig, to_decimal
from dezhi.client import GatewayClient
from dezhi.config import DEFAULTS
from dezhi.errors import ParseError


@pytest.fixture()
def svc(tmp_path) -> BalanceService:
    client = GatewayClient("https://example.invalid/api", min_interval=0)
    return BalanceService(client, {**DEFAULTS, "storage": {"failed_dir": str(tmp_path)}})


def test_dig_simple():
    assert dig({"a": {"b": 1}}, "a.b") == 1
    assert dig({"a": [{"b": 2}]}, "a[0].b") == 2
    assert dig({"a": 1}, "a.b.c") is None


def test_to_decimal_variants():
    assert to_decimal("14.79") == Decimal("14.79")
    assert to_decimal("¥1,234.50") == Decimal("1234.50")
    assert to_decimal(14) == Decimal("14")
    assert to_decimal("") is None
    assert to_decimal(None) is None
    assert to_decimal(True) is None


def test_explicit_path_hit(svc):
    payload = {"code": 100, "data": {"room": {"surplusMoney": "14.79", "state": "NORMAL"}}}
    reading = svc.parse(payload["data"])
    assert reading.amount == Decimal("14.79")
    assert reading.source_path == "room.surplusMoney"


def test_semantic_fallback(svc):
    payload = {"data": {"dataList": [{"roomName": "1-101", "remainingAmount": 8.5}]}}
    reading = svc.parse(payload)
    assert reading.amount == Decimal("8.5")
    assert "remainingAmount" in reading.source_path


def test_cent_field_normalized(svc):
    payload = {"data": {"balanceFen": 1479}}
    reading = svc.parse(payload)
    assert reading.amount == Decimal("14.79")


def test_no_amount_raises(svc):
    with pytest.raises(ParseError):
        svc.parse({"data": {"roomName": "1-101"}})


def test_status_extracted(svc):
    payload = {"data": {"balance": 3.2, "state": "NORMAL"}}
    assert svc.parse(payload).status == "NORMAL"
