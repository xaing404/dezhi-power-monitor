"""两步流程契约测试：overview → roomOverviewDetail。

结构来自 2026-12-06 的真实响应（docs/05-端点结论.md），字段名已核实：
    - 页面「编码」= communicationCode（不是 electricNumber）
    - 余额 = chargeTypeDetail.balance（roomChargeType=CHARGE 时）
    - address 只在 roomInfoList 里，需要回填到 roomDetail
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from dezhi.errors import ParseError

from dezhi.balance import BalanceService
from dezhi.client import GatewayClient
from dezhi.config import DEFAULTS

ROOM_ID = "1000000000000000001"

ROOM_DETAIL = {
    "roomChargeType": "CHARGE",
    "electricNumber": "100000000003",
    "communicationCode": "TEST000000001",
    "roomId": ROOM_ID,
    "roomType": "PROPERTY",
    "deviceId": "1000000000000000002",
    "deviceName": "1-101",
    "deviceStatus": "normal",
    "deviceStatusName": "正常",
    "online": True,
    "overdue": False,
    "enableCharge": 0,
    "transformerRate": 1.0,
    "buyElecTypeDetail": {"electricBalance": None, "totalElectric": None},
    "chargeTypeDetail": {"balance": 13.34, "charge": 13.75, "totalElectric": 685.13},
    "billTypeDetail": None,
}

OVERVIEW = {
    "roomDetail": ROOM_DETAIL,
    "roomInfoList": [
        {
            "id": ROOM_ID,
            "address": "示例大学示例校区1栋1-101",
            "roomType": "PROPERTY",
        }
    ],
}


class FakeClient:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def get(self, path, params=None, **kw):
        self.calls.append((path, dict(params or {})))
        return self.mapping[path]

    def request(self, method, path, params=None, **kw):
        return self.get(path, params=params)


def test_rooms_prefers_room_detail_and_backfills_address():
    client = FakeClient({DEFAULTS["endpoints"]["room_list"]: OVERVIEW})
    svc = BalanceService(client, DEFAULTS)
    rooms = svc.rooms()

    assert len(rooms) == 1, "roomDetail 与 roomInfoList 同 id，应去重"
    room = rooms[0]
    assert room.room_code == "TEST000000001", "编码应取 communicationCode"
    assert room.room_id == ROOM_ID
    assert room.name == "1-101"
    assert room.room_type == "PROPERTY"
    assert room.device_id == "1000000000000000002"
    assert room.full_name and "1-101" in room.full_name, "address 需从 roomInfoList 回填"


def test_balance_resolves_room_then_calls_detail():
    mapping = {
        DEFAULTS["endpoints"]["room_list"]: OVERVIEW,
        DEFAULTS["endpoints"]["room_detail"]: ROOM_DETAIL,
    }
    client = FakeClient(mapping)
    svc = BalanceService(client, DEFAULTS)

    reading = svc.balance(room_code="TEST000000001")

    assert reading.amount == Decimal("13.34")
    assert reading.source_path == "chargeTypeDetail.balance"
    assert reading.endpoint == DEFAULTS["endpoints"]["room_detail"]
    assert reading.status == "normal"

    path, params = client.calls[-1]
    assert params["roomId"] == ROOM_ID
    assert params["roomType"] == "PROPERTY"


def test_balance_does_not_confuse_electric_number():
    """electricNumber(100000000003) 不是页面编码，不能被当成 roomCode 匹配。"""
    client = FakeClient({
        DEFAULTS["endpoints"]["room_list"]: OVERVIEW,
        DEFAULTS["endpoints"]["room_detail"]: ROOM_DETAIL,
    })
    svc = BalanceService(client, DEFAULTS)
    with pytest.raises(ParseError):
        svc.balance(room_code="100000000003")
    assert len(client.calls) == 1
