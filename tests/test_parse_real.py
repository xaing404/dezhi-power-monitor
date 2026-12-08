"""基于真实响应结构的解析回归测试（P2）。

每个 fixture 对应一种真实可能出现的形态：
    charge_normal  本账号现状（roomChargeType=CHARGE）
    buy_elec       预付费购电类型
    bill           账单类型
    renamed        接口改字段名（L2 语义兜底）
    cents          分为单位的整数
    empty/malformed 异常响应，必须抛错而不是返回 0
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from dezhi.balance import BalanceService
from dezhi.client import GatewayClient
from dezhi.config import DEFAULTS
from dezhi.errors import ParseError

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture()
def svc(tmp_path) -> BalanceService:
    cfg = json.loads(json.dumps(DEFAULTS))
    cfg["storage"]["failed_dir"] = str(tmp_path / "failed")
    client = GatewayClient("https://example.invalid", min_interval=0)
    return BalanceService(client, cfg)


@pytest.mark.parametrize(
    "fixture,expected,path",
    [
        ("charge_normal", Decimal("13.34"), "chargeTypeDetail.balance"),
        ("buy_elec", Decimal("88.5"), "buyElecTypeDetail.electricBalance"),
        ("bill", Decimal("120.0"), "billTypeDetail.fee"),
        ("renamed", Decimal("7.20"), "remainingAmount"),
        ("cents", Decimal("13.34"), "chargeTypeDetail.balanceFen"),
    ],
)
def test_amount_and_source_path(svc, fixture, expected, path):
    reading = svc.parse(load(fixture))
    assert reading.amount == expected
    assert reading.source_path == path, "命中路径必须稳定，改版时靠它报警"


def test_real_structure_has_l1_hit(svc):
    """真实响应必须命中 L1 配置路径，不能落到 L3 数值启发。"""
    reading = svc.parse(load("charge_normal"))
    assert reading.source_path in DEFAULTS["parse"]["amount_paths"]


def test_status_from_real_response(svc):
    assert svc.parse(load("charge_normal")).status == "normal"


@pytest.mark.parametrize("fixture", ["empty", "malformed"])
def test_bad_payload_raises_and_dumps(svc, fixture, tmp_path):
    with pytest.raises(ParseError) as exc:
        svc.parse(load(fixture))
    dumped = list((tmp_path / "failed").glob("*.json"))
    assert dumped, "ParseError 时必须把原始响应落盘"
    assert "原始响应已存" in str(exc.value)


def test_never_returns_zero_on_missing_field(svc):
    """缺字段不能静默返回 0，否则会被误判成欠费。"""
    with pytest.raises(ParseError):
        svc.parse({"roomChargeType": "CHARGE", "chargeTypeDetail": {"totalElectric": 1}})
