"""用临时单宿舍库验证实际扣费和预测的时间配对。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from dezhi.store import ReadingStore


EDGE = datetime(2026, 12, 25, 0, 38, 59, tzinfo=timezone(timedelta(hours=8)))
AT = EDGE + timedelta(seconds=361)
H = timedelta(hours=1)
M = timedelta(minutes=1)


def estimate(*, elapsed=361, cost=".10", minutes="100", **changes):
    fields = dict(raw_minutes=D(minutes), base_minutes=D(110), factor=D("1.10"),
                  expected_cost=D(cost), elapsed_seconds=elapsed, reason="ROLLING",
                  stale=False, past_estimate=False, usage=SimpleNamespace(suspect_intervals=0))
    return SimpleNamespace(**dict(fields, **changes))


def save(ledger, sample, at, amount, forecast=None, code="sample", **kwargs):
    from dezhi.forecast_log import record_forecast
    reading = sample(amount, at=at, **kwargs)
    reading.room.room_code = code
    ledger.save(reading)
    record_forecast(ledger, code, D(amount), at, forecast, max_gap=3 * H)


def entries(store):
    with store._conn() as c:
        return [dict(r) for r in c.execute("select * from forecast_log order by sampled_at")]


def test_new_database_has_empty_forecast_history(ledger):
    assert entries(ledger) == []


def test_next_settled_hour_records_adjusted_error_once_per_forecast(ledger, sample):
    from dezhi.forecast_log import matched_predictions
    save(ledger, sample, AT, "10", estimate())
    save(ledger, sample, AT, "10", estimate(cost=".12"))  # 同秒重复不能改写原预测
    save(ledger, sample, AT + M, "10", estimate(elapsed=421, cost=".12"))
    save(ledger, sample, AT + H, "10", estimate(elapsed=3961))
    assert [r["status"] for r in entries(ledger)] == ["pending"] * 3
    later = AT + H + 5 * M
    save(ReadingStore(ledger.path), sample, later, "9.85")
    rows = entries(ledger)
    assert [D(r["actual_cost"]) for r in rows] == [D(".15")] * 3
    assert [D(r["error"]) for r in rows] == [D(".04"), D(".018"), D(".04")]
    assert D(rows[0]["minutes"]) == 100 and D(rows[0]["base_minutes"]) == 110
    assert matched_predictions(ledger, "sample", EDGE, later - M) == {}
    assert matched_predictions(ledger, "sample", EDGE, later) == {EDGE: D(".10")}
    assert matched_predictions(ledger, "other", EDGE, later) == {}
    assert matched_predictions(ledger, "sample", EDGE + M, later) == {}


def test_zero_is_evidence_only_after_recheck(ledger, sample):
    save(ledger, sample, AT, "10", estimate())
    save(ledger, sample, AT + H, "10")
    assert entries(ledger)[0]["actual_cost"] is None
    save(ledger, sample, AT + H + 5 * M, "10")
    assert D(entries(ledger)[0]["error"]) == D("-.11")


@pytest.mark.parametrize("future,reason", [
    ([(H, "12")], "recharge"),
    ([(2 * H, "9")], "gap"),
    ([(H, "10"), (2 * H, "9.9")], "unconfirmed"),
    ([(H, "4"), (2 * H, "10")], "suspect"),
])
def test_no_calibration_after_bad_interval(ledger, sample, future, reason):
    from dezhi.forecast_log import matched_predictions
    save(ledger, sample, AT, "10", estimate())
    for delay, amount in future:
        save(ledger, sample, AT + delay, amount)
    row, = entries(ledger)
    assert row["status"] == reason and row["actual_cost"] is None
    assert matched_predictions(ledger, "sample", EDGE, AT + 3 * H) == {}


def test_bad_reading_or_conflict_invalidates_calibration(ledger, sample):
    from dezhi.forecast_log import matched_predictions
    save(ledger, sample, AT, "10", estimate())
    save(ledger, sample, AT + H, "9.90", estimate())
    save(ledger, sample, AT + H, "9.89", estimate())
    assert all(r["status"] == "conflict" for r in entries(ledger))
    assert matched_predictions(ledger, "sample", EDGE, AT + H) == {}
    save(ledger, sample, AT + 2 * H, "9.80", estimate())
    save(ledger, sample, AT + 3 * H, "9.70", status="offline")
    assert entries(ledger)[-1]["status"] == "invalid"


def test_read_only_legacy_and_purge(ledger, sample):
    from dezhi.forecast_log import depletion_errors, matched_predictions, record_forecast
    save(ledger, sample, AT, "10", estimate())
    ro = ReadingStore(ledger.path, readonly=True)
    record_forecast(ro, "sample", D("10"), AT + M, estimate(), max_gap=3 * H)
    assert len(entries(ro)) == 1
    ledger.purge(days=1, now=AT + 25 * H, vacuum=False)
    assert entries(ro) == []
    with ledger._conn() as c:
        c.execute("DROP TABLE forecast_log")
    assert matched_predictions(ro, "sample", EDGE, AT + H) == {}
    assert depletion_errors(ro, "sample", AT + H, D("100")) == []


def test_depletion_uses_interpolated_crossing_and_known_at_time(ledger, sample):
    from dezhi.forecast_log import depletion_errors
    # 00:39 起算，01:39 余额 0.1，02:39 余额 -0.1。插值交点 02:09。
    start = EDGE + 6 * M
    save(ledger, sample, start, ".20", estimate(elapsed=360, minutes="100"))
    save(ledger, sample, start + M, ".20", estimate(elapsed=420, minutes="99"))
    save(ledger, sample, start + H, ".10", estimate(elapsed=360, minutes="23"))
    save(ledger, sample, start + 2 * H, "-.10")
    end = start + 2 * H
    assert depletion_errors(ledger, "sample", end, D("100")) == [D("16")]
    assert depletion_errors(ledger, "sample", end, D("23")) == [D("-1")]
    assert depletion_errors(ledger, "sample", end - M, D("100")) == []
    assert depletion_errors(ledger, "other", end, D("100")) == []
    assert depletion_errors(ledger, "sample", end + 24 * 91 * H, D("100")) == []


def test_recharge_prevents_using_later_depletion(ledger, sample):
    from dezhi.forecast_log import depletion_errors
    save(ledger, sample, AT, ".20", estimate())
    save(ledger, sample, AT + H, ".40")
    save(ledger, sample, AT + 2 * H, "0")
    assert depletion_errors(ledger, "sample", AT + 2 * H, D("100")) == []


def test_terminal_supplement_changes_interpolated_error_but_not_future_cycles(ledger, sample):
    from dezhi.forecast_log import depletion_errors
    start = EDGE + 6 * M
    save(ledger, sample, start, ".10", estimate(elapsed=360, minutes="50"))
    save(ledger, sample, start + H, "0")
    assert depletion_errors(ledger, "sample", start + H, D("50")) == [D("-4")]
    # 该次扣费补足到 0.2，过零点从整点移到半小时。
    save(ledger, sample, start + H + 5 * M, "-.10")
    assert depletion_errors(ledger, "sample", start + H + 5 * M, D("50")) == [D("26")]
    save(ledger, sample, start + 2 * H, "-.20")
    assert depletion_errors(ledger, "sample", start + 2 * H, D("50")) == [D("26")]


def test_conflict_masks_both_affected_hours_only_when_visible(ledger, sample):
    from dezhi.dashboard import DashboardStore
    from dezhi.forecast_log import conflicted_hours
    save(ledger, sample, AT, "1")
    save(ledger, sample, AT + H, ".75")
    save(ledger, sample, AT + H, ".7")
    with DashboardStore(ledger.path).snapshot() as snap:
        assert conflicted_hours(snap, "sample", EDGE, AT + H - M) == set()
        assert conflicted_hours(snap, "sample", EDGE, AT + H) == {EDGE, EDGE + H}
        assert conflicted_hours(snap, "sample", EDGE + H, AT + H) == {EDGE + H}
        assert conflicted_hours(snap, "other", EDGE, AT + H) == set()
    with ledger._conn() as conn:
        conn.execute("drop table reading_conflicts")
    assert conflicted_hours(ledger, "sample", EDGE, AT + H) == set()


@pytest.mark.parametrize("corrected", ["-.95", "-5", "8"])
def test_same_cycle_revision_clears_unusable_prior_depletion(ledger, sample, corrected):
    from dezhi.forecast_log import depletion_errors
    save(ledger, sample, AT - H, ".15", estimate(minutes="100"))
    save(ledger, sample, AT, ".05", estimate(minutes="50"))
    save(ledger, sample, AT + H, "0")
    assert len(depletion_errors(ledger, "sample", AT + H, D("50"))) == 1
    end = AT + H + M
    save(ledger, sample, end, corrected)
    # 补扣将交点推到采样之前，或同周期出现大跳变、充值时，不得保留旧误差。
    assert depletion_errors(ledger, "sample", end, D("50")) == []
    older = depletion_errors(ledger, "sample", end, D("100"))
    if corrected == "-.95":
        # 120 分钟减去 6 分 01 秒采集延迟、57 分钟过零后的费用。
        assert len(older) == 1 and 43 < older[0] < D("43.02")
    else:
        assert older == []


def test_late_charge_within_origin_hour_uses_revised_forecast(ledger, sample):
    from dezhi.forecast_log import matched_predictions
    save(ledger, sample, AT, "10", estimate(cost=".10"))
    save(ledger, sample, AT + 5 * M, "9.90", estimate(elapsed=661, cost=".12"))
    save(ledger, sample, AT + H, "9.70")
    assert entries(ledger)[0]["status"] == "revised"
    assert matched_predictions(ledger, "sample", EDGE, AT + H) == {EDGE: D(".12")}


def test_target_recalculated_until_stable_and_canceled_on_recharge(ledger, sample):
    from dezhi.forecast_log import matched_predictions
    save(ledger, sample, AT, "10", estimate())
    save(ledger, sample, AT + H, "9.91")
    save(ledger, sample, AT + H + M, "9.80")
    assert D(entries(ledger)[0]["actual_cost"]) == D(".20")
    save(ledger, sample, AT + H + 2 * M, "10.50")
    assert entries(ledger)[0]["status"] == "recharge"
    assert matched_predictions(ledger, "sample", EDGE, AT + H + 2 * M) == {}


def test_large_drop_stays_pending_until_following_period(ledger, sample):
    from dezhi.forecast_log import matched_predictions
    save(ledger, sample, AT, "10", estimate())
    save(ledger, sample, AT + H, "4")
    assert entries(ledger)[0]["status"] == "pending"
    save(ledger, sample, AT + 2 * H, "3.9")
    assert matched_predictions(ledger, "sample", EDGE, AT + H) == {}
    assert matched_predictions(ledger, "sample", EDGE, AT + 2 * H) == {EDGE: D(".10")}


@pytest.mark.parametrize("invalid", [estimate(stale=True), estimate(usage=SimpleNamespace(suspect_intervals=1)),
                                     estimate(past_estimate=True), estimate(minutes="0")])
def test_ineligible_forecast_still_settles_last_prediction(ledger, sample, invalid):
    save(ledger, sample, AT, "10", estimate())
    save(ledger, sample, AT + H, "9.90", invalid)
    row, = entries(ledger)
    assert row["status"] == "matched"
