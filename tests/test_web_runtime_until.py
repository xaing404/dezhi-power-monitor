"""Web runtime cutoff: real Flask routes and an isolated SQLite store."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

pytest.importorskip("flask")

from test_dashboard import NOW, URL, client, record, store


BEIJING = timezone(timedelta(hours=8))


def constant_usage(store, end, balance, *, hours=168):
    """Every hour consumes exactly ¥0.10; last reading is the explicit balance."""
    for elapsed in range(hours, -1, -1):
        record(store, end - timedelta(hours=elapsed), Decimal(balance) + Decimal(elapsed) / 10)


@pytest.mark.parametrize(("balance", "expected"), [
    ("1.95", "2026-12-17T10:00:00+08:00"),
    # 19.53h rounds to 19.5h on the duration card but adds 19h31m48s.
    ("1.953", "2026-12-17T10:02:00+08:00"),
])
def test_cutoff_uses_raw_runtime_and_balance_timestamp(store, balance, expected):
    sampled = datetime(2026, 12, 16, 6, 30, tzinfo=timezone.utc)
    constant_usage(store, sampled, balance)
    for delay in (0, 24, 45):
        web = client(store.path, lambda: sampled + timedelta(minutes=delay))
        state = web.get(URL + "?range=7d").json["balance"]
        assert state["runtime"].startswith("19.5 小时")
        assert state["fetched_at"] == "2026-12-16T14:30:00+08:00"
        assert state["runtime_until"] == expected
        mobile = web.get("/api/electricity").json
        assert mobile["updatedAt"] == state["fetched_at"]
        assert mobile["insights"]["runtimeMinutes"] == (1170 if balance == "1.95" else 1172)
        assert "runtimeUntil" not in mobile["insights"]


def test_cutoff_crosses_year_in_beijing_even_with_utc_input(store):
    sampled = datetime(2026, 12, 31, 15, 50, tzinfo=timezone.utc)
    constant_usage(store, sampled, "0.05")
    web = client(store.path, lambda: sampled + timedelta(minutes=5))
    state = web.get(URL).json["balance"]
    assert state["runtime"].startswith("0.5 小时")
    assert state["runtime_until"] == "2027-01-01T00:20:00+08:00"


def test_recharge_uses_new_sample_not_older_rate_origin(store):
    sampled = NOW.replace(hour=20, minute=30)
    previous = sampled - timedelta(minutes=30)
    constant_usage(store, previous, "0.61")
    record(store, sampled, "1.95")
    web = client(store.path, lambda: sampled + timedelta(minutes=8))
    state = web.get(URL).json["balance"]
    assert state["runtime_basis"]["reason"] == "BALANCE_RISE"
    assert state["runtime_basis"]["source_at"] == previous.isoformat()
    assert state["runtime_until"] == "2026-12-12T16:00:00+08:00"


@pytest.mark.parametrize(("balance", "delay"), [
    ("1.95", 60),  # exactly stale
    ("0.05", 30),  # forecast already expires, observation not stale yet
    ("74.4", 0),   # 31 days, exceeds existing horizon
    ("0", 0),      # depleted
    ("-1", 0),
])
def test_no_cutoff_for_stale_expired_over_horizon_or_depleted(store, balance, delay):
    constant_usage(store, NOW, balance)
    web = client(store.path, lambda: NOW + timedelta(minutes=delay))
    state = web.get(URL).json["balance"]
    assert state["runtime_until"] is None
    assert state["runtime"]
    if balance == "74.4":
        assert web.get("/api/electricity").json["insights"]["runtimeState"] == "OVER_HORIZON"


def test_no_cutoff_for_no_usage_or_insufficient_data(store):
    record(store, NOW, "10")
    web = client(store.path)
    assert web.get(URL).json["balance"]["runtime_until"] is None
    for i in range(1, 169):
        record(store, NOW - timedelta(hours=i), "10")
    assert web.get(URL).json["balance"]["runtime_until"] is None


def test_suspect_interval_keeps_rough_duration_but_hides_cutoff(store):
    constant_usage(store, NOW, "1.95")
    # Insert a large temporary dropout between two otherwise normal observations.
    record(store, NOW - timedelta(hours=13, minutes=30), "-5")
    state = client(store.path).get(URL).json["balance"]
    assert state["runtime_basis"]["suspect_intervals"] > 0
    assert "小时" in state["runtime"] and state["runtime_until"] is None


def test_dashboard_has_hidden_semantic_cutoff_slot(store):
    response = client(store.path).get("/")
    assert response.status_code == 200
    text = response.text
    assert 'id="runtime-until" hidden' in text
    assert "<time" in text and 'id="runtime-until-time"' in text
    assert "预计可用到" in text
    assert "'self'" in response.headers["Content-Security-Policy"]


def test_hourly_recharge_reference_separate_from_expiry_and_sample_duration(store):
    sampled = NOW.replace(hour=10, minute=45)
    store.meta_set("watch:hourly_meter", "1")
    constant_usage(store, sampled, "1.95")
    web = client(store.path, lambda: sampled + timedelta(minutes=25))
    balance = web.get(URL).json["balance"]
    insights = web.get("/api/electricity").json["insights"]
    # 10:38:59 + 19h30m. The duration refers to the 10:45 sample.
    assert balance["runtime_until"] == "2026-12-12T06:09:00+08:00"
    assert insights["runtimeMinutes"] == 1164
    assert balance["recharge_hint"] == insights["rechargeHint"] == "建议 12-12 05:09 前充值"
    page = web.get("/").text
    assert 'id="recharge-hint" hidden' in page and "采样时" in page


@pytest.mark.parametrize("amount,delay", [("0.05", 30), ("0.01", 0)])
def test_hourly_positive_but_prediction_expired_waits_for_fresh_reading(store, amount, delay):
    sampled = NOW.replace(hour=10, minute=45)
    store.meta_set("watch:hourly_meter", "1")
    constant_usage(store, sampled, amount, hours=24)
    web = client(store.path, lambda: sampled + timedelta(minutes=delay))
    balance = web.get(URL).json["balance"]
    insights = web.get("/api/electricity").json["insights"]
    assert balance["runtime_until"] is None
    assert "等待" in balance["runtime"] and "已耗尽" not in balance["runtime"]
    assert insights["runtimeState"] == "INSUFFICIENT"
    assert insights["runtimeMinutes"] is None
    assert balance["recharge_hint"] == insights["rechargeHint"] == "建议尽快充值"


def test_recharge_reference_updates_at_view_time_and_is_hidden_when_stale(store):
    sampled = NOW.replace(hour=10, minute=45)
    store.meta_set("watch:hourly_meter", "1")
    for i in range(25):
        record(store, sampled - timedelta(hours=i), Decimal("0.50") + Decimal("0.40") * i)
    # At 0.40/h, the balance lasts until 11:54 and the reference is 10:54.
    for delay, hint in [(0, "建议 12-11 10:54 前充值"), (20, "建议尽快充值"), (60, None)]:
        web = client(store.path, lambda: sampled + timedelta(minutes=delay))
        balance = web.get(URL).json["balance"]
        mobile = web.get("/api/electricity").json
        assert balance["recharge_hint"] == mobile["insights"]["rechargeHint"] == hint
        assert balance["runtime_basis"]["recharge_hint"] == mobile["runtimeBasis"]["recharge_hint"] == hint
        if delay < 60:
            assert mobile["insights"]["runtimeMinutes"] == 69
        else:
            assert mobile["insights"]["runtimeState"] == "STALE"
