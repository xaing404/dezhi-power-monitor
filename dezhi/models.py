"""领域模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


CURRENCY_UNITS = {"cny", "rmb", "元", "¥", "￥"}


def number(value: Any) -> Decimal | None:
    """拒绝非有限、异常指数以及超出本项目金额精度的数。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return n if n.is_finite() and -12 <= n.adjusted() <= 12 else None


def currency_amount(value, unit="CNY", status=None) -> Decimal | None:
    if str(unit or "").strip().lower() not in CURRENCY_UNITS:
        return None
    if str(status or "").strip().lower() in {"offline", "离线", "disconnected", "invalid"}:
        return None
    return number(value)


def row_amount(row) -> Decimal | None:
    # 老表无单位列时按旧版人民币库处理，有该列却为空时不猜。
    return currency_amount(row.get("amount"), row.get("unit", "CNY"), row.get("status"))


def cents(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_text(value, *, signed=False) -> str:
    n = Decimal(str(value))
    if n and not cents(n):
        return ("−" if n < 0 else "+" if signed else "") + "不足0.01"
    return format(cents(n), "+.2f" if signed else ".2f")


def rate_text(rate, exact, threshold) -> str:
    """两位小数无法解释越线时，保留足以区分阈值的精度。"""
    if rate is None:
        return "-"
    exact = number(exact)
    if exact is not None and Decimal(str(rate)) <= Decimal(str(threshold)) < exact:
        return format(exact, ".12f").rstrip("0").rstrip(".")
    return money_text(rate)


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


@dataclass
class Room:
    room_id: str | None = None
    room_code: str | None = None      # 截图里的「编码」，对应 communicationCode，如 YOUR_ROOM_CODE
    name: str | None = None           # 如 YOUR_ROOM_NAME
    full_name: str | None = None      # 如 示例大学示例校区5栋...YOUR_ROOM_NAME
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
    meter_verified: bool = False  # 已核验区间计量与电价，可作为独立消费证据

    @property
    def today_spend(self) -> Decimal | None:
        """今日已花费 = 今日用电量 × 电价，保留两位小数。"""
        if any(number(v) is None or v < 0 for v in (self.today_kwh, self.unit_price)):
            return None
        return cents(self.today_kwh * self.unit_price)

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
