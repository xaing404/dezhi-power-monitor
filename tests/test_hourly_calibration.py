"""按已知未来负荷验证新预测，测试不需要网关或 SMTP。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import sqlite3

import pytest

from dezhi.service import DezhiService
from dezhi.summary import runtime_forecast
from dezhi.webapp import create_app

START = datetime(2026, 12, 1, 0, 45, tzinfo=timezone(timedelta(hours=8)))
H = timedelta(hours=1)
CFG = {"watch": {"hourly_meter": True}}


def populate(ledger, costs, final="10", *, missing=()):
    value = D(final) + sum(costs)
    points = []
    for i, fee in enumerate([D(0), *costs]):
        value -= fee
        if i not in missing:
            points.append(("sample", str(value), "CNY", (START + i * H).isoformat()))
    with ledger._conn() as c:
        c.executemany("INSERT INTO readings(room_code,amount,unit,fetched_at) VALUES(?,?,?,?)", points)
    return START + len(costs) * H


def forecast(ledger, end, balance="10", **opts):
    return runtime_forecast(ledger, "sample", D(balance), end, cfg=CFG, **opts)


@pytest.mark.parametrize("fee,sign", [(".14", 1), (".06", -1)])
def test_persistent_error_changes_cost_in_correct_direction_and_is_bounded(ledger, fee, sign):
    end = populate(ledger, [D(".1")] * 168 + [D(fee)] * 48)
    f = forecast(ledger, end)
    base = forecast(ledger, end, calibrate=False)
    assert f.samples == 48
    assert D(".9") <= f.factor <= D("1.1")
    assert (f.factor - 1) * sign > 0
    assert (base.raw_minutes - f.raw_minutes) * sign > 0
    assert f.base_minutes == base.raw_minutes
    assert f.expected_cost == base.expected_cost > 0
    assert f.usage.spend == base.usage.spend
    assert forecast(ledger, end, "2").recharge_minutes <= forecast(ledger, end, "2", calibrate=False).recharge_minutes


def test_sparse_or_flat_history_does_not_invent_bias(ledger):
    end = populate(ledger, [D(".1")] * 168 + [D(".14")] * 47)
    early = forecast(ledger, end)
    assert early.factor == 1 and early.samples == 47
    assert early.base_minutes == early.raw_minutes
    flat = forecast(ledger, START + 168 * H)
    assert flat.expected_cost == D(".10")
    assert flat.factor == 1 and flat.samples == 0
    assert flat.profile_minutes == 6000


def test_confirmation_duplicate_and_future_isolation(ledger, sample):
    end = populate(ledger, [D(".1")] * 168 + [D(".16")] * 60)
    first = forecast(ledger, end)
    ledger.save(sample("10", at=end + H))
    waiting = forecast(ledger, end + H)
    assert waiting.factor == first.factor
    assert waiting.samples == first.samples
    assert waiting.mail_until(end + H) == first.mail_until(end)
    ledger.save(sample("9.95", at=end + H + timedelta(minutes=5)))
    assert forecast(ledger, end + H) == waiting
    assert forecast(ledger, end) == first
    confirmed = forecast(ledger, end + H + timedelta(minutes=5), "9.95")
    assert confirmed.samples == first.samples + 1


def test_replay_excludes_gaps_and_topups(ledger):
    end = populate(ledger, [D(".1")] * 191 + [D("-10")] + [D(".1")] * 24, missing=[200])
    f = forecast(ledger, end)
    assert f.samples == 45
    assert f.factor == 1


def test_two_days_must_agree_and_short_runtime_does_not_extrapolate_daily_bias(ledger):
    end = populate(ledger, [D(".1")] * 168 + [D(".17")] * 24 + [D(".08")] * 24)
    f = forecast(ledger, end)
    assert f.factor == 1 and f.raw_minutes == f.base_minutes


def test_fee_correction_only_changes_the_first_day_of_a_long_forecast(ledger):
    from fractions import Fraction
    from dezhi.forecast import curve_minutes
    # 1 元/小时，首日实际每天多用 2.40 元，随后恢复。若全程乘 1.1 将算成 90.9 小时。
    rates = (Fraction(1),) * 168
    assert curve_minutes(D(100), rates, D("1.10")) == 5856
    assert curve_minutes(D("26.4"), rates, D("1.10")) == 1440
    end = populate(ledger, [D(".1")] * 168 + [D(".14")] * 48)
    f = forecast(ledger, end, ".30")
    assert f.factor == 1 and f.raw_minutes == f.base_minutes


def test_replay_drops_conflicted_and_unconfirmed_large_charge(ledger, sample):
    end = populate(ledger, [D(".1")] * 216)
    ledger.save(sample("10.12", at=end - H))
    f = forecast(ledger, end)
    assert f.samples == 46
    ledger.save(sample("4", at=end + H))
    assert forecast(ledger, end + H, "4").samples == 46


def test_error_range_observes_whole_future_days_and_requires_full_day_for_scenario(ledger):
    # 120 小时核对数据，每小时 0.1 元。5 元需要 50 小时，可比较 71 个起点。
    end = populate(ledger, [D(".10")] * 288)
    from dezhi.calibration import error_range
    replay = error_range(ledger, "sample", forecast(ledger, end, "5"))
    assert replay["source"] == "replay" and replay["samples"] == 71
    assert replay["minutes"] == 60
    with ledger._conn() as c:
        c.execute("DELETE FROM readings WHERE fetched_at=?", ((end - 40 * H).isoformat(),))
    # 两个有效连续段，各长 79、39 小时。
    scenario = error_range(ledger, "sample", forecast(ledger, end, "20"))
    assert scenario["source"] == "scenario" and scenario["samples"] == 72


def test_confirmed_logged_costs_replace_replay_only_after_matching(ledger):
    end = populate(ledger, [D(".10")] * 240)
    expected = forecast(ledger, end)
    assert expected.factor == 1
    with ledger._conn() as conn:
        for i in range(49, 1, -1):
            stamp = end - i * H
            edge = stamp.replace(minute=38, second=59)
            conn.execute("INSERT INTO forecast_log(room_code,sampled_at,anchor_at,balance,reason,"
                         "base_minutes,minutes,factor,expected_cost,status,actual_cost,matched_at)"
                         " VALUES ('sample',?,?,'10','ROLLING','6000','6000','1','.06','matched','.10',?)",
                         (stamp.isoformat(), edge.isoformat(), (stamp + H).isoformat()))
    corrected = forecast(ledger, end)
    assert corrected.factor > 1 and corrected.samples == expected.samples
    assert forecast(ledger, end - 49 * H).factor == 1


def test_dashboard_shows_replay_or_scenario_without_later_samples(ledger):
    end = populate(ledger, [D(".1")] * 168 + [D(".14")] * 72)
    ledger.meta_set("watch:hourly_meter", "1")
    def web(at):
        return create_app(database=ledger.path, room_code="sample", interval_minutes=60,
                          clock=lambda: at).test_client().get("/api/dashboard").get_json()["balance"]

    card = web(end)
    assert card["calibration"]["samples"] == 72
    assert card["calibration"]["factor"] > 1
    bounds = card["runtime_range"]
    assert bounds["source"] == "scenario" and bounds["samples"] == 49
    assert end <= datetime.fromisoformat(bounds["earliest"]) < datetime.fromisoformat(card["runtime_until"])
    assert bounds["latest"] > card["runtime_until"]
    assert web(end + 2 * H)["runtime_range"] is None
    assert web(START + 168 * H)["runtime_range"] is None
    from dezhi.calibration import error_range
    f = forecast(ledger, end, "1")
    short = error_range(ledger, "sample", f)
    assert short["source"] == "replay" and short["samples"] >= 24
    assert short["minutes"] > 0
    assert error_range(ledger, "sample", forecast(ledger, end, "0")) is None


def test_collection_records_once_and_readonly_views_never_write(review_cfg, ledger, sample, monkeypatch):
    review_cfg["watch"]["hourly_meter"] = True
    end = populate(ledger, [D(".1")] * 168, "12")
    svc = DezhiService(review_cfg)
    monkeypatch.setattr(svc, "ensure_token", lambda: None)
    monkeypatch.setattr(svc.balance_api, "balance", lambda **kw: sample("11.90", at=end + H))
    for _ in range(2):
        svc.balance(with_price=False)
    forecast(ledger, end + H, "11.90")
    with ledger._conn() as c:
        rows = c.execute("SELECT balance,expected_cost FROM forecast_log").fetchall()
        assert len(rows) == 1 and D(rows[0][0]) == D("11.90")
        assert D(rows[0][1]) == D(".10")


def test_recording_failure_does_not_abort_collection(review_cfg, sample, monkeypatch, caplog):
    review_cfg["watch"]["hourly_meter"] = True
    svc = DezhiService(review_cfg)
    monkeypatch.setattr(svc, "ensure_token", lambda: None)
    monkeypatch.setattr(svc.balance_api, "balance", lambda **kw: sample("1.95"))
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("private-detail")
    monkeypatch.setattr("dezhi.service.record_forecast", fail)
    assert svc.balance(with_price=False).amount == D("1.95")
    assert svc.store.last("sample") is not None
    assert "预测" in caplog.text and "private-detail" not in caplog.text
