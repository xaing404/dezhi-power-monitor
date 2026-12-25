"""每小时约 :39 更新的电表。所有时间均为北京时间。"""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import cli
from dezhi.alert import AlertPolicy
from dezhi.digest import build_digest
from dezhi.notify import EmailNotifier
from dezhi.runtime import estimate_time_to_empty
from dezhi.stats import build_report
from dezhi.summary import runtime_forecast
from dezhi.webapp import create_app

BASE = datetime(2026, 12, 23, 8, 40, tzinfo=timezone(timedelta(hours=8)))
MIN = timedelta(minutes=1)


@pytest.fixture
def hourly(review_cfg):
    review_cfg["watch"].update(hourly_meter=True, interval_minutes=60)
    review_cfg["alert"]["levels"]["enabled"] = True
    review_cfg["alert"]["spike"].update(enabled=True, threshold=1.5)
    review_cfg["notify"]["channels"] = ["log"]
    return review_cfg


@pytest.mark.parametrize("values", [
    ("12", "11.9", "11.8"), ("3", "2.9", "2.8"), ("1", "0.9", "0.8"),
    ("0.30", "0.2", "0.1"), ("0.1", "0", "-0.1"),
])
def test_watch_aligns_after_summary_and_retries_flat_only_once(hourly, ledger, sample, monkeypatch, values, capsys):
    hourly["stats"]["morning_summary"].update(enabled=True, at="09:30")
    # 启动 08:13、08:45、晨报、09:45 持平、09:50 仍持平、10:45 正常。
    clock = BASE - 27 * MIN
    initial, level, changed = values
    amounts = iter([initial, level, level, level, level, changed])
    delays = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    def collect(**kwargs):
        amount = next(amounts, None)
        if amount is None:
            raise KeyboardInterrupt
        reading = sample(amount, at=clock)
        ledger.save(reading)
        return reading

    def sleep(seconds):
        nonlocal clock
        delays.append(seconds)
        clock += timedelta(seconds=seconds)

    svc = SimpleNamespace(store=ledger, notifier=EmailNotifier(hourly), balance=collect, cfg=hourly)
    monkeypatch.setattr(cli, "load_config", lambda _: hourly)
    monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleep))
    monkeypatch.setattr(cli, "_maybe_summaries", lambda *args: None)
    assert cli.cmd_watch(cli.build_parser().parse_args(["watch"])) == 0
    assert delays == [1920, 2700, 900, 300, 3300, 3600]
    assert ledger.meta_get("watch:interval_seconds") == "3600"
    assert ledger.meta_get("watch:hourly_meter") == "1"
    logs = capsys.readouterr().out
    assert "主查=持平" in logs and "补查=持平" in logs
    assert "补查率=33.3%" in logs
    # 重开只读连接，启动和晨报都不能计入分母。
    before = ledger.path.read_bytes()
    assert cli.main(["poll-stats", "--json", "--at", "2026-12-23T10:55:00+08:00"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["primary"], report["changed"], report["unchanged"]) == (3, 2, 1)
    assert report["rechecks"] == report["recheck_unchanged"] == 1
    assert report["recheck_rate_pct"] == 33.3
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize("stamp,elapsed,interval,floor,delay", [
    ("23:58:00", 4, 3600, 0, 2816),     # 跨日
    ("21:45:00", 2, 3600, 0, 898),      # 晚报
    ("22:00:00", 0, 3600, 0, 2700),
    ("08:44:58", 3, 3600, 0, 0),         # 处理上一轮期间到点
    ("08:44:58", 1, 3600, 60, 59),
    ("08:31:00", 0, 1200, 0, 840),       # 紧急档也不能跳过 :45
    ("08:45:00", 1, 600, 0, 599),
])
def test_hourly_wakes(hourly, stamp, elapsed, interval, floor, delay):
    start = datetime.fromisoformat(f"2026-12-23T{stamp}+08:00")
    assert cli._sleep_seconds(hourly, start, elapsed, interval, floor) == delay


def check(cfg, ledger, item):
    ledger.save(item)
    decisions, rate = cli.check_reading(SimpleNamespace(store=ledger), cfg, AlertPolicy(cfg, ledger), item)
    return [d for d in decisions if d.kind == "hourly_spike"], rate


@pytest.mark.parametrize("drop,spikes", [("0.50", 0), ("1.50", 0), ("1.51", 1)])
def test_rate_prices_one_update_even_after_extra_reads(hourly, ledger, sample, drop, spikes, monkeypatch):
    for minute in [0, 20, 40, 50]:
        ledger.save(sample(12, at=BASE + minute * MIN))
    item = sample(Decimal(12) - Decimal(drop), at=BASE + 60 * MIN, unit_price=Decimal("0.55"))
    alerts, rate = check(hourly, ledger, item)
    assert rate.rate == Decimal(drop)
    assert len(alerts) == spikes
    monkeypatch.setattr("dezhi.stats.fetch_trend", lambda *args, **kwargs: [])
    assert build_report(None, hourly, ledger, item)["hourly_rate"]["rate"] == drop
    again, repeated = check(hourly, ledger, sample(item.amount, at=BASE + 80 * MIN))
    assert repeated.rate == rate.rate and not again


def test_delayed_charge_uses_previous_cycle_even_after_flat_read(hourly, ledger, sample):
    ledger.save(sample("10", at=BASE))
    _, pending = check(hourly, ledger, sample("10", at=BASE + 60 * MIN))
    assert pending.status == "unchanged"
    alerts, rate = check(hourly, ledger, sample("8.49", at=BASE + 65 * MIN))
    assert len(alerts) == 1 and rate.rate == Decimal("1.51")
    assert rate.gap_minutes == 65


@pytest.mark.parametrize("middle,status", [(14, "ok"), (10, "offline")])
def test_no_spike_across_credit_or_bad_point(hourly, ledger, sample, middle, status):
    ledger.save(sample(10, at=BASE))
    ledger.save(sample(middle, status=status, at=BASE + 50 * MIN))
    alerts, rate = check(hourly, ledger, sample(7, at=BASE + 60 * MIN))
    assert not alerts and not rate.usable


def test_two_cycles_in_less_than_90_minutes_are_not_one_spike(hourly, ledger, sample):
    ledger.save(sample(10, at=BASE - 5 * MIN))
    alerts, rate = check(hourly, ledger, sample(7, at=BASE + 60 * MIN))
    assert not alerts and not rate.usable


def test_forecast_until_does_not_drift_on_repeated_reads(hourly, ledger, sample):
    for h in range(25):
        item = sample(16 - Decimal("0.5") * h, at=BASE + 60 * h * MIN)
        ledger.save(item)
    at = item.fetched_at
    first = runtime_forecast(ledger, "sample", item.amount, at, cfg=hourly)
    later = sample(4, at=at + 30 * MIN)
    ledger.save(later)
    second = runtime_forecast(ledger, "sample", later.amount, later.fetched_at, cfg=hourly)
    assert first.average == second.average == Decimal("12")
    assert second.usage.coverage_seconds == 86400
    assert first.mail_until(at) == second.mail_until(later.fetched_at) == "12-24 16:39"
    assert second.display_minutes() == 449
    assert second.time_left[1] == build_digest(hourly, ledger, later)["runtime"]["hours"] == 7.5
    ledger.meta_set("watch:hourly_meter", "1")
    app = create_app(database=ledger.path, room_code="sample", interval_minutes=60,
                     clock=lambda: later.fetched_at).test_client()
    assert app.get("/api/electricity").json["insights"]["runtimeMinutes"] == 449
    assert app.get("/api/dashboard").json["balance"]["runtime_until"] == "2026-12-24T16:39:00+08:00"


def test_forecast_ignores_missing_cycles_and_recharge(hourly, ledger, sample):
    for h in range(25):
        if h == 5:
            continue
        amount = Decimal("20") - Decimal("0.25") * h + (5 if h >= 10 else 0)
        item = sample(amount, at=BASE + 60 * h * MIN)
        ledger.save(item)
    result = runtime_forecast(ledger, "sample", item.amount, item.fetched_at, cfg=hourly)
    assert result.average == Decimal("6")
    assert result.usage.coverage_seconds == 21 * 3600


def test_profile_uses_whole_hours_instead_of_intermediate_zeros(hourly, ledger, sample):
    for minute in range(0, 391, 10):
        amount = 10 - Decimal("0.5") * (minute // 60)
        item = sample(amount, at=BASE + minute * MIN)
        ledger.save(item)
    estimate = estimate_time_to_empty(ledger, "sample", item.amount, item.fetched_at, hourly)
    assert estimate.intervals == 6
    assert estimate.rate_recent == pytest.approx(0.5)
    assert estimate.hours_p50 == pytest.approx(13.483, abs=0.001)


def test_recharge_rate_hold_needs_two_updates_not_two_polls(hourly, ledger, sample):
    for h in range(25):
        ledger.save(sample(16 - Decimal("0.5") * h, at=BASE + 60 * h * MIN))
    for minute, amount in [(5, 10), (30, 10), (60, 9.5), (70, 9.5), (120, 9)]:
        item = sample(amount, at=BASE + (1440 + minute) * MIN)
        ledger.save(item)
        forecast = runtime_forecast(ledger, "sample", item.amount, item.fetched_at, cfg=hourly)
        assert forecast.reason == ("BALANCE_RISE" if minute < 120 else "SHORT_WINDOW")
        assert forecast.average == 12


@pytest.mark.parametrize("amount,minutes", [("0.60", 119), ("5.40", 1559)])
def test_forecast_prices_future_hours_at_matching_time_of_day(hourly, ledger, sample, amount, minutes):
    # 08:39 后 12 个小时各 0.30，其余各 0.10。每天 4.80，0.60 可用两小时。
    value = Decimal(amount) + Decimal("4.80") * 7
    for h in range(169):
        if h:
            value -= Decimal("0.30") if (h - 1) % 24 < 12 else Decimal("0.10")
        item = sample(value, at=BASE + 60 * h * MIN)
        ledger.save(item)
    result = runtime_forecast(ledger, "sample", value, item.fetched_at, cfg=hourly)
    assert result.average == Decimal("4.80")
    assert result.display_minutes() == minutes
    assert "分时" in result.note
    assert result.mail_until(item.fetched_at).endswith("10:39")


def test_late_repeat_preserves_last_observed_cycle_rate_without_alert(hourly, ledger, sample):
    ledger.save(sample(10, at=BASE))
    ledger.save(sample(8, at=BASE + 60 * MIN))
    alerts, rate = check(hourly, ledger, sample(8, at=BASE + 110 * MIN))
    assert not alerts and rate.rate == 2 and rate.gap_minutes == 60


def test_pending_recheck_does_not_grant_an_extra_hour(hourly, ledger, sample):
    for h in range(25):
        item = sample(16 - Decimal("0.5") * h, at=BASE + 60 * h * MIN)
        ledger.save(item)
    pending = sample(4, at=item.fetched_at + 65 * MIN)
    ledger.save(pending)
    forecast = runtime_forecast(ledger, "sample", pending.amount, pending.fetched_at, cfg=hourly)
    assert forecast.mail_until(pending.fetched_at) == "12-24 16:39"
    assert forecast.source_seconds == 24 * 3600
    confirmed = sample(4, at=pending.fetched_at + 5 * MIN)
    ledger.save(confirmed)
    forecast = runtime_forecast(ledger, "sample", confirmed.amount, confirmed.fetched_at, cfg=hourly)
    assert forecast.source_seconds == 24 * 3600
