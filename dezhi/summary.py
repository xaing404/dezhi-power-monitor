"""日报 / 周报的统计口径与发送时机。

数据全部来自本地 ``readings``，不额外请求平台接口：

    窗口消费 = 相邻读数中「余额下降」的部分累加
               充值造成的余额上升不计为负消费；
               两次读数之间「先充值后消费」会低估，这是稀疏采样的固有限制。

    数据充分 = 有效读数 ≥2 且窗口覆盖率 ≥ 75%
               24h 需覆盖 ≥18h，7d 需覆盖 ≥126h；
               不足时邮件明确标注「数据不足」，不把部分数据当完整周期。

日报 / 周报的触发只依赖配置与 ``meta`` 去重键，发送动作由 CLI 负责。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Any

from .models import BalanceReading
from .store import ReadingStore

log = logging.getLogger("dezhi.summary")

DAILY_KEY = "daily_summary_date"
WEEKLY_KEY = "weekly_summary_week"
MIN_COVERAGE_RATIO = 0.75


@dataclass(frozen=True)
class WindowUsage:
    """一个统计窗口内的消费估算。"""

    spend: Decimal | None
    samples: int
    coverage_hours: float
    window_hours: float
    sufficient: bool
    first_at: datetime | None = None
    last_at: datetime | None = None

    def kwh(self, unit_price: Decimal | None) -> Decimal | None:
        if self.spend is None or unit_price is None or unit_price <= 0:
            return None
        return (self.spend / unit_price).quantize(Decimal("0.01"))

    def as_dict(self, unit_price: Decimal | None = None) -> dict[str, Any]:
        kwh = self.kwh(unit_price)
        return {
            "spend": str(self.spend) if self.spend is not None else None,
            "spend_text": _fmt2(self.spend),
            "kwh": str(kwh) if kwh is not None else None,
            "kwh_text": _fmt2(kwh),
            "samples": self.samples,
            "coverage_hours": round(self.coverage_hours, 1),
            "window_hours": self.window_hours,
            "sufficient": self.sufficient,
        }


def _fmt2(value: Decimal | None) -> str | None:
    return f"{float(value):.2f}" if value is not None else None


def _signed2(value: Decimal | None) -> str | None:
    return f"{float(value):+.2f}" if value is not None else None


def _parse_at(text: Any, *, default: str = "22:00") -> dtime | None:
    raw = str(text or default).strip()
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        log.warning("汇总时间格式错误：%r，已忽略", text)
        return None


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    stats = (cfg or {}).get("stats", {}) or {}
    value = stats.get(name) or {}
    return value if isinstance(value, dict) else {}


def window(
    store: ReadingStore,
    room_code: str,
    start: datetime,
    end: datetime,
    *,
    min_ratio: float = MIN_COVERAGE_RATIO,
) -> WindowUsage:
    """读取一个窗口并判定数据是否充分。"""
    hours = max((end - start).total_seconds() / 3600.0, 0.0)
    if not room_code:
        return WindowUsage(None, 0, 0.0, hours, False)
    raw = store.window_usage(room_code, start, end)
    spend = raw.get("spend")
    coverage = float(raw.get("coverage_hours") or 0.0)
    sufficient = spend is not None and coverage >= hours * min_ratio
    return WindowUsage(
        spend=spend if isinstance(spend, Decimal) else None,
        samples=int(raw.get("samples") or 0),
        coverage_hours=coverage,
        window_hours=hours,
        sufficient=sufficient,
        first_at=raw.get("first_at"),
        last_at=raw.get("last_at"),
    )


def estimate_runtime(
    balance: Decimal | None,
    avg_daily: Decimal | None,
) -> tuple[float | None, float | None]:
    """按日均消费估算可用时长，返回 ``(天数, 小时数)``。

    换算关系：小时 = 余额 / 日均消费 × 24；天数 = 余额 / 日均消费。
    两个字段都从同一个未舍入的比值换算后再各自保留 1 位小数，
    避免先舍入天数再乘 24 造成误差放大或二次舍入不一致。
    余额 ≤0 视为已耗尽；日均缺失或 ≤0 时无法估算。
    """
    if balance is None or avg_daily is None:
        return None, None
    if balance <= 0:
        return 0.0, 0.0
    if avg_daily <= 0:
        return None, None
    raw_days = float(balance / avg_daily)
    return round(raw_days, 1), round(raw_days * 24.0, 1)


def format_runtime(
    balance: Decimal | None,
    days: float | None,
    hours: float | None,
) -> str:
    """统一展示可用时长，小时在前、天数在后：``16.8 小时（0.7 天）``。"""
    if balance is not None and balance <= 0:
        return "0 小时（0 天，余额已耗尽）"
    if days is None or hours is None:
        return "-"
    if hours <= 0:
        return "不足 0.1 小时（0.0 天）"
    return f"{hours:.1f} 小时（{days:.1f} 天）"


def _delta(current: Decimal | None, previous: Decimal | None) -> Decimal | None:
    if current is None or previous is None:
        return None
    return current - previous


def _delta_pct(delta: Decimal | None, base: Decimal | None) -> float | None:
    if delta is None or base is None or base <= 0:
        return None
    return round(float(delta / base * 100), 1)


def _avg_per_day(usage: WindowUsage, days: int) -> Decimal | None:
    if not usage.sufficient or usage.spend is None:
        return None
    return (usage.spend / Decimal(days)).quantize(Decimal("0.01"))


def build_daily_summary(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """最近 24 小时汇总，含与前 24 小时、近 7 天日均的对比。"""
    moment = now or reading.fetched_at
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    current = window(store, code, moment - timedelta(hours=24), moment)
    previous = window(store, code, moment - timedelta(hours=48), moment - timedelta(hours=24))
    week = window(store, code, moment - timedelta(days=7), moment)

    avg7 = _avg_per_day(week, 7)
    avg7_kwh = None
    if avg7 is not None and price is not None and price > 0:
        avg7_kwh = (avg7 / price).quantize(Decimal("0.01"))
    delta_prev = _delta(current.spend, previous.spend) if previous.sufficient else None
    delta_avg7 = _delta(current.spend, avg7) if current.sufficient else None
    balance = reading.amount
    days_left, hours_left = estimate_runtime(balance, avg7)

    return {
        "kind": "daily",
        "room": room.as_dict() if room else None,
        "at": moment.isoformat(timespec="seconds"),
        "balance": str(balance) if balance is not None else None,
        "balance_text": _fmt2(balance),
        "unit_price": str(price) if price is not None else None,
        "usage": current.as_dict(price),
        "prev_usage": previous.as_dict(price),
        "delta_prev": str(delta_prev) if delta_prev is not None else None,
        "delta_prev_text": _signed2(delta_prev),
        "delta_prev_pct": _delta_pct(delta_prev, previous.spend),
        "avg7": str(avg7) if avg7 is not None else None,
        "avg7_text": _fmt2(avg7),
        "avg7_kwh": str(avg7_kwh) if avg7_kwh is not None else None,
        "avg7_kwh_text": _fmt2(avg7_kwh),
        "delta_avg7": str(delta_avg7) if delta_avg7 is not None else None,
        "delta_avg7_text": _signed2(delta_avg7),
        "delta_avg7_pct": _delta_pct(delta_avg7, avg7),
        "days_left": days_left,
        "hours_left": hours_left,
        "runtime_text": format_runtime(balance, days_left, hours_left),
    }


def build_weekly_summary(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """滚动 7 天 vs 前 7 天的用电周报。"""
    moment = now or reading.fetched_at
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    current = window(store, code, moment - timedelta(days=7), moment)
    previous = window(store, code, moment - timedelta(days=14), moment - timedelta(days=7))

    avg_daily = _avg_per_day(current, 7)
    delta = _delta(current.spend, previous.spend) if previous.sufficient else None
    balance = reading.amount
    days_left, hours_left = estimate_runtime(balance, avg_daily)

    avg_kwh = None
    if avg_daily is not None and price is not None and price > 0:
        avg_kwh = (avg_daily / price).quantize(Decimal("0.01"))

    return {
        "kind": "weekly",
        "room": room.as_dict() if room else None,
        "at": moment.isoformat(timespec="seconds"),
        "period": {
            "start": (moment - timedelta(days=7)).date().isoformat(),
            "end": moment.date().isoformat(),
        },
        "balance": str(balance) if balance is not None else None,
        "balance_text": _fmt2(balance),
        "unit_price": str(price) if price is not None else None,
        "usage": current.as_dict(price),
        "prev_usage": previous.as_dict(price),
        "delta": str(delta) if delta is not None else None,
        "delta_text": _signed2(delta),
        "delta_pct": _delta_pct(delta, previous.spend),
        "daily_avg": str(avg_daily) if avg_daily is not None else None,
        "daily_avg_text": _fmt2(avg_daily),
        "daily_avg_kwh": str(avg_kwh) if avg_kwh is not None else None,
        "daily_avg_kwh_text": _fmt2(avg_kwh),
        "days_left": days_left,
        "hours_left": hours_left,
        "runtime_text": format_runtime(balance, days_left, hours_left),
    }


def repeat_context(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """低余额提醒邮件需要的最近 60 分钟、近 7 天日均与可用时间。"""
    moment = now or reading.fetched_at
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    usage = window(store, code, moment - timedelta(hours=1), moment)
    week = window(store, code, moment - timedelta(days=7), moment)
    avg7 = _avg_per_day(week, 7)
    avg7_kwh = None
    if avg7 is not None and price is not None and price > 0:
        avg7_kwh = (avg7 / price).quantize(Decimal("0.01"))
    days_left, hours_left = estimate_runtime(reading.amount, avg7)
    return {
        "usage": usage.as_dict(price),
        "avg7": {
            "avg7": str(avg7) if avg7 is not None else None,
            "avg7_text": _fmt2(avg7),
            "avg7_kwh": str(avg7_kwh) if avg7_kwh is not None else None,
            "avg7_kwh_text": _fmt2(avg7_kwh),
        },
        "days_left": days_left,
        "hours_left": hours_left,
    }


def build_summary(
    kind: str,
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if kind == "daily":
        return build_daily_summary(store, reading, unit_price=unit_price, now=now)
    if kind == "weekly":
        return build_weekly_summary(store, reading, unit_price=unit_price, now=now)
    raise ValueError(f"未知汇总类型：{kind}")


# ------------------------------------------------------------------ 发送时机
def iso_week(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


def daily_due(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> bool:
    section = _section(cfg, "daily_summary")
    if not section.get("enabled"):
        return False
    target = _parse_at(section.get("at"))
    if target is None:
        return False
    if now.timetz().replace(tzinfo=None) < target:
        return False
    return store.meta_get(DAILY_KEY) != now.strftime("%Y-%m-%d")


def weekly_due(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> bool:
    section = _section(cfg, "weekly_summary")
    if not section.get("enabled"):
        return False
    try:
        weekday = int(section.get("weekday", 6))
    except (TypeError, ValueError):
        log.warning("weekly_summary.weekday 非法：%r，已忽略", section.get("weekday"))
        return False
    if not 0 <= weekday <= 6:
        log.warning("weekly_summary.weekday 超出 0-6：%r，已忽略", weekday)
        return False
    if now.weekday() != weekday:
        return False
    target = _parse_at(section.get("at"))
    if target is None:
        return False
    if now.timetz().replace(tzinfo=None) < target:
        return False
    return store.meta_get(WEEKLY_KEY) != iso_week(now)


def due_summaries(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> list[str]:
    due: list[str] = []
    if daily_due(cfg, now, store):
        due.append("daily")
    if weekly_due(cfg, now, store):
        due.append("weekly")
    return due


def mark_sent(kind: str, store: ReadingStore, now: datetime) -> None:
    if kind == "daily":
        store.meta_set(DAILY_KEY, now.strftime("%Y-%m-%d"), now=now)
    elif kind == "weekly":
        store.meta_set(WEEKLY_KEY, iso_week(now), now=now)
    else:
        raise ValueError(f"未知汇总类型：{kind}")


def _next_daily(now: datetime, target: dtime) -> datetime:
    candidate = datetime.combine(now.date(), target, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def _next_weekly(now: datetime, weekday: int, target: dtime) -> datetime:
    delta_days = (weekday - now.weekday()) % 7
    day: date = now.date() + timedelta(days=delta_days)
    candidate = datetime.combine(day, target, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


def next_summary_wake(cfg: dict[str, Any], now: datetime) -> datetime | None:
    """下一个严格晚于 now 的汇总时刻；用于把下一次轮询提前到点。"""
    candidates: list[datetime] = []

    daily = _section(cfg, "daily_summary")
    if daily.get("enabled"):
        target = _parse_at(daily.get("at"))
        if target is not None:
            candidates.append(_next_daily(now, target))

    weekly = _section(cfg, "weekly_summary")
    if weekly.get("enabled"):
        target = _parse_at(weekly.get("at"))
        try:
            weekday = int(weekly.get("weekday", 6))
        except (TypeError, ValueError):
            weekday = -1
        if target is not None and 0 <= weekday <= 6:
            candidates.append(_next_weekly(now, weekday, target))

    return min(candidates) if candidates else None
