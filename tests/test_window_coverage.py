"""「最近 N 分钟」窗口覆盖率与采样间隔自适应的回归测试。

对应线上问题：30 分钟轮询 + 固定 60 分钟窗口 + 75% 覆盖率门槛，
首尾读数跨度最多 0.5 小时，永远达不到 0.75 小时，
于是每一封 3 元高频提醒都显示「数据不足（实际覆盖 0.0 小时）」。

这里锁死三件事：
    * 采样间隔大于窗口比例要求时，用 ``min_span_hours`` 降门槛；
    * 实测采样间隔用下四分位，不被断档污染；
    * 窗口内只有 1 条读数时，文案必须说清「读数不足 / 采集断档」，不能报 0.0 小时。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.models import BalanceReading, Room
from dezhi.notify import _usage_text, render_repeat
from dezhi.store import ReadingStore
from dezhi.summary import repeat_context, sample_interval_minutes, window

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 9, 13, 8, 58, tzinfo=LOCAL)


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "coverage.db")


def save(store: ReadingStore, amount, when: datetime) -> None:
    store.save(BalanceReading(
        amount=Decimal(str(amount)),
        room=Room(room_code=CODE, name="YOUR_ROOM_NAME"),
        fetched_at=when,
    ))


def reading(amount, when: datetime) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)),
        unit_price=Decimal("0.55"),
        room=Room(room_code=CODE, name="YOUR_ROOM_NAME"),
        fetched_at=when,
    )


def repeat_cfg(low_interval: int = 30) -> dict:
    return {
        "alert": {"repeat": {"threshold": 3.0, "interval_minutes": 30}},
        "watch": {"interval_minutes": 60, "low_interval_minutes": low_interval},
    }


# ------------------------------------------------------------ 判定口径
def test_half_hour_polling_window_is_sufficient(store):
    """30 分钟轮询 + 60 分钟窗口：跨度 0.5h，旧口径判不足，新口径应判充分。"""
    save(store, "2.13", NOW - timedelta(minutes=30))
    save(store, "2.03", NOW)

    strict = window(store, CODE, NOW - timedelta(hours=1), NOW)
    assert strict.coverage_hours == pytest.approx(0.5, abs=0.01)
    assert strict.sufficient is False, "75% 门槛下 0.5h < 0.75h，应判不足"

    relaxed = window(
        store, CODE, NOW - timedelta(hours=1), NOW, min_span_hours=0.5,
    )
    assert relaxed.sufficient is True
    assert relaxed.samples == 2
    assert relaxed.required_hours == pytest.approx(0.5, abs=0.01)


def test_window_requires_two_samples(store):
    """只有 1 条读数时即便放宽门槛也不能判充分。"""
    save(store, "2.03", NOW)
    usage = window(
        store, CODE, NOW - timedelta(hours=1), NOW, min_span_hours=0.5,
    )
    assert usage.samples == 1
    assert usage.spend is None
    assert usage.sufficient is False


def test_window_reports_previous_reading_gap(store):
    """窗口内只有 1 条读数时，要能说清上一条读数离现在多久。"""
    save(store, "2.13", NOW - timedelta(hours=2, minutes=30))
    save(store, "2.03", NOW)

    usage = window(store, CODE, NOW - timedelta(hours=1), NOW)
    assert usage.samples == 1
    assert usage.prev_gap_minutes == pytest.approx(150.0, abs=1.0)


def test_window_usage_reports_max_gap(store):
    """窗口内部断档要能被 max_gap_minutes 识别。"""
    save(store, "3.00", NOW - timedelta(minutes=55))
    save(store, "2.90", NOW - timedelta(minutes=5))
    save(store, "2.03", NOW)

    raw = store.window_usage(CODE, NOW - timedelta(hours=1), NOW)
    assert raw["samples"] == 3
    assert raw["max_gap_minutes"] == pytest.approx(50.0, abs=0.5)


# ------------------------------------------------------------ 采样间隔
def test_sample_interval_ignores_outage_gaps(store):
    """断档只制造大间隔，下四分位必须还原真实轮询节奏。"""
    for minutes in (0, 30, 60, 90, 120, 150, 180, 210):
        save(store, "3.00", NOW - timedelta(minutes=minutes))
    # 一次 3 小时断档
    save(store, "2.90", NOW - timedelta(minutes=390))
    save(store, "2.80", NOW - timedelta(minutes=420))

    interval = sample_interval_minutes(store, CODE, now=NOW)
    assert interval == pytest.approx(30.0, abs=1.0)


def test_sample_interval_falls_back_to_default(store):
    save(store, "2.03", NOW)
    assert sample_interval_minutes(store, CODE, now=NOW, default=30.0) == 30.0


# ------------------------------------------------------------ repeat 上下文
def test_repeat_context_window_adapts_to_polling(store):
    """窗口 = max(60, 2 × 实测间隔)，并按一个采样周期判定充分性。"""
    for minutes in (0, 30, 60, 90, 120):
        save(store, "2.60", NOW - timedelta(minutes=minutes))
    save(store, "2.03", NOW)

    ctx = repeat_context(store, reading("2.03", NOW), now=NOW, cfg=repeat_cfg())
    usage = ctx["usage"]
    assert usage["window_minutes"] == pytest.approx(65.0, abs=1.0)
    assert usage["sufficient"] is True
    assert usage["spend_text"] == "0.57"


def test_repeat_context_marks_outage(store):
    """断档 2.5 小时：窗口内仅 1 条读数，必须判不足并给出断档证据。

    先铺一段 30 分钟节奏的历史，让实测间隔不被断档本身带偏
    （只有 2 条读数时无法区分「轮询就是 2.5 小时」和「断档 2.5 小时」）。
    """
    for minutes in (300, 270, 240, 210, 180, 150):
        save(store, "2.60", NOW - timedelta(minutes=minutes))
    save(store, "2.03", NOW)

    ctx = repeat_context(store, reading("2.03", NOW), now=NOW, cfg=repeat_cfg())
    usage = ctx["usage"]
    assert usage["window_minutes"] == pytest.approx(65.0, abs=1.0)
    assert usage["samples"] == 1
    assert usage["sufficient"] is False
    assert usage["prev_gap_minutes"] == pytest.approx(150.0, abs=1.0)


# ------------------------------------------------------------ 邮件文案
def test_usage_text_reports_single_sample_not_zero_coverage():
    text = _usage_text({
        "spend_text": None, "samples": 1, "coverage_hours": 0.0,
        "window_hours": 1.0, "prev_gap_minutes": 150.0, "sufficient": False,
    })
    assert "读数不足" in text
    assert "2.5 小时前" in text
    assert "0.0 小时" not in text, "不能再把读数不足说成覆盖 0 小时"


def test_usage_text_reports_partial_coverage():
    text = _usage_text({
        "spend_text": "0.30", "kwh_text": "0.55", "samples": 2,
        "coverage_hours": 0.5, "window_hours": 1.0, "sufficient": False,
    })
    assert "0.30 元 / 0.55 kWh" in text
    assert "仅覆盖 0.5 小时" in text
    assert "目标 1.0 小时" in text


def test_render_repeat_labels_actual_window(store):
    """邮件行键必须跟随实际窗口长度，不能写死「最近 60 分钟」。"""
    save(store, "2.13", NOW - timedelta(minutes=60))
    save(store, "2.03", NOW)
    ctx = repeat_context(store, reading("2.03", NOW), now=NOW, cfg=repeat_cfg())
    ctx["usage"]["window_minutes"] = 120.0

    _, body, _ = render_repeat(reading("2.03", NOW), repeat_cfg(), **ctx)
    assert "最近 120 分钟" in body
    assert "最近 60 分钟" not in body
