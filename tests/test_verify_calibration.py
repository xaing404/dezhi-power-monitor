"""Offline replay must score the displayed dates, including slow and missing ranges."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest


START = datetime(2026, 12, 1, 0, 45, tzinfo=timezone(timedelta(hours=8)))
HOUR = timedelta(hours=1)


def test_scores_both_predictions_and_advice_on_the_same_origins():
    from scripts.verify_calibration import Match, report

    # The first actual exhaustion is exactly on the upper endpoint, the second
    # one precedes an asymmetric range. No range is available for the third.
    rows = [
        Match(START, 60, 180, 90, 80, 60, {
            "earliest": "2026-12-01T00:50:00+08:00", "latest": "2026-12-01T01:45:00+08:00",
            "source": "replay",
        }),
        Match(START, 120, 30, 150, 130, 121, {
            "earliest": "2026-12-01T03:00:00+08:00", "latest": "2026-12-01T06:00:00+08:00",
            "source": "scenario",
        }),
        Match(START, 90, 90, 90, 0, 30, None),
    ]
    result = report(rows, {"recharge": 2})
    assert result["origins"] == 5 and result["paired"] == 3 and result["changed"] == 2
    assert result["baseline"]["mae_h"] == 1.1667
    assert result["current"]["mae_h"] == 0.3333
    assert result["baseline"]["p90_late_h"] == 2
    assert result["current"]["p90_late_h"] == 0.5
    assert result["baseline_recharge"]["on_time_pct"] == 33.33
    assert result["recharge"]["on_time_pct"] == 66.67
    band = result["range"]
    assert (band["count"], band["missing"], band["coverage_pct"]) == (2, 1, 50)
    assert band["by_source"]["scenario"]["coverage_pct"] == 0
    assert band["by_source"]["replay"]["coverage_pct"] == 100


def test_unscored_origins_do_not_create_zero_error_or_perfect_coverage():
    from scripts.verify_calibration import report

    empty = report([], {"end": 4})
    assert empty["origins"] == 4
    assert empty["baseline"]["mae_h"] is None and empty["current"]["mae_h"] is None
    assert empty["current"]["p90_abs_h"] is None
    assert empty["range"]["coverage_pct"] is None
    assert empty["recharge"]["on_time_pct"] is None


def test_absolute_error_includes_early_predictions_that_late_risk_ignores():
    from scripts.verify_calibration import Match, report

    rows = [Match(START, 180, 60, 120, None, None, None) for _ in range(9)]
    rows.append(Match(START, 180, 300, 360, None, None, None))
    result = report(rows, {})
    assert result["baseline"]["p90_abs_h"] == 2
    assert result["current"]["p90_abs_h"] == 1
    assert result["current"]["p90_late_h"] == 0


def test_range_sources_are_validated_not_echoed():
    from scripts.verify_calibration import Match, report

    with pytest.raises(ValueError):
        report([Match(START, 60, 60, 60, 0, 0, {
            "earliest": START.isoformat(), "latest": (START + HOUR).isoformat(),
            "source": "not-a-public-source",
        })], {})


def test_cli_snapshot_is_unchanged_and_split_censors_future_labels(ledger, sample, capsys):
    from scripts.verify_calibration import main

    # Exactly one origin covers 0.30. The 169th cycle first returned the old
    # balance; the first observed debit was five minutes later.
    for i in range(172):
        if i == 169:
            ledger.save(sample("13.20", at=START + i * HOUR))
        ledger.save(sample(Decimal(30) - Decimal(i) / 10,
                           at=START + i * HOUR + timedelta(minutes=5 if i == 169 else 0)))
    before = ledger.path.read_bytes()
    split = START + 169 * HOUR
    assert main(["--db", str(ledger.path), "--split", split.isoformat(), "--json"]) == 0
    raw = capsys.readouterr().out
    assert '"sample"' not in raw and str(ledger.path) not in raw
    data = json.loads(raw)
    low = data["all"]["low"]
    assert (low["origins"], low["paired"]) == (12, 1)
    assert low["baseline"]["mae_h"] == low["current"]["mae_h"] == 0
    assert low["recharge"]["on_time_pct"] == 100
    assert data["all"]["5"]["current"]["mae_h"] is None
    assert data["pre"]["0.30"]["excluded"] == {"split": 1}
    assert data["post"]["0.30"]["excluded"] == {"end": 3}
    assert ledger.path.read_bytes() == before


def test_future_rows_and_post_hoc_matches_never_visible(ledger, sample):
    from dezhi.dashboard import DashboardStore
    from dezhi.store import parse_ts
    from scripts.verify_calibration import origins
    from scripts.verify_runtime_forecast import charges

    ledger.save(sample("20", at=START))
    for i in (167, 168, 169):
        ledger.save(sample(Decimal(30) - Decimal(i) / 10, at=START + i * HOUR))
    rows = ledger.readings_between("sample", START, START + 169 * HOUR)
    # Cold-start evaluation must not inherit retrospective matches from the snapshot.
    with ledger._conn() as conn:
        conn.execute("DROP TABLE IF EXISTS forecast_log")
        conn.execute("CREATE TABLE forecast_log(matched_at TEXT)")
        conn.execute("INSERT INTO forecast_log VALUES (?)", ((START + 170 * HOUR).isoformat(),))
    with DashboardStore(ledger.path).snapshot() as store:
        visible = []
        for _, origin in origins(store, rows[0]["_ts"], charges(rows)):
            assert not store.connection.execute("SELECT 1 FROM forecast_log").fetchone()
            visible.append(parse_ts(store.last("sample")["fetched_at"]))
            assert visible[-1] == origin.at
        assert visible == [START + 168 * HOUR, START + 169 * HOUR]


def test_mixed_rooms_are_refused_even_with_no_comparable_origins(ledger, sample):
    from scripts.verify_calibration import verify

    ledger.save(sample("20", at=START))
    other = sample("5", at=START)
    other.room.room_code = "fixture-second"
    ledger.save(other)
    with pytest.raises(ValueError, match="单房间"):
        verify(ledger.path)
