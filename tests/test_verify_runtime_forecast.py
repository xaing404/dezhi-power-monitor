"""Independent reference labels and production replay on an isolated meter."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import pytest


START = datetime(2026, 12, 1, 0, 45, tzinfo=timezone(timedelta(hours=8)))
HOUR = timedelta(hours=1)


@pytest.mark.parametrize("field,bad", [
    ("mae_h", 1.81), ("p90_late_h", 3.01), ("on_time_pct", 89.99),
    ("count", 99), ("no_prediction", 1), ("post_mae", 2.01),
])
def test_acceptance_rejects_worse_tail_missing_predictions_and_late_advice(field, bad):
    from scripts.verify_runtime_forecast import acceptance_errors
    from copy import deepcopy
    row = {"paired": 100, "excluded": {}, "current": {"mae_h": 1.8, "p90_late_h": 3},
           "baseline": {"mae_h": 2, "p90_late_h": 2.5},
           "recharge": {"count": 100, "on_time_pct": 90}}
    data = {"all": {"low": row}, "post": {"low": deepcopy(row)}}
    assert not acceptance_errors(data)
    if field == "post_mae":
        data["post"]["low"]["current"]["mae_h"] = bad
    elif field == "no_prediction":
        row["excluded"][field] = bad
    else:
        target = row["current"] if field in row["current"] else row["recharge"]
        target[field] = bad
    assert acceptance_errors(data)


def test_replay_uses_first_debit_and_future_settled_amount(ledger, sample, capsys):
    from scripts.verify_runtime_forecast import main

    for i in range(172):
        if i == 169:
            # A :45 repeat doesn't settle this hour. The :50 observation does.
            ledger.save(sample("13.20", at=START + i * HOUR))
        ledger.save(sample(Decimal(30) - Decimal(i) / 10,
                           at=START + i * HOUR + timedelta(minutes=5 if i == 169 else 0)))
    original = ledger.path.read_bytes()
    split = START.replace(minute=38, second=59) + 169 * HOUR
    assert main(["--db", str(ledger.path), "--split", split.isoformat(), "--json",
                 "--baseline-root", str(Path(__file__).resolve().parents[1])]) == 0
    raw = capsys.readouterr().out
    assert "sample" not in raw and str(ledger.path) not in raw
    data = json.loads(raw)
    result = data["all"]["0.30"]
    assert result["origins"] == 4 and result["paired"] == 1
    assert result["current"]["mae_h"] == result["baseline"]["mae_h"] == 0
    assert data["pre"]["0.30"]["excluded"] == {"split": 1}
    assert data["post"]["0.30"]["excluded"] == {"end": 3}
    assert data["all"]["15"]["current"]["mae_h"] is None
    assert ledger.path.read_bytes() == original


def test_subhour_reference_starts_when_new_balance_was_seen():
    from scripts.verify_runtime_forecast import charges, target

    rows = [dict(_ts=START, amount="10"), dict(_ts=START + HOUR, amount="10"),
            dict(_ts=START + HOUR + timedelta(minutes=5), amount="9.9"),
            dict(_ts=START + 2 * HOUR, amount="9.5")]
    series = charges(rows)
    origin = series[0]
    assert origin.at == START + HOUR + timedelta(minutes=5)
    # Half the next hour, less 11 minutes and 1 second already elapsed.
    minutes, reason = target(series, 0, Decimal("0.2"))
    assert reason is None
    assert float(minutes) == pytest.approx(19 - 1 / 60)
    assert target(series, 0, Decimal("0.01"))[1] == "elapsed"


def test_corrected_dropout_does_not_create_early_exhaustion():
    from scripts.verify_runtime_forecast import charges, target

    rows = [dict(_ts=START + i * HOUR, amount=v)
            for i, v in enumerate(["11", "10", "0", "9.99"])]
    assert target(charges(rows), 0, Decimal("3")) == (None, "invalid")


def test_even_unbounded_forecast_reads_stop_at_the_origin(ledger, sample, monkeypatch):
    from scripts import verify_runtime_forecast as replay

    for i in range(173):
        ledger.save(sample(Decimal(30) - Decimal(i) / 10, at=START + i * HOUR))
    actual = replay.summary.runtime_forecast

    def guarded(store, code, balance, at, **kwargs):
        assert replay.parse_ts(store.last(code)["fetched_at"]) == at
        return actual(store, code, balance, at, **kwargs)

    monkeypatch.setattr(replay.summary, "runtime_forecast", guarded)
    result = replay.verify(ledger.path, START + 170 * HOUR)
    assert result["all"]["0.30"]["paired"] == 2


@pytest.mark.parametrize("offset,value,status,reason", [
    (2, "12", "normal", "recharge"), (2, "9.5", "offline", "invalid"),
    (3, "9.5", "normal", "gap"), (2, "9.9", "normal", "unconfirmed"),
])
def test_label_never_bridges_bad_evidence(offset, value, status, reason):
    from scripts.verify_runtime_forecast import charges, target

    rows = [dict(_ts=START, amount="10"), dict(_ts=START + HOUR, amount="9.9"),
            dict(_ts=START + offset * HOUR, amount=value, status=status)]
    assert target(charges(rows), 0, Decimal("0.1")) == (None, reason)


def test_paired_metrics_report_signed_overestimation_and_early_recharge():
    from scripts.verify_runtime_forecast import summarize

    rows = [(60, 120, 0, 60), (120, 60, 150, 240)]
    # Each row gives actual, current, suggested recharge and baseline in minutes.
    result = summarize(rows, {})
    assert result["current"] == {"mae_h": 1.0, "over_pct": 50.0, "p90_late_h": 1.0}
    assert result["baseline"]["mae_h"] == 1.0
    assert result["recharge"]["on_time_pct"] == 50.0
    assert result["recharge"]["lead_h"] == 0.25


def test_single_version_and_invalid_room_selection(ledger, sample):
    from scripts.verify_runtime_forecast import verify

    for i in range(173):
        ledger.save(sample(Decimal(30) - Decimal(i) / 10, at=START + i * HOUR))
    data = verify(ledger.path, START + 169 * HOUR)
    assert "baseline" not in data["all"]["0.30"]
    assert data["all"]["0.30"]["paired"] == 2
    second = sample("1", at=START)
    second.room.room_code = "different"
    ledger.save(second)
    with pytest.raises(ValueError, match="单房间"):
        verify(ledger.path, START + 169 * HOUR)
