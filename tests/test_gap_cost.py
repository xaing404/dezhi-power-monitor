"""断采补算只服务于完整覆盖该段的电费汇总。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from dezhi import notify, summary
from dezhi.consumption import consumption_intervals
from dezhi.dashboard import DashboardStore, dashboard_data, electricity_data
from dezhi.digest import build_digest
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore

MIDNIGHT = datetime(2026, 12, 20, tzinfo=timezone(timedelta(hours=8)))
HOUR = timedelta(hours=1)
ROOM = Room(room_code="sample")
PRICE = Decimal("0.50")


def point(hour):
    h = Decimal(str(hour))
    return BalanceReading(
        Decimal(30) - h / 10, fetched_at=MIDNIGHT + hour * HOUR, room=ROOM,
        endpoint="fixture", unit_price=PRICE, today_kwh=(h + 168) % 24 / 5,
    )


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    store = ReadingStore(tmp_path_factory.mktemp("gap") / "gap.db")
    for hour in range(-146, 23):
        if not 4 < hour < 12:
            store.save(point(hour))
    return store


def test_dashboard_totals_recover_without_inventing_hourly_readings(history):
    args = (point(22).fetched_at, HOUR / 2)
    reader = DashboardStore(history.path)
    data = dashboard_data(reader, "sample", "7d", *args)
    info = data["insights"]
    assert info["today"] == "2.20"
    assert data["balance"]["expense_24h"] == "2.40"
    assert data["balance"]["gap_seconds_24h"] == 28800
    assert data["daily_spend"]["days"][-1]["spendCents"] == 220
    assert data["daily_spend"]["days"][-1]["gapSeconds"] == 28800
    assert info["coverage_pct"] == 66.7
    assert all(item["spend"] is None for item in info["hourly"][6:14])
    assert data["history"]["valid_seconds"] == 160 * 3600
    mobile = electricity_data(reader, "sample", *args)["insights"]
    assert mobile["todaySpendCents"] == 220
    assert mobile["dailySpend"] == data["daily_spend"]["days"]


def test_daily_report_and_comparison_include_gap_once(history):
    daily = summary.build_daily_summary(history, point(22))
    assert daily["usage"]["sufficient"]
    assert daily["usage"]["sampled_seconds"] == 16 * 3600
    assert daily["usage"]["gap_seconds"] == 8 * 3600
    assert daily["today"]["spend_text"] == "2.20"
    assert daily["delta_prev_pct"] == 0
    for text in notify.render_daily_summary(daily)[1:]:
        assert "2.20" in text and "2.40" in text and "断采补算" in text
    prev = summary.build_daily_summary(history, point(46))["prev_usage"]
    assert prev["spend_text"] == "2.40" and prev["gap_seconds"] == 28800


def test_weekly_totals_recover_but_heat_map_stays_empty(history):
    weekly = summary.build_weekly_summary(history, point(22))
    assert weekly["usage"]["spend_text"] == "16.80"
    assert weekly["review"]["daily"] == ["2.40"] * 7
    assert weekly["review"]["heat"][-1][6:14] == [None] * 8
    for text in notify.render_weekly_summary(weekly)[1:]:
        assert "16.80" in text and "断采补算" in text


def test_morning_can_price_whole_night_without_guessing_split(tmp_path):
    store = ReadingStore(tmp_path / "night.db")
    for hour in (-2, -1, 0, 1, 8, 9, 9.5):
        store.save(point(hour))
    report = summary.build_morning_summary(store, point(9.5))
    assert report["usage"]["sufficient"] and report["usage"]["spend_text"] == "1.15"
    assert [item["sufficient"] for _, item in report["segments"]] == [True, False, False]
    for text in notify.render_morning_summary(report)[1:]:
        assert "1.15" in text and "断采补算" in text and "数据不足" in text


@pytest.mark.parametrize("level", [0, 2])
def test_alert_and_recovery_show_recovered_day(history, level):
    cfg = {"stats": {"charts": {"enabled": False}}}
    item = point(22)
    digest = build_digest(cfg, history, item)
    assert digest["today_sufficient"] and digest["series"][-1].spend == Decimal("2.2")
    for text in notify.render_level_alert(item, cfg, SimpleNamespace(level=level), digest)[1:3]:
        assert "2.20" in text and "断采补算" in text


def test_recovery_never_reaches_runtime_or_partial_windows(history):
    at = point(12).fetched_at
    cost = summary.build_daily_summary(history, point(12))
    assert cost["today"]["spend_text"] == "1.20"
    assert cost["runtime_stale"]
    assert summary.runtime_window(history, "sample", 1, at).coverage_hours == 16
    # A later reading already exists, but the report stops inside the gap.
    assert not summary.build_daily_summary(history, point(10))["today"]["sufficient"]
    # Next day's rolling window starts inside the gap.
    partial = summary.build_daily_summary(history, point(32))["usage"]
    assert partial["spend_text"] == "1.00" and partial["gap_seconds"] == 0


def test_mail_cannot_present_partial_cost_as_day_total(history):
    report = summary.build_daily_summary(history, point(11))
    for text in notify.render_daily_summary(report)[1:]:
        assert "0.40 元" not in text and "1.70 元" not in text
        assert "数据不足" in text


def test_midnight_does_not_reuse_yesterdays_gap_amount(tmp_path):
    store = ReadingStore(tmp_path / "midnight.db")
    for h in (0, 4, 12, 15, 18, 21, 24):
        store.save(point(h))
    data = dashboard_data(DashboardStore(store.path), "sample", "7d", point(24).fetched_at, HOUR / 2)
    assert data["insights"]["today"] is None
    assert data["daily_spend"]["days"][-1]["spendCents"] is None
    assert data["daily_spend"]["days"][-2]["spendCents"] == 240
    assert data["daily_spend"]["days"][-2]["gapSeconds"] == 12 * 3600


@pytest.mark.parametrize("seconds,patch,expected", [
    (10800, {}, None), (10801, {}, "0.35"), (43200, {}, "0.35"), (43201, {}, None),
    (28800, {"amount": "8.69", "today_kwh": "1.89"}, "0.34"),
    (28800, {"amount": "8.68", "today_kwh": "1.90"}, None),
    (28800, {"amount": "9.5"}, None), (28800, {"amount": "9.03"}, None),
    (28800, {"today_kwh": "3.92"}, None), (28800, {"today_kwh": "1.20"}, None),
    (28800, {"today_kwh": None}, None), (28800, {"unit_price": None}, None),
    (28800, {"unit_price": "0.56"}, None), (28800, {"endpoint": "B"}, None),
    (28800, {"today_kwh": "NaN"}, None), (28800, {"unit": "kWh"}, None),
    (28800, {"amount": "4.03", "today_kwh": "10.38"}, None),
    (28800, {"_ts": MIDNIGHT + 25 * HOUR}, None),
])
def test_recovery_needs_consistent_evidence(seconds, patch, expected):
    at = MIDNIGHT + 4 * HOUR
    if "_ts" in patch:
        at = MIDNIGHT + 17 * HOUR
    left = dict(_ts=at, amount="9.03", endpoint="A", today_kwh="1.29", unit_price="0.55")
    right = dict(left, _ts=at + timedelta(seconds=seconds), amount="8.68", today_kwh="1.92")
    right.update(patch)
    gaps = [s.gap_spend for s in consumption_intervals([left, right], 3 * HOUR) if s.gap_spend is not None]
    assert gaps == ([] if expected is None else [Decimal(expected)])


def test_no_bridging_over_bad_point_or_conflicting_meter(tmp_path):
    store = ReadingStore(tmp_path / "broken.db")
    store.save(point(0))
    store.save(point(8))
    with store._conn() as db:
        db.execute("INSERT INTO readings(room_code,amount,unit,fetched_at) VALUES (?,?,?,?)",
                   ("sample", "NaN", "CNY", point(4).fetched_at.isoformat()))
    assert not summary.build_daily_summary(store, point(8))["today"]["sufficient"]
