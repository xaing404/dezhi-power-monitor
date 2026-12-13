"""统计口径测试（v1.1.0 AC-4 / AC-5 / AC-7）。

三个指标的数据来源不同，这里把口径钉死：
    * 今日已花费 = todayElectricUsed × 电价
    * 最近一小时 = (上条余额 − 当前余额) / 实际间隔小时数
    * 每日趋势   = deviceElectricTrending(MONTH) 的 electricGraph / feeGraph

重点覆盖 min/max gap 边界：间隔太短是噪声、太长是错过巡检，都不得猜。
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.config import DEFAULTS
from dezhi.models import BalanceReading, Room
from dezhi.stats import (
    HourlyRate,
    build_report,
    fetch_trend,
    fetch_unit_price,
    hourly_rate,
)
from dezhi.store import ReadingStore

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=LOCAL)


class FakeClient:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls: list[str] = []

    def get(self, path, params=None, **kwargs):
        self.calls.append(path)
        value = self.mapping[path]
        if isinstance(value, Exception):
            raise value
        return value


def make_cfg() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["room"].update({"code": CODE, "id": "1000000000000000001", "type": "PROPERTY"})
    return cfg


def reading(amount, when: datetime) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)),
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=when,
    )


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "stats.db")


def save(store: ReadingStore, amount, when: datetime) -> None:
    store.save(reading(amount, when))


# --------------------------------------------------------------- 今日已花费
def test_today_spend_multiplies_kwh_by_price():
    item = BalanceReading(
        amount=Decimal("7.53"),
        today_kwh=Decimal("3.86"),
        unit_price=Decimal("0.55"),
        fetched_at=NOW,
    )
    assert item.today_spend == Decimal("2.12")


def test_today_spend_none_without_price():
    item = BalanceReading(amount=Decimal("7.53"), today_kwh=Decimal("3.86"), fetched_at=NOW)
    assert item.today_spend is None


def test_today_spend_none_without_kwh():
    item = BalanceReading(amount=Decimal("7.53"), unit_price=Decimal("0.55"), fetched_at=NOW)
    assert item.today_spend is None


# ------------------------------------------------------------- 最近一小时
def test_hourly_rate_uses_actual_gap(store):
    save(store, "9.50", NOW - timedelta(hours=1))
    save(store, "9.00", NOW)

    rate = hourly_rate(store, CODE, min_gap_minutes=20, max_gap_minutes=90)

    assert rate.status == "ok"
    assert rate.usable is True
    assert rate.rate == Decimal("0.50")
    assert rate.delta == Decimal("0.50")
    assert rate.gap_minutes == pytest.approx(60.0)


def test_hourly_rate_converts_short_window_to_hourly(store):
    """30 分钟花了 0.25 元，应换算成 0.50 元/小时，不能直接拿 0.25 比阈值。"""
    save(store, "9.25", NOW - timedelta(minutes=30))
    save(store, "9.00", NOW)

    rate = hourly_rate(store, CODE, min_gap_minutes=20, max_gap_minutes=90)

    assert rate.status == "ok"
    assert rate.rate == Decimal("0.50")


def test_hourly_rate_accepts_min_gap_boundary(store):
    save(store, "9.25", NOW - timedelta(minutes=20))
    save(store, "9.00", NOW)

    rate = hourly_rate(store, CODE, min_gap_minutes=20, max_gap_minutes=90)
    assert rate.status == "ok", "恰好 20 分钟应视为可用"


def test_hourly_rate_accepts_max_gap_boundary(store):
    save(store, "9.90", NOW - timedelta(minutes=90))
    save(store, "9.00", NOW)

    rate = hourly_rate(store, CODE, min_gap_minutes=20, max_gap_minutes=90)
    assert rate.status == "ok", "恰好 90 分钟应视为可用"


def test_hourly_rate_too_close_is_unusable(store):
    save(store, "9.10", NOW - timedelta(minutes=10))
    save(store, "9.00", NOW)

    rate = hourly_rate(store, CODE, min_gap_minutes=20, max_gap_minutes=90)
    assert rate.status == "too_close"
    assert rate.rate is None
    assert rate.usable is False


def test_hourly_rate_uses_nearest_eligible_point_at_fast_cadence(store):
    for minutes, amount in [(30, "0.60"), (20, "0.45"), (10, "0.31"), (0, "0.25")]:
        save(store, amount, NOW - timedelta(minutes=minutes))
    rate = hourly_rate(store, CODE)
    assert rate.status == "ok"
    assert rate.gap_minutes == 20
    assert rate.rate == Decimal("0.60")


@pytest.mark.parametrize("middle_amount, middle_status, expected", [
    ("0.48", "ok", "recharge"),
    ("0.30", "offline", "insufficient_data"),
])
def test_hourly_rate_does_not_bridge_recharge_or_invalid_points(store, middle_amount, middle_status, expected):
    save(store, "0.40", NOW - timedelta(minutes=20))
    middle = reading(middle_amount, NOW - timedelta(minutes=10))
    middle.status = middle_status
    store.save(middle)
    save(store, "0.25", NOW)
    assert hourly_rate(store, CODE).status == expected


def test_hourly_rate_stale_is_unusable(store):
    save(store, "9.50", NOW - timedelta(minutes=120))
    save(store, "9.00", NOW)

    rate = hourly_rate(store, CODE, min_gap_minutes=20, max_gap_minutes=90)
    assert rate.status == "stale"
    assert rate.rate is None


def test_hourly_rate_recharge_not_treated_as_negative_burn(store):
    save(store, "9.00", NOW - timedelta(hours=1))
    save(store, "9.50", NOW)

    rate = hourly_rate(store, CODE)
    assert rate.status == "recharge"
    assert rate.rate is None
    assert rate.delta == Decimal("-0.50")


def test_hourly_rate_insufficient_data(store):
    assert hourly_rate(store, CODE).status == "insufficient_data"

    save(store, "9.00", NOW)
    assert hourly_rate(store, CODE).status == "insufficient_data"


# ------------------------------------------------------------------- 电价
def test_unit_price_cached_within_ttl(store):
    client = FakeClient({DEFAULTS["endpoints"]["unit_price"]: 0.55})
    cfg = make_cfg()

    first = fetch_unit_price(client, cfg, store, now=NOW)
    second = fetch_unit_price(client, cfg, store, now=NOW + timedelta(hours=23))

    assert first == second == Decimal("0.55")
    assert len(client.calls) == 1, "24h 内应命中 meta 缓存"

    fixed_cfg = make_cfg()
    fixed_cfg["stats"]["unit_price"] = "0.5500"
    fixed_client = FakeClient({})
    fixed = fetch_unit_price(fixed_client, fixed_cfg, store, now=NOW)
    assert fixed == Decimal("0.5500")
    assert str(fixed) == "0.5500", "固定电价统一保留 4 位小数"
    assert fixed_client.calls == [], "固定电价不应再请求电价接口"


def test_unit_price_refetched_after_ttl(store):
    client = FakeClient({DEFAULTS["endpoints"]["unit_price"]: 0.55})
    cfg = make_cfg()

    fetch_unit_price(client, cfg, store, now=NOW)
    fetch_unit_price(client, cfg, store, now=NOW + timedelta(hours=25))

    assert len(client.calls) == 2


def test_unit_price_failure_returns_none(store):
    client = FakeClient({DEFAULTS["endpoints"]["unit_price"]: RuntimeError("boom")})
    assert fetch_unit_price(client, make_cfg(), store, now=NOW) is None


def test_unit_price_missing_endpoint_returns_none(store):
    client = FakeClient({})
    cfg = make_cfg()
    cfg["endpoints"]["unit_price"] = ""
    assert fetch_unit_price(client, cfg, store, now=NOW) is None
    assert client.calls == []


# ------------------------------------------------------------------- 趋势
def trend_payload() -> dict:
    return {
        "electricGraph": [
            {"x": "20261207", "y": 3.86},
            {"x": "20261206", "y": 4.20},
        ],
        "feeGraph": [
            {"x": "20261207", "y": 2.12},
            {"x": "20261206", "y": 2.31},
        ],
    }


def test_fetch_trend_labels_and_order():
    client = FakeClient({DEFAULTS["endpoints"]["trend"]: trend_payload()})

    rows = fetch_trend(client, make_cfg(), granularity="MONTH")

    assert [r["label"] for r in rows] == ["2026-12-06", "2026-12-07"], "必须按时间正序"
    assert rows[0]["kwh"] == Decimal("4.20")
    assert rows[1]["fee"] == Decimal("2.12")


@pytest.mark.parametrize(
    "granularity,raw,expected",
    [
        ("MONTH", "20261207", "2026-12-07"),
        ("YEAR", "202612", "2026-12"),
        ("DAY", "9", "09:00"),
        ("DAY", "23", "23:00"),
    ],
)
def test_trend_label_formats(granularity, raw, expected):
    client = FakeClient({
        DEFAULTS["endpoints"]["trend"]: {"electricGraph": [{"x": raw, "y": 1}]}
    })

    rows = fetch_trend(client, make_cfg(), granularity=granularity)

    assert rows[0]["label"] == expected


def test_fetch_trend_empty_or_malformed_returns_empty():
    cfg = make_cfg()
    path = DEFAULTS["endpoints"]["trend"]

    assert fetch_trend(FakeClient({path: {}}), cfg) == []
    assert fetch_trend(FakeClient({path: []}), cfg) == []


# ------------------------------------------------------------------- 报表
def test_build_report_assembles_all_sections(store):
    now = NOW
    for hours_ago in range(144, 0, -2):
        amount = Decimal("10.50") + Decimal("1.50") * (hours_ago - 1) / 143
        save(store, amount, now - timedelta(hours=hours_ago))
    save(store, "10.50", now - timedelta(hours=1))
    current = reading("10.00", now)
    current.today_kwh = Decimal("3.86")
    store.save(current)

    client = FakeClient({
        DEFAULTS["endpoints"]["unit_price"]: 0.55,
        DEFAULTS["endpoints"]["trend"]: trend_payload(),
    })
    report = build_report(client, make_cfg(), store, current, days=7)

    assert report["balance"] == "10.00"
    assert report["today_kwh"] == "3.86"
    assert report["unit_price"] == "0.55"
    assert report["today_spend"] == "2.12"
    assert report["hourly_rate"]["status"] == "ok"
    assert report["hourly_rate"]["rate"] == "0.50"
    assert report["daily_burn"] is not None
    assert report["days_left"] == 30.0
    assert report["hours_left"] == 720.0
    assert report["runtime_text"] == "720.0 小时（30.0 天）"
    assert report["window_days"] == 7
    assert len(report["trend"]) == 2
    assert report["room"]["room_code"] == CODE


def test_report_rate_carries_status_when_stale(store):
    """报表里的「最近一小时」必须把不可用原因暴露出来，而不是显示 0。"""
    save(store, "10.50", NOW - timedelta(hours=5))
    save(store, "10.00", NOW)

    current = reading("10.00", NOW)
    report = build_report(
        FakeClient({DEFAULTS["endpoints"]["unit_price"]: 0.55}),
        make_cfg(),
        store,
        current,
    )

    assert isinstance(report["hourly_rate"], dict)
    assert report["hourly_rate"]["status"] == "stale"
    assert report["hourly_rate"]["rate"] is None
