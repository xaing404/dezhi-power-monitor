from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3

import pytest

from dezhi.config import DEFAULTS
from dezhi.digest import build_digest
from dezhi.models import BalanceReading, Room
from dezhi.notify import render_daily_summary, render_repeat
from dezhi.runtime import _intervals, settings
from dezhi.service import DezhiService
from dezhi.stats import build_report
from dezhi.store import ReadingStore
from dezhi.summary import build_daily_summary, build_weekly_summary, repeat_context, runtime_forecast
from dezhi.webapp import create_app

HOUR = timedelta(hours=1)
NOW = datetime(2026, 12, 12, 22, tzinfo=timezone(timedelta(hours=8)))
ROOM = Room(room_code="test-forecast")


@pytest.fixture
def store(tmp_path):
    return ReadingStore(tmp_path / "forecast.db")


def save(store, at, amount, **kwargs):
    reading = BalanceReading(Decimal(amount), room=ROOM, fetched_at=at, **kwargs)
    store.save(reading)
    return reading


def forecast(store, reading, **kwargs):
    return runtime_forecast(store, ROOM.room_code, reading.amount, reading.fetched_at, **kwargs)


def cliff(store):
    previous = NOW - HOUR
    save(store, previous - 168 * HOUR, "50")
    save(store, previous - 167 * HOUR, "49.875")
    for age in range(125, -1, -1):
        amount = Decimal(10) + Decimal("0.50") * min(age, 24) + Decimal("0.125") * max(age - 24, 0)
        item = save(store, previous - HOUR * age, amount)
    return item


def test_recharge_keeps_qualified_rate_across_public_entry_points(store, monkeypatch):
    before = cliff(store)
    original = forecast(store, before)
    assert original.usage.coverage_seconds == 453600
    assert original.display_minutes() == 3055
    reading = save(store, NOW, "11", unit_price=Decimal("0.55"))
    candidate = forecast(store, reading)
    assert candidate.reason == "BALANCE_RISE"
    assert candidate.usage.coverage_seconds == 450000
    assert candidate.source_seconds == 453600
    assert candidate.source_at == before.fetched_at
    assert candidate.display_minutes() == 3360

    web = create_app(database=store.path, room_code=ROOM.room_code, clock=lambda: NOW).test_client()
    dashboard = web.get("/api/dashboard").json
    preview = web.get("/api/electricity").json
    assert dashboard["balance"]["runtime"] == "56.0 小时（2.3 天）"
    assert dashboard["balance"]["runtime_basis"] == preview["runtimeBasis"] == candidate.as_dict()
    assert preview["insights"]["runtimeMinutes"] == 3360
    assert preview["insights"]["runtimeWindowHours"] == 168
    cfg = {**DEFAULTS, "stats": {**DEFAULTS["stats"], "charts": {"enabled": False}}}
    monkeypatch.setattr("dezhi.stats.fetch_trend", lambda *args, **kwargs: [])
    service = object.__new__(DezhiService)
    service.store, service.cfg = store, cfg
    daily = build_daily_summary(store, reading, cfg=cfg)
    weekly = build_weekly_summary(store, reading, cfg=cfg)
    report = build_report(None, cfg, store, reading, days=5)
    trend = service.trend(ROOM.room_code, now=NOW)
    assert all(result["hours_left"] == 56 for result in (daily, weekly, report, trend))
    context = repeat_context(store, reading, cfg=cfg)
    assert context["hours_left"] == build_digest(cfg, store, reading)["runtime"]["hours"] == 56
    for template in (render_daily_summary(daily), render_repeat(reading, cfg, **context)):
        assert all("沿用余额上升前" in part for part in template[1:])


def test_repeated_credits_do_not_renew_the_rate(store):
    before = cliff(store)
    first = save(store, NOW, "11")
    second = save(store, NOW + HOUR, "12")
    edge = save(store, NOW + 2 * HOUR, "13")
    expired = save(store, NOW + 2 * HOUR + timedelta(seconds=1), "14")
    for reading in (first, second, edge):
        assert forecast(store, reading).source_at == before.fetched_at
    assert forecast(store, expired).reason == "SHORT_WINDOW"


def test_rate_recovers_after_two_observed_intervals(store):
    for age in range(169, 0, -1):
        save(store, NOW - HOUR * age, Decimal(10) + Decimal("0.125") * (age - 1))
    credit = save(store, NOW, "30")
    assert forecast(store, credit).display_minutes() == 14400
    first = save(store, NOW + HOUR, "29.875")
    second = save(store, NOW + 2 * HOUR, "29.750")
    assert forecast(store, first).reason == "BALANCE_RISE"
    assert forecast(store, second).reason == "ROLLING"


def test_fast_reads_preserve_hour_of_recharge_recovery_evidence(store):
    for age in range(169, 0, -1):
        save(store, NOW - HOUR * age, Decimal("0.20") + Decimal("0.06") * (age - 1))
    save(store, NOW, "0.29")
    for minute in range(10, 61, 10):
        reading = save(store, NOW + timedelta(minutes=minute),
                       Decimal("0.29") - Decimal("0.01") * (minute // 10))
        expected = "BALANCE_RISE" if minute < 60 else "ROLLING"
        assert forecast(store, reading).reason == expected


def test_denser_samples_preserve_window_cost_and_runtime(tmp_path):
    def collect(step):
        store = ReadingStore(tmp_path / f"{step}.db")
        for minute in range(14 * 24 * 60, -1, -step):
            item = save(store, NOW - timedelta(minutes=minute),
                        Decimal("0.25") + Decimal("0.001") * minute)
        daily = build_daily_summary(store, item)
        weekly = build_weekly_summary(store, item)
        return daily, weekly

    standard = collect(30)
    fast = collect(10)
    for old, new in zip(standard, fast):
        assert new["usage"]["spend_text"] == old["usage"]["spend_text"]
        assert new["prev_usage"]["spend_text"] == old["prev_usage"]["spend_text"]
        assert new["usage"]["coverage_hours"] == old["usage"]["coverage_hours"]
        assert new["hours_left"] == old["hours_left"]


@pytest.mark.parametrize("amount,reason", [("2", "STALE"), ("0", "DEPLETED"), ("-1", "DEPLETED")])
def test_stale_balance_and_depletion_are_independent(store, amount, reason):
    reading = save(store, NOW, amount)
    assert forecast(store, reading).reason != "STALE"
    result = forecast(store, reading, now=NOW + HOUR)
    assert result.reason == reason and result.stale
    assert result.time_left == ((None, None) if reason == "STALE" else (0.0, 0.0))
    web = create_app(database=store.path, room_code=ROOM.room_code, clock=lambda: NOW + HOUR).test_client()
    assert web.get("/api/electricity").json["insights"]["runtimeState"] == reason


def test_invalid_point_does_not_reuse_an_older_gap(store):
    for age in range(168, 9, -1):
        save(store, NOW - age * HOUR, Decimal(12) + Decimal("0.125") * age)
    save(store, NOW - 2 * HOUR, "14")
    save(store, NOW - HOUR, "13", status="offline")
    item = save(store, NOW, "12")
    result = forecast(store, item)
    assert not result.stale and result.usage.coverage_seconds == 158 * 3600
    assert result.time_left[1] == 96.0


def test_isolated_drop_is_excluded_from_rolling_and_hourly_models(store):
    for age in range(168, -1, -1):
        balance = Decimal("0.25") if age == 2 else Decimal(10) + Decimal("0.125") * age
        item = save(store, NOW - HOUR * age, balance)
    result = forecast(store, item)
    assert result.time_left[1] == 80.0 and result.usage.suspect_intervals == 2
    assert "可疑" in result.note
    rows = store.readings_between(ROOM.room_code, NOW - 4 * HOUR, NOW)
    intervals, _ = _intervals(rows, settings({}))
    assert [segment["delta"] for segment in intervals] == [Decimal("0.125")] * 2


@pytest.mark.parametrize("meter_verified,before,after,shift,price,expected", [
    (True, "0", "8", timedelta(0), "0.50", "4"),
    (False, "0", "8", timedelta(0), "0.50", "1"),
    (True, "9", "1", timedelta(0), "0.50", "1"),
    (True, "0", "8", timedelta(hours=2), "0.50", "1"),
    (True, "0", "8", timedelta(0), None, "1"),
])
def test_hidden_credit_uses_only_qualified_independent_meter_data(
    store, meter_verified, before, after, shift, price, expected,
):
    end = NOW + shift + timedelta(minutes=15)
    common = {"meter_verified": meter_verified, "endpoint": "fixture",
              "unit_price": Decimal(price) if price else None}
    save(store, end - timedelta(minutes=30), "10", today_kwh=Decimal(before), **common)
    save(store, end, "9", today_kwh=Decimal(after), **common)
    usage = store.window_usage(ROOM.room_code, end - HOUR, end)
    assert usage["spend"] == Decimal(expected) and usage["coverage_seconds"] == 1800


def test_verified_high_spend_and_topup_are_both_kept(store):
    for age, balance, total in [(2, "12", "1"), (1, "2", "21"), (0, "11.9", "21.2")]:
        save(store, NOW - age * HOUR, balance, today_kwh=Decimal(total), unit_price=Decimal("0.5"),
             meter_verified=True)
    result = store.window_usage(ROOM.room_code, NOW - 2 * HOUR, NOW)
    assert result["spend"] == Decimal("10.10") and result["suspect_intervals"] == 0


def test_sustained_load_change_uses_qualified_recent_rate(store):
    for age in range(168, -1, -1):
        balance = Decimal(2) + Decimal("0.5") * min(age, 24) + Decimal("0.1") * max(age - 24, 0)
        reading = save(store, NOW - HOUR * age, balance)
    result = forecast(store, reading)
    assert result.reason == "LOAD_CHANGE"
    assert result.time_left[1] == 4.0


def test_only_confirmed_nonpositive_outage_excludes_zero_consumption(store):
    save(store, NOW - 3 * HOUR, "0", status="power_off")
    save(store, NOW - 2 * HOUR, "0", status="power_off")
    save(store, NOW - HOUR, "0")
    save(store, NOW, "0")
    result = store.window_usage(ROOM.room_code, NOW - 3 * HOUR, NOW)
    assert result["spend"] == 0 and result["coverage_seconds"] == 7200


@pytest.mark.parametrize("missing,reason", [(0, "SHORT_WINDOW"), (1, "INSUFFICIENT")])
def test_twenty_four_hour_fallback_coverage_boundary(store, missing, reason):
    for age in range(18, -1, -1):
        offset = timedelta(seconds=missing if age == 18 else 0)
        reading = save(store, NOW - age * HOUR + offset, Decimal(10 + age))
    assert forecast(store, reading).reason == reason


@pytest.mark.parametrize("extra,stale", [(0, False), (1, True)])
def test_gap_limit_includes_exactly_three_hours(store, extra, stale):
    save(store, NOW - 3 * HOUR - timedelta(seconds=extra), "11")
    reading = save(store, NOW, "10")
    assert forecast(store, reading).stale is stale


def test_legacy_rows_survive_meter_migration(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE readings (
            id INTEGER PRIMARY KEY, room_code TEXT, room_name TEXT, amount TEXT, unit TEXT,
            status TEXT, endpoint TEXT, source_path TEXT, fetched_at TEXT NOT NULL,
            UNIQUE(room_code, fetched_at))""")
        connection.execute("INSERT INTO readings(id,room_code,amount,unit,fetched_at) VALUES (1,?,?,?,?)",
                           (ROOM.room_code, "12", "CNY", (NOW - HOUR).isoformat()))
    read_only = ReadingStore(path, readonly=True)
    assert read_only.last(ROOM.room_code)["amount"] == "12"
    ledger = ReadingStore(path)
    save(ledger, NOW, "11", today_kwh=Decimal(9))
    history = ledger.history(ROOM.room_code)
    assert history[0]["today_kwh"] == "9" and history[0]["meter_verified"] == 0
    assert history[1]["id"] == 1 and history[1]["amount"] == "12" and history[1]["today_kwh"] is None
