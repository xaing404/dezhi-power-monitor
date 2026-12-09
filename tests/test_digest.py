"""统计口径与邮件数据包：日序列、余额变化、过期数据与图表降级。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi import digest as digest_mod
from dezhi.digest import build_digest
from dezhi.models import BalanceReading, Room
from dezhi.stats import balance_change, daily_series, summarize_days, timezone_of
from dezhi.store import ReadingStore

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))
CFG = {
    "alert": {"levels": {"enabled": True, "stale_after_minutes": 180}},
    "stats": {"timezone": "Asia/Shanghai", "unit_price": "0.50", "charts": {"enabled": True}},
    "watch": {"interval_minutes": 60, "low_interval_minutes": 30},
}


def reading(amount, when: datetime, *, code: str = CODE) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)) if amount is not None else None,
        room=Room(room_code=code, name="1-101", device_id="METER-1"),
        fetched_at=when,
        unit_price=Decimal("0.50"),
    )


def save(store: ReadingStore, amount, when: datetime, *, code: str = CODE) -> None:
    store.save(reading(amount, when, code=code))


def seed_day(store, day: date, start: float, end: float, *, step_hours: int = 2) -> None:
    """一天 12 条读数，余额从 start 线性降到 end（12 条 × 2 小时，覆盖 22h）。"""
    hours = list(range(0, 24, step_hours))
    for index, hour in enumerate(hours):
        ratio = index / max(1, len(hours) - 1)
        amount = start + (end - start) * ratio
        save(store, f"{amount:.2f}", datetime(day.year, day.month, day.day, hour, 5, tzinfo=LOCAL))


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "digest.db")


# ------------------------------------------------------------- 余额变化
def test_balance_change_detects_consumption(store):
    save(store, "2.36", datetime(2026, 12, 9, 13, 0, tzinfo=LOCAL))
    change = balance_change(store, CODE, Decimal("1.76"), datetime(2026, 12, 9, 14, 0, tzinfo=LOCAL))
    assert change.status == "ok"
    assert change.previous == Decimal("2.36")
    assert change.delta == Decimal("-0.60")
    assert change.recharged is False


def test_balance_change_detects_recharge(store):
    save(store, "0.80", datetime(2026, 12, 9, 13, 0, tzinfo=LOCAL))
    change = balance_change(store, CODE, Decimal("10.00"), datetime(2026, 12, 9, 14, 0, tzinfo=LOCAL))
    assert change.delta == Decimal("9.20")
    assert change.recharged is True


def test_balance_change_without_history(store):
    change = balance_change(store, CODE, Decimal("2.00"), datetime(2026, 12, 9, 14, 0, tzinfo=LOCAL))
    assert change.status == "no_history"
    assert change.previous is None
    assert change.delta is None


def test_balance_change_ignores_null_amounts(store):
    store.save(BalanceReading(amount=None, room=Room(room_code=CODE), fetched_at=datetime(2026, 12, 9, 13, 0, tzinfo=LOCAL)))
    save(store, "3.00", datetime(2026, 12, 9, 12, 0, tzinfo=LOCAL))
    change = balance_change(store, CODE, Decimal("2.00"), datetime(2026, 12, 9, 14, 0, tzinfo=LOCAL))
    assert change.status == "ok"
    assert change.previous == Decimal("3.00")


# ------------------------------------------------------------- 日序列
def test_daily_series_covers_seven_days(store):
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 23, 0, tzinfo=LOCAL)
    series = daily_series(store, CODE, days=7, now=now, unit_price=Decimal("0.50"), tz=LOCAL)
    assert len(series) == 7
    assert series[-1].is_today is True
    assert all(item.sufficient for item in series)
    assert series[0].spend == Decimal("2.00")
    assert series[0].kwh == Decimal("4.00")

    summary = summarize_days(series, Decimal("0.50"))
    assert summary["valid_days"] == 7
    assert summary["avg"] == Decimal("2.00")


def test_daily_series_marks_gap_as_missing(store):
    """当天只有两条相隔 12 小时的读数：断档，不能算成 0 消耗。"""
    day = date(2026, 12, 8)
    save(store, "10.00", datetime(2026, 12, 8, 0, 5, tzinfo=LOCAL))
    save(store, "9.00", datetime(2026, 12, 8, 12, 5, tzinfo=LOCAL))
    now = datetime(2026, 12, 9, 23, 0, tzinfo=LOCAL)
    series = daily_series(store, CODE, days=7, now=now, unit_price=Decimal("0.50"), tz=LOCAL)
    day_item = next(item for item in series if item.day == day)
    assert day_item.sufficient is False
    assert day_item.spend is None
    assert day_item.kwh is None


def test_today_short_window_not_used_for_average(store):
    """今天只过了 2 小时：可以展示，但不参与日均，避免把均值拉低。"""
    now = datetime(2026, 12, 9, 2, 5, tzinfo=LOCAL)
    save(store, "10.00", datetime(2026, 12, 9, 0, 5, tzinfo=LOCAL))
    save(store, "9.90", datetime(2026, 12, 9, 2, 5, tzinfo=LOCAL))
    series = daily_series(store, CODE, days=7, now=now, unit_price=Decimal("0.50"), tz=LOCAL)
    today = series[-1]
    assert today.is_today is True
    assert today.sufficient is True
    assert today.counts_for_average is False
    assert summarize_days(series)["valid_days"] == 0


def test_daily_series_without_room(store):
    assert daily_series(store, "", days=7, now=datetime.now(LOCAL)) == []


def test_timezone_of_falls_back():
    assert timezone_of({"stats": {"timezone": "Asia/Shanghai"}}) is not None
    assert timezone_of({"stats": {"timezone": "Not/AZone"}}) is not None


# ------------------------------------------------------------- 数据包
def test_digest_contains_all_sections(store):
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    item = reading("8.00", now)
    result = build_digest(CFG, store, item, now=now)

    assert result["change"]["status"] == "ok"
    assert result["change"]["previous"] is not None
    assert result["today"]["kwh"] == "4.00"
    assert result["avg"]["valid_days"] == 7
    assert result["avg"]["value_text"] == "2.00"
    assert result["runtime"]["hours"] is not None
    assert result["stale"] is False
    assert result["device_no"] == "METER-1"
    assert result["charts"], "有数据时应生成两张图"


def test_digest_without_history(store):
    now = datetime(2026, 12, 9, 12, 0, tzinfo=LOCAL)
    result = build_digest(CFG, store, reading("2.00", now), now=now)
    assert result["change"]["status"] == "no_history"
    assert result["avg"]["valid_days"] == 0
    assert result["today"] is None or result["today"]["sufficient"] is False


def test_digest_marks_stale_data(store):
    """相邻读数间隔 6 小时 > 3 小时阈值：不给预测值。"""
    save(store, "5.00", datetime(2026, 12, 9, 8, 0, tzinfo=LOCAL))
    now = datetime(2026, 12, 9, 14, 0, tzinfo=LOCAL)
    result = build_digest(CFG, store, reading("4.50", now), now=now)
    assert result["stale"] is True
    assert "数据已过期" in result["stale_reason"]
    assert result["runtime"]["hours"] is None
    assert "暂不预测" in result["runtime"]["text"]


def test_digest_survives_chart_failure(store, monkeypatch):
    """图表生成失败只记录原因，其余数据照常返回（需求 6.10）。"""
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)

    def boom(*args, **kwargs):
        raise RuntimeError("no display")

    monkeypatch.setattr(digest_mod, "build_charts", boom)
    result = build_digest(CFG, store, reading("8.00", now), now=now)
    assert result["charts"] == []
    assert "no display" in result["chart_error"]
    assert result["today"]["kwh"] == "4.00"


def test_digest_respects_charts_disabled(store):
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    cfg = {**CFG, "stats": {**CFG["stats"], "charts": {"enabled": False}}}
    result = build_digest(cfg, store, reading("8.00", now), now=now)
    assert result["charts"] == []
    assert result["chart_error"] is None


# ------------------------------------------------- 2026-12-09 端到端缺陷回归


def test_runtime_text_drops_useless_zero_days(store):
    """余额不足 1 天时不再输出「约 1.2 小时（0.0 天）」这种自相矛盾的文案。"""
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    result = build_digest(CFG, store, reading("0.20", now), now=now)
    text = result["runtime"]["text"]
    assert "0.0 天" not in text
    assert "不足 1 天" in text
    assert "小时" in text


def test_runtime_text_keeps_days_when_at_least_one_day(store):
    """余额够用超过 1 天时仍要给出天数，便于直观判断。"""
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    result = build_digest(CFG, store, reading("40.00", now), now=now)
    text = result["runtime"]["text"]
    assert "天）" in text
    assert "不足 1 天" not in text


def test_device_no_falls_back_to_config(store):
    """快路径下读数没有 device_id，必须回落到配置 room.device_id。

    生产配置填了 room.id + room.type，余额查询跳过 overview 列表接口，
    而 deviceId 只在那个接口里返回——不回落到配置，邮件「电表」永远是「-」。
    """
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    bare = BalanceReading(
        amount=Decimal("8.00"),
        room=Room(room_code=CODE, name="1-101"),  # 无 device_id
        fetched_at=now,
        unit_price=Decimal("0.50"),
    )
    cfg = {**CFG, "room": {"device_id": "METER-FROM-CFG"}}
    assert build_digest(cfg, store, bare, now=now)["device_no"] == "METER-FROM-CFG"


def test_device_no_prefers_reading_over_config(store):
    """读数自带 device_id 时以读数为准，配置只做兜底。"""
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    cfg = {**CFG, "room": {"device_id": "METER-FROM-CFG"}}
    assert build_digest(cfg, store, reading("8.00", now), now=now)["device_no"] == "METER-1"


def test_device_no_dash_when_nowhere(store):
    """两边都没有才显示「-」，不编造编号。"""
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    bare = BalanceReading(
        amount=Decimal("8.00"), room=Room(room_code=CODE, name="1-101"),
        fetched_at=now, unit_price=Decimal("0.50"),
    )
    assert build_digest(CFG, store, bare, now=now)["device_no"] == "-"


# ------------------------------------------------- 2026-12-09 端到端缺陷回归


def test_runtime_text_drops_useless_zero_days(store):
    """余额不足 1 天时不再输出「约 1.2 小时（0.0 天）」这种自相矛盾的文案。"""
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    result = build_digest(CFG, store, reading("0.20", now), now=now)
    text = result["runtime"]["text"]
    assert "0.0 天" not in text
    assert "不足 1 天" in text
    assert "小时" in text


def test_runtime_text_keeps_days_when_at_least_one_day(store):
    """余额够用超过 1 天时仍要给出天数，便于直观判断。"""
    for offset in range(7):
        seed_day(store, date(2026, 12, 3) + timedelta(days=offset), 10.0, 8.0)
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    result = build_digest(CFG, store, reading("40.00", now), now=now)
    text = result["runtime"]["text"]
    assert "天）" in text
    assert "不足 1 天" not in text


def test_device_no_falls_back_to_config(store):
    """快路径下读数没有 device_id，必须回落到配置 room.device_id。

    生产配置填了 room.id + room.type，余额查询跳过 overview 列表接口，
    而 deviceId 只在那个接口里返回——不回落到配置，邮件「电表」永远是「-」。
    """
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    bare = BalanceReading(
        amount=Decimal("8.00"),
        room=Room(room_code=CODE, name="1-101"),  # 无 device_id
        fetched_at=now,
        unit_price=Decimal("0.50"),
    )
    cfg = {**CFG, "room": {"device_id": "METER-FROM-CFG"}}
    assert build_digest(cfg, store, bare, now=now)["device_no"] == "METER-FROM-CFG"


def test_device_no_prefers_reading_over_config(store):
    """读数自带 device_id 时以读数为准，配置只做兜底。"""
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    cfg = {**CFG, "room": {"device_id": "METER-FROM-CFG"}}
    assert build_digest(cfg, store, reading("8.00", now), now=now)["device_no"] == "METER-1"


def test_device_no_dash_when_nowhere(store):
    """两边都没有才显示「-」，不编造编号。"""
    now = datetime(2026, 12, 9, 22, 5, tzinfo=LOCAL)
    bare = BalanceReading(
        amount=Decimal("8.00"), room=Room(room_code=CODE, name="1-101"),
        fetched_at=now, unit_price=Decimal("0.50"),
    )
    assert build_digest(CFG, store, bare, now=now)["device_no"] == "-"
