"""日报 / 周报统计口径与调度测试。

覆盖：
    * window_usage 只累加余额下降，充值不产生负消费；
    * 75% 覆盖率门槛与“数据不足”分支；
    * 日报 24h / 前 24h / 近 7 天日均；
    * 周报滚动 7 天 vs 前 7 天、每日平均；
    * 22:00 当日去重、周日 ISO 周去重与下一次唤醒时刻；
    * 三种邮件正文包含必需字段。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import re

import pytest

from dezhi.models import BalanceReading, Room
from dezhi.notify import render_daily_summary, render_repeat, render_weekly_summary
from dezhi.store import ReadingStore
from dezhi.summary import (
    build_daily_summary,
    build_weekly_summary,
    claim_summary,
    daily_due,
    estimate_runtime,
    format_runtime,
    mark_sent,
    next_summary_wake,
    release_summary,
    repeat_context,
    runtime_daily_average,
    runtime_window,
    weekly_due,
    window,
)

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 8, 22, 0, tzinfo=LOCAL)
NOW_W = datetime(2026, 12, 15, 22, 0, tzinfo=LOCAL)
SUNDAY = datetime(2026, 12, 13, 22, 0, tzinfo=LOCAL)


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "summary.db")


def save(store: ReadingStore, amount, when: datetime) -> None:
    store.save(BalanceReading(
        amount=Decimal(str(amount)),
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=when,
    ))


def reading(amount, when: datetime, price: str | None = "0.55") -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)),
        unit_price=Decimal(price) if price else None,
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=when,
    )


def summary_cfg(
    *,
    daily: bool = True,
    daily_at: str = "22:00",
    weekly: bool = True,
    weekday: int = 6,
    weekly_at: str = "22:00",
) -> dict:
    return {
        "stats": {
            "daily_summary": {"enabled": daily, "at": daily_at},
            "weekly_summary": {
                "enabled": weekly,
                "weekday": weekday,
                "at": weekly_at,
            },
        }
    }


# ------------------------------------------------------------ window_usage
def test_window_usage_sums_drops(store):
    save(store, "10.00", datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL))
    save(store, "9.70", datetime(2026, 12, 8, 10, 30, tzinfo=LOCAL))
    save(store, "9.50", datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL))

    result = store.window_usage(
        CODE,
        datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL),
        datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL),
    )

    assert result["spend"] == Decimal("0.50")
    assert result["samples"] == 3
    assert result["coverage_hours"] == 1.0


def test_window_usage_ignores_recharge(store):
    save(store, "10.00", datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL))
    save(store, "20.00", datetime(2026, 12, 8, 10, 30, tzinfo=LOCAL))
    save(store, "19.60", datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL))

    result = store.window_usage(
        CODE,
        datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL),
        datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL),
    )

    assert result["spend"] == Decimal("0.40"), "充值上升不能被算成负消费"


def test_window_usage_needs_two_samples(store):
    save(store, "10.00", datetime(2026, 12, 8, 10, 30, tzinfo=LOCAL))

    result = store.window_usage(
        CODE,
        datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL),
        datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL),
    )

    assert result["spend"] is None
    assert result["samples"] == 1
    assert result["coverage_hours"] == 0.0


def test_window_usage_rejects_bad_range(store):
    with pytest.raises(ValueError):
        store.window_usage(CODE, NOW, NOW - timedelta(hours=1))


def test_window_marks_sufficient_only_above_ratio(store):
    start = datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL)
    end = datetime(2026, 12, 8, 11, 0, tzinfo=LOCAL)
    save(store, "10.00", start)
    save(store, "9.50", end)

    enough = window(store, CODE, start, end)
    assert enough.sufficient is True
    assert enough.as_dict(Decimal("0.55"))["kwh_text"] == "0.91"

    save(store, "10.00", start + timedelta(minutes=30))
    sparse = window(
        store,
        CODE,
        start - timedelta(hours=3),
        end,
    )
    assert sparse.sufficient is False, "覆盖不足 75% 时不能当作完整窗口"


# ------------------------------------------------------------------ 日报
def save_series(store, points):
    for (start, first), (end, last) in zip(points, points[1:]):
        first, last = Decimal(first), Decimal(last)
        hours = (end - start) // timedelta(hours=1)
        for i in range(hours):
            save(store, first + (last - first) * i / hours, start + timedelta(hours=i))
    save(store, points[-1][1], points[-1][0])


def seed_daily(store: ReadingStore) -> None:
    save_series(store, [
        (NOW - timedelta(days=7), "60.00"),
        (NOW - timedelta(days=2), "50.00"),
        (NOW - timedelta(days=1), "40.00"),
        (NOW - timedelta(hours=1), "39.00"),
        (NOW, "38.80"),
    ])


def test_daily_summary_complete(store):
    seed_daily(store)
    report = build_daily_summary(store, reading("38.80", NOW), now=NOW)

    assert report["usage"]["sufficient"] is True
    assert report["usage"]["spend_text"] == "1.20"
    assert report["usage"]["kwh_text"] == "2.18"
    assert report["prev_usage"]["spend_text"] == "10.00"
    assert report["delta_prev_text"] == "-8.80"
    assert report["delta_prev_pct"] == -88.0
    assert report["avg7_text"] == "3.03"
    assert report["avg7_kwh_text"] == "5.51"
    assert report["delta_avg7_text"] == "-1.83"
    assert report["delta_avg7_pct"] == -60.4
    assert report["days_left"] == 12.8
    assert report["hours_left"] == 307.5
    assert report["runtime_text"] == "307.5 小时（12.8 天）"


def test_daily_summary_marks_insufficient_data(store):
    save(store, "10.00", NOW - timedelta(hours=1))
    save(store, "9.70", NOW)

    report = build_daily_summary(store, reading("9.70", NOW), now=NOW)

    assert report["usage"]["sufficient"] is False
    assert report["usage"]["spend_text"] == "0.30"
    assert report["prev_usage"]["spend_text"] is None
    assert report["delta_prev_text"] is None
    assert report["avg7"] is None
    assert report["days_left"] is None
    assert report["runtime_text"] == "-"


def test_daily_summary_exhausted_balance(store):
    report = build_daily_summary(store, reading("0", NOW), now=NOW)

    assert report["days_left"] == 0.0
    assert report["hours_left"] == 0.0
    assert "余额已耗尽" in report["runtime_text"]


# ------------------------------------------------------------------ 周报
def test_weekly_summary_compares_previous_week(store):
    save_series(store, [(NOW_W - timedelta(days=14), "100"),
                        (NOW_W - timedelta(days=7), "80"), (NOW_W, "70")])

    report = build_weekly_summary(store, reading("70.00", NOW_W), now=NOW_W)

    assert report["usage"]["spend_text"] == "10.00"
    assert report["prev_usage"]["spend_text"] == "20.00"
    assert report["delta_text"] == "-10.00"
    assert report["delta_pct"] == -50.0
    assert report["daily_avg_text"] == "1.43"
    assert report["daily_avg_kwh_text"] == "2.60"
    assert report["days_left"] == 49.0
    assert report["period"] == {"start": "2026-12-08", "end": "2026-12-15"}


def test_weekly_summary_handles_recharge(store):
    save(store, "10.00", datetime(2026, 12, 8, 22, 0, tzinfo=LOCAL))
    save(store, "100.00", datetime(2026, 12, 9, 22, 0, tzinfo=LOCAL))
    save(store, "95.00", NOW_W)

    report = build_weekly_summary(store, reading("95.00", NOW_W), now=NOW_W)

    assert report["usage"]["spend_text"] is None
    assert report["usage"]["visible_drop"] == "5.00"
    assert not report["usage"]["sufficient"]
    assert report["prev_usage"]["spend_text"] is None
    assert report["delta_text"] is None


# ------------------------------------------------------------------ 调度
def test_daily_due_deduped_per_day(store):
    """日报按天去重：到点发一次后，当天后续轮询一律不再 due。"""
    cfg = summary_cfg()
    before = datetime(2026, 12, 8, 21, 59, tzinfo=LOCAL)
    assert daily_due(cfg, before, store) is False
    assert daily_due(cfg, NOW, store) is True

    mark_sent("daily", store, NOW)
    assert daily_due(cfg, NOW, store) is False
    assert daily_due(cfg, NOW + timedelta(minutes=1), store) is False
    assert daily_due(cfg, NOW + timedelta(hours=1), store) is False
    assert daily_due(cfg, NOW + timedelta(days=1), store) is True


def test_daily_due_disabled(store):
    assert daily_due(summary_cfg(daily=False), NOW, store) is False


def test_weekly_due_only_on_sunday_deduped(store):
    """周报按 ISO 周去重：周日到点发一次后，本周后续轮询不再 due。"""
    cfg = summary_cfg()
    assert weekly_due(cfg, SUNDAY - timedelta(minutes=1), store) is False
    assert weekly_due(cfg, SUNDAY, store) is True
    assert weekly_due(cfg, SUNDAY + timedelta(days=1), store) is False

    mark_sent("weekly", store, SUNDAY)
    assert weekly_due(cfg, SUNDAY, store) is False
    assert weekly_due(cfg, SUNDAY + timedelta(hours=1), store) is False
    assert weekly_due(cfg, SUNDAY + timedelta(days=7), store) is True


def test_claim_summary_is_atomic(store):
    """并发场景：同一周期只有一个调用方抢到发送权。"""
    assert claim_summary("daily", store, NOW) is True
    assert claim_summary("daily", store, NOW) is False
    assert claim_summary("daily", store, NOW + timedelta(minutes=1)) is False
    # 跨天重新可抢
    assert claim_summary("daily", store, NOW + timedelta(days=1)) is True


def test_claim_summary_two_stores_share_db(tmp_path):
    """两个 store 指向同一个库（两个容器挂同一个卷）时仍只放行一个。"""
    db = tmp_path / "shared.db"
    a, b = ReadingStore(db), ReadingStore(db)
    assert claim_summary("daily", a, NOW) is True
    assert claim_summary("daily", b, NOW) is False


def test_release_summary_allows_retry(store):
    """发送失败释放占位后，下一轮必须能重新抢到，否则当天日报被吞。"""
    assert claim_summary("daily", store, NOW) is True
    assert release_summary("daily", store, NOW) is True
    assert claim_summary("daily", store, NOW) is True


@pytest.mark.parametrize(("kind", "now", "step"), [
    ("daily", NOW, timedelta(days=1)),
    ("weekly", SUNDAY, timedelta(days=7)),
])
def test_summary_claims_and_releases_are_period_specific(store, kind, now, step):
    later = now + step
    assert claim_summary(kind, store, now) is True
    assert claim_summary(kind, store, later) is True
    assert claim_summary(kind, store, now) is False
    assert release_summary(kind, store, later) is True
    assert claim_summary(kind, store, now) is False
    assert claim_summary(kind, store, later) is True


@pytest.mark.parametrize(("kind", "due", "now", "key", "value", "step"), [
    ("daily", daily_due, NOW, "daily_summary_date", "2026-12-08", timedelta(days=1)),
    ("weekly", weekly_due, SUNDAY, "weekly_summary_week", "2026-W50", timedelta(days=7)),
])
def test_summary_respects_legacy_marker(store, kind, due, now, key, value, step):
    store.meta_set(key, value, now=now)
    assert due(summary_cfg(), now, store) is False
    assert claim_summary(kind, store, now) is False
    assert release_summary(kind, store, now) is False
    assert due(summary_cfg(), now + step, store) is True
    assert claim_summary(kind, store, now + step) is True


def test_next_summary_wake_prefers_earliest():
    cfg = summary_cfg()
    sunday_21 = datetime(2026, 12, 13, 21, 0, tzinfo=LOCAL)
    assert next_summary_wake(cfg, sunday_21) == SUNDAY

    sunday_23 = datetime(2026, 12, 13, 23, 0, tzinfo=LOCAL)
    assert next_summary_wake(cfg, sunday_23) == datetime(
        2026, 12, 14, 22, 0, tzinfo=LOCAL
    ), "日报次日 22:00 早于下个周日"

    assert next_summary_wake(summary_cfg(daily=False), sunday_23) == datetime(
        2026, 12, 20, 22, 0, tzinfo=LOCAL
    )
    assert next_summary_wake(summary_cfg(daily=False, weekly=False), sunday_23) is None


# ------------------------------------------------------------ 可用时间
def test_estimate_runtime():
    assert estimate_runtime(Decimal("38.80"), Decimal("3.03")) == (12.8, 307.3)
    assert estimate_runtime(Decimal("0"), Decimal("3.03")) == (0.0, 0.0)
    assert estimate_runtime(Decimal("10"), Decimal("0")) == (None, None)
    assert estimate_runtime(None, Decimal("1")) == (None, None)


def test_format_runtime_units_and_boundaries():
    assert format_runtime(Decimal("38.80"), 12.8, 307.3) == "307.3 小时（12.8 天）"
    assert format_runtime(Decimal("0"), 0.0, 0.0) == "0 小时（0 天，余额已耗尽）"
    assert format_runtime(Decimal("-1"), 0.0, 0.0) == "0 小时（0 天，余额已耗尽）"
    assert format_runtime(Decimal("1"), None, None) == "-"
    # 余额 >0 但不足 0.1 小时，不能显示成已耗尽
    assert format_runtime(Decimal("0.01"), 0.0, 0.0) == "不足 0.1 小时（0.0 天）"


# ------------------------------------------------------------ 邮件渲染
@pytest.mark.parametrize("build,render", [
    (build_daily_summary, render_daily_summary),
    (build_weekly_summary, render_weekly_summary),
])
def test_short_window_mail_keeps_days_and_basis(store, build, render):
    for i in range(25):
        save(store, (Decimal("12.21") + Decimal("3.11") * i / 24).quantize(Decimal(".01")),
             NOW - timedelta(hours=i))
    report = build(store, reading("12.21", NOW), now=NOW)
    assert report["runtime_basis"]["reason"] == "SHORT_WINDOW"
    _, body, html = render(report)
    assert "94.2 小时（3.9 天）" in body
    visible = re.sub(r"<[^>]+>", "", html).replace("&nbsp;", " ")
    for text in (body, visible):
        for part in ("94.2 小时", "3.9 天", "按近 24 小时估算", "126 小时"):
            assert part in text


def test_render_daily_summary_contains_fields(store):
    seed_daily(store)
    report = build_daily_summary(store, reading("38.80", NOW), now=NOW)

    subject, body, html = render_daily_summary(report)

    assert "每日用电报告" in subject
    assert "最近 24 小时" in body
    assert "较前 24 小时：-8.80 元（-88.0%）" in body
    assert "近 7 天日均" not in body
    assert "较近 7 天日均" not in body
    assert "307.5 小时（12.8 天）" in body
    assert "<table" in html


def test_render_weekly_summary_contains_fields(store):
    save_series(store, [(NOW_W - timedelta(days=14), "100"),
                        (NOW_W - timedelta(days=7), "80"), (NOW_W, "70")])
    report = build_weekly_summary(store, reading("70.00", NOW_W), now=NOW_W)

    subject, body, html = render_weekly_summary(report)

    assert "每周用电分析" in subject
    assert "环比：-10.00 元（-50.0%）" in body
    assert "每日平均：1.43 元/天（2.60 kWh/天）" in body
    assert "<table" in html


def test_render_repeat_contains_usage_and_runtime(store):
    cfg = {"alert": {"repeat": {"threshold": 3.0, "interval_minutes": 30}}}
    context = {
        "usage": {
            "spend_text": "0.30",
            "kwh_text": "0.55",
            "sufficient": True,
            "coverage_hours": 1.0,
        },
        "avg7": {"avg7_text": "5.76", "avg7_kwh_text": "10.47"},
        "days_left": 1.7,
        "hours_left": 40.4,
    }

    subject, body, html = render_repeat(reading("2.50", NOW), cfg, **context)

    assert "2.50" in subject
    assert "最近 60 分钟：0.30 元 / 0.55 kWh" in body
    assert "预计可用：40.4 小时（1.7 天）" in body
    # 已按需求移除「近 7 天日均」与「提醒频率」两行
    assert "近 7 天日均" not in body
    assert "提醒频率" not in body
    assert "每 30 分钟" not in body
    assert "<table" in html


def test_repeat_context(store):
    save_series(store, [
        (NOW - timedelta(days=7), "50.00"),
        (NOW - timedelta(hours=2), "10.00"),
        (NOW - timedelta(hours=1), "10.00"),
        (NOW, "9.70"),
    ])

    context = repeat_context(store, reading("9.70", NOW), now=NOW)

    # 125 分钟窗口包括左边界之前一段的最后 5 分钟，0.30 + 40 / 166 / 12。
    assert Decimal(context["usage"]["spend"]) == pytest.approx(Decimal("0.30") + Decimal(40) / 166 / 12)
    assert context["avg7"]["avg7_text"] == "5.76"
    assert context["avg7"]["avg7_kwh_text"] == "10.47"
    assert context["days_left"] == 1.7
    assert context["hours_left"] == 40.4


# ------------------------------------------------------------------ docs/14 P1-2
def test_avg_per_day_uses_coverage(store):
    """P1-2：÷ 固定 7 的覆盖率偏差。

    7 天窗口内只有 126 小时覆盖（正好卡在 75% 门槛），真实日均 4.00 元/天：
    spend = 21.00 元，覆盖 126h = 5.25 天。
    修复前：`_avg_per_day` 固定 ÷7 → 实测 avg7=3.00（−25%），可用时长被高估 33.3%。
    修复后：除以 coverage_hours/24 = 5.25 天 → avg7 应等于 4.00 ± 0.05。
    """
    save_series(store, [(NOW - timedelta(hours=126), "100"), (NOW, "79")])
    usage = runtime_window(store, CODE, 7, NOW)
    assert usage.sufficient is True
    assert usage.coverage_hours == pytest.approx(126.0, abs=0.01)
    assert float(usage.spend) == pytest.approx(21.00, abs=0.01)

    avg = runtime_daily_average(usage)
    assert avg is not None
    assert float(avg) == pytest.approx(4.00, abs=0.05)


def test_runtime_ignores_outage_and_recharge_intervals(store):
    # 130h 的近期覆盖中含 1h 的充值；更早的 8h 断档两侧有 5 元下降。
    start = NOW - timedelta(hours=130)
    save(store, "18", start - timedelta(hours=8))
    save(store, "13", start)
    save_series(store, [
        (start, "13"),
        (start + timedelta(hours=60), "7"),
        (start + timedelta(hours=61), "17"),
        (NOW, "10.10"),
    ])
    usage = runtime_window(store, CODE, 7, NOW)
    assert usage.coverage_hours == 129
    assert usage.spend == Decimal("12.90")
    assert runtime_daily_average(usage) == Decimal("2.40")
    assert build_weekly_summary(store, reading("10.10", NOW))["hours_left"] == 101


def test_runtime_withholds_forecast_for_two_samples_across_outage(store):
    save(store, "33", NOW - timedelta(hours=126))
    save(store, "12", NOW)
    report = build_daily_summary(store, reading("12", NOW))
    assert report["hours_left"] is None
    assert report["runtime_text"] == "数据过期，暂不预测"
    context = repeat_context(store, reading("12", NOW))
    assert context["hours_left"] is None and context["runtime"] is None


def test_runtime_preserves_positive_daily_rate_below_one_cent(store):
    save_series(store, [
        (NOW - timedelta(days=7), "0.02"), (NOW - timedelta(hours=1), "0.02"), (NOW, "0.01"),
    ])
    report = build_daily_summary(store, reading("0.01", NOW))
    assert report["avg7_text"] == "不足0.01"
    assert report["hours_left"] == 168.0


def test_daily_summary_at_midnight_has_empty_today_window(store):
    """恰好 00:00:00 时「今日」窗口长度为 0，不能抛 ValueError（1.6.0 新增字段的边界）。"""
    midnight = datetime(2026, 12, 8, 0, 0, tzinfo=LOCAL)
    save(store, "50.00", midnight - timedelta(hours=1))
    save(store, "49.90", midnight)

    report = build_daily_summary(store, reading("49.90", midnight), now=midnight)

    assert report["today"]["samples"] == 0
    assert report["today"]["spend_text"] is None
    assert report["today_start"] == midnight.isoformat(timespec="seconds")
