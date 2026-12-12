from datetime import timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

import cli
from dezhi import runtime, stats, summary
from dezhi.alert import AlertPolicy
from dezhi.charts import build_balance_chart, build_charts, build_compact_balance_chart
from dezhi.config import load_config
from dezhi.dashboard import DashboardStore, dashboard_data, electricity_data
from dezhi.notify import render_spike, render_weekly_summary
from dezhi.service import DezhiService
from dezhi.store import ReadingStore
from scripts.backtest_runtime import backtest


def insert(store, rows):
    with store._conn() as conn:
        conn.executemany("INSERT INTO readings(room_code,amount,unit,status,fetched_at) "
                         "VALUES ('sample',?,?,?,?)", [
                             (str(v), unit, state, stamp.isoformat())
                             for stamp, v, unit, state in rows
                         ])


def hourly(store, end, hours=168, *, skip=()):
    insert(store, [(end - timedelta(hours=h), Decimal(1) + Decimal(h) / 10, "CNY", None)
                   for h in range(hours + 1) if h not in skip])


@pytest.mark.parametrize("days", [3, 7])
def test_staggered_deductions_profile_sum_and_projection(review_cfg, ledger, instant, days):
    end = instant.replace(hour=0)
    value = days + 1
    rows = []
    for i in range(24 * days + 1):
        if i and (i - 1) % 24 == (i - 1) // 24:
            value -= 1
        rows.append((end - timedelta(hours=days * 24 - i), value, "CNY", None))
    insert(ledger, rows)
    prep = runtime._prepare(ledger, "sample", end, runtime.settings(review_cfg))
    assert sum(prep.profile) == pytest.approx(1)
    assert min(prep.profile) >= 0
    assert runtime.projected_spend(prep, end, 24) == pytest.approx(1)
    estimate = runtime.estimate_time_to_empty(ledger, "sample", 1, end, review_cfg)
    assert 0 < estimate.hours_p50 <= 24.01
    assert not estimate.truncated


@pytest.mark.parametrize("first", ["1.6", "7.6"])
def test_recent_left_edge_excludes_prior_hour(review_cfg, ledger, instant, first):
    hourly(ledger, instant, hours=6)
    insert(ledger, [(instant - timedelta(hours=7), first, "CNY", None)])
    est = runtime.estimate_time_to_empty(ledger, "sample", 1, instant, review_cfg)
    assert (est.samples, est.method) == (6, "recent")
    assert est.hours_p50 == pytest.approx(10)


@pytest.mark.parametrize("start", [3, 17])
def test_missing_hours_are_not_zero_usage(review_cfg, ledger, instant, start):
    end = instant.replace(hour=12)
    skip = [h for h in range(169) if start < (end - timedelta(hours=h)).hour < start + 4]
    hourly(ledger, end, skip=skip)
    est = runtime.estimate_time_to_empty(ledger, "sample", 1, end, review_cfg)
    assert est.coverage_hours == pytest.approx(140)
    assert est.hours_p50 == pytest.approx(10, abs=0.01)
    assert summary.runtime_daily_average(summary.runtime_window(ledger, "sample", 7, end)) == Decimal("2.40")


@pytest.mark.parametrize("amount,unit,status", [
    ("NaN", "CNY", None), ("Infinity", "CNY", None), ("0", "CNY", "offline"),
    ("10", "CNY", "离线"), ("1.3", "kWh", None),
])
def test_corrupt_neighbors_break_both_sides(review_cfg, ledger, sample, instant, amount, unit, status):
    hourly(ledger, instant, skip=[1])
    insert(ledger, [(instant - timedelta(hours=1), amount, unit, status)])
    current = sample(1)
    usage = summary.runtime_window(ledger, "sample", 7, instant)
    assert usage.invalid_samples == 1 and usage.coverage_seconds == 166 * 3600
    assert usage.spend == Decimal("16.60")
    assert not stats.hourly_rate(ledger, "sample").usable
    report = summary.build_daily_summary(ledger, current, cfg=review_cfg)
    assert report["hours_left"] == 10
    est = runtime.estimate_time_to_empty(ledger, "sample", Decimal("1"), instant, review_cfg)
    assert est.hours_p50 == pytest.approx(10)
    decisions, rate = cli.check_reading(SimpleNamespace(store=ledger), review_cfg,
                                        AlertPolicy(review_cfg, ledger), current)
    assert decisions[0].notify and not rate.usable


@pytest.mark.parametrize("mode", ["on", "off", '"on"', '"off"'])
def test_yaml_mode(tmp_path, mode, monkeypatch):
    conf = tmp_path / "minimal.yaml"
    monkeypatch.setenv("DEZHI_ENV_FILE", str(tmp_path / "absent"))
    conf.write_text(f"stats:\n  runtime:\n    mode: {mode}\n")
    assert runtime.settings(load_config(conf))["mode"] == mode.strip('"')


def test_midnight_split_conserves_spend(ledger, instant):
    end = instant.replace(hour=0, minute=15)
    rows = []
    amount = 9
    for step in range(337):
        stamp = end - timedelta(minutes=30 * (336 - step))
        if step and stamp.hour == 0 and stamp.minute == 15:
            amount -= 1
        rows.append((stamp, amount, "CNY", None))
    insert(ledger, rows)
    series = stats.daily_series(ledger, "sample", now=end)
    assert all(d.spend == 1 for d in series[:-1])
    assert series[-1].spend == Decimal("0.5")
    assert stats.summarize_days(series)["avg"] == 1
    assert summary.runtime_window(ledger, "sample", 7, end).spend == 7


@pytest.mark.parametrize("hours", [24, 168])
def test_two_hour_current_window_has_no_comparison(ledger, instant, sample, hours):
    hourly(ledger, instant, hours=hours * 2, skip=range(3, hours))
    if hours == 24:
        report = summary.build_daily_summary(ledger, sample(1))
        assert report["delta_prev_pct"] is None and report["delta_prev"] is None
    else:
        report = summary.build_weekly_summary(ledger, sample(1))
        assert report["delta_pct"] is None and report["delta"] is None
        _, body, html = render_weekly_summary(report)
        assert "下降" not in body + html
    assert report["prev_usage"]["sufficient"] and not report["usage"]["sufficient"]


def test_non_currency_and_gap_cannot_create_zero(ledger, instant, sample):
    ledger.save(sample(5, hours=-7))
    ledger.save(sample(3, hours=-1))
    ledger.save(sample(8))
    usage = ledger.window_usage("sample", instant - timedelta(hours=8), instant)
    assert usage["spend"] is None and usage["coverage_seconds"] == 0
    assert usage["visible_drop"] == 2
    assert not summary.repeat_context(ledger, sample(8))["usage"]["sufficient"]


def test_mixed_offsets_stable_upsert_and_index(ledger, instant, sample):
    insert(ledger, [(instant.astimezone(timezone.utc), 7, "CNY", None),
                    (instant - timedelta(hours=1), 8, "CNY", None)])
    row = ledger.last("sample")
    assert Decimal(row["amount"]) == 7
    assert ledger.window_usage("sample", instant - timedelta(hours=1), instant)["spend"] == 1
    ledger.save(sample("6.995"))
    assert ledger.last("sample")["id"] == row["id"]
    with ledger._conn() as conn:
        assert conn.execute("SELECT count(*) FROM reading_conflicts").fetchone()[0] == 1
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT * FROM readings WHERE room_code=? "
                            "AND julianday(fetched_at) BETWEEN julianday(?) AND julianday(?) "
                            "ORDER BY julianday(fetched_at)", ("sample", "2026-12-01", "2026-12-09"))
        details = " ".join(row[3] for row in plan)
    assert "idx_readings_instant" in details and "TEMP B-TREE" not in details


def test_trend_ignores_future_and_counts_only_requested_window(ledger, instant, sample, review_cfg):
    insert(ledger, [(instant - timedelta(minutes=15 * i), Decimal(1) + Decimal(i) / 40, "CNY", None)
                    for i in range(673)])
    ledger.save(sample(400, hours=1))
    svc = DezhiService(review_cfg)
    result = svc.trend("sample", days=1, now=instant)
    assert result["samples"] == 97 and result["hours_left"] == 10
    assert svc.trend("sample", days=7, now=instant)["samples"] == 673


@pytest.mark.parametrize("seconds,alert", [(1799, True), (1800, False), (1801, False)])
def test_exact_spike_rate_and_unavailable_baseline(ledger, instant, sample, review_cfg, seconds, alert):
    ledger.save(sample(13, seconds=-seconds))
    ledger.save(sample(11))
    ledger.save(sample(1, hours=1))
    decisions, rate = cli.check_reading(SimpleNamespace(store=ledger), review_cfg,
                                        AlertPolicy(review_cfg, ledger), sample(11))
    assert rate.rate == Decimal("4.00")
    spikes = [d for d in decisions if d.kind == "hourly_spike"]
    assert bool(spikes) is alert
    if alert:
        assert "4.002" in spikes[0].message()
        assert cli._spike_baseline(ledger, sample(11)) is None
        assert "4.002" in render_spike(sample(11), review_cfg, rate)[1]


def test_preview_last_gap_and_rounding(ledger, instant, sample, review_cfg):
    hourly(ledger, instant, skip=[0, 1, 2, 3])
    ledger.save(sample("1.005"))
    dashboard = DashboardStore(ledger.path)
    interval = timedelta(minutes=30)
    preview = electricity_data(dashboard, "sample", instant, interval)
    assert preview["balanceCents"] == 101 and preview["insights"]["runtimeState"] == "STALE"
    data = dashboard_data(dashboard, "sample", "24h", instant, interval)
    assert data["balance"]["amount"] == data["trend"]["points"][-1]["amount"] == "1.01"
    assert "过期" in data["balance"]["runtime"]
    assert "1.01" in AlertPolicy(review_cfg, ledger).process(sample("1.005"))[0].line()


def test_recent_projection_is_bounded(ledger, instant, review_cfg):
    insert(ledger, [(instant - timedelta(hours=i), "1.99" if i == 0 else "2", "CNY", None)
                    for i in range(7)])
    est = runtime.estimate_time_to_empty(ledger, "sample", Decimal("1.99"), instant, review_cfg)
    assert est.truncated and est.hours_p50 == 720 and est.hours_cons <= 720


def test_backtest_terminal_recharge_and_shared_cohort(ledger, instant, review_cfg):
    insert(ledger, [(instant - timedelta(hours=24 - i), 121 - i if i < 24 else 100, "CNY", None)
                    for i in range(25)])
    result = backtest(ReadingStore(ledger.path, readonly=True), "sample", review_cfg,
                      days=1, step_hours=6, horizon_hours=6, now=instant)
    assert result["skipped_recharge"] == 1 and result["evaluated"] == 2
    assert result["new"]["n"] == result["paired"]["old"]["n"] == 2
    assert result["new"]["mae"] == 0 and result["new"]["availability"] == 1
    assert result["rolling"]["n"] == 0


def test_chart_breaks_and_failed_save_closes_figures(ledger, instant, monkeypatch):
    plt = pytest.importorskip("matplotlib.pyplot")
    from matplotlib.figure import Figure
    points = [(instant + timedelta(hours=i), value) for i, value in
              [(0, 10), (1, 9), (2, None), (3, 7), (7, 4), (8, 3)]]
    chart = build_compact_balance_chart(points)
    assert chart.breaks == {points[3][0], points[4][0]}
    hourly(ledger, instant)
    series = stats.daily_series(ledger, "sample", now=instant, unit_price=Decimal("0.55"))
    baseline = plt.get_fignums()

    def fail(*args, **kwargs):
        raise OSError("save failed")

    monkeypatch.setattr(Figure, "savefig", fail)
    for fn, data in [(build_charts, series), (build_balance_chart, points)]:
        with pytest.raises(OSError):
            fn(data)
        assert plt.get_fignums() == baseline


def test_invalid_profiles_cannot_produce_horizon_bound(instant, review_cfg):
    settings = runtime.settings(review_cfg)
    for weights in ([0.0] * 24, [1.0] * 24, [float("nan")] * 24, [-1, 2] + [0] * 22):
        assert runtime._time_to_empty(1, instant, 1, weights, 1, settings) == (None, False)
