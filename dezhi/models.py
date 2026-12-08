"""领域模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


@dataclass
class Room:
    room_id: str | None = None
    room_code: str | None = None      # 截图里的「编码」，对应 electricNumber，如 YOUR_ROOM_CODE
    name: str | None = None           # 如 YOUR_ROOM_NAME
    full_name: str | None = None      # 如 示例大学罗文校区5-8栋...YOUR_ROOM_NAME
    community: str | None = None
    building: str | None = None
    room_type: str | None = None      # 接口必填：roomType
    device_id: str | None = None      # deviceBalance 用
    enable_charge: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "room_code": self.room_code,
            "name": self.name,
            "full_name": self.full_name,
            "room_type": self.room_type,
            "device_id": self.device_id,
            "enable_charge": self.enable_charge,
        }


@dataclass
class BalanceReading:
    amount: Decimal | None
    unit: str = "CNY"
    room: Room | None = None
    status: str | None = None
    source_path: str = ""             # 命中的字段路径，便于回归
    raw_value: Any = None
    fetched_at: datetime = field(default_factory=_now)
    endpoint: str = ""
    today_kwh: Decimal | None = None  # 今日用电量（平台 todayElectricUsed）
    unit_price: Decimal | None = None # 电价（元/kWh），由 getElectricUnitPrice 取得
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def today_spend(self) -> Decimal | None:
        """今日已花费 = 今日用电量 × 电价，保留两位小数。"""
        if self.today_kwh is None or self.unit_price is None:
            return None
        return (self.today_kwh * self.unit_price).quantize(Decimal("0.01"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "amount": str(self.amount) if self.amount is not None else None,
            "unit": self.unit,
            "status": self.status,
            "room": self.room.as_dict() if self.room else None,
            "source_path": self.source_path,
            "today_kwh": str(self.today_kwh) if self.today_kwh is not None else None,
            "unit_price": str(self.unit_price) if self.unit_price is not None else None,
            "today_spend": str(self.today_spend) if self.today_spend is not None else None,
            "fetched_at": self.fetched_at.isoformat(timespec="seconds"),
            "endpoint": self.endpoint,
        }

    @property
    def is_low(self) -> bool:
        return self.amount is not None and self.amount <= Decimal("10")
