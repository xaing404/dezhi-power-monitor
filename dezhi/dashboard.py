"""Read-only queries and display values for the local dashboard."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from itertools import groupby, pairwise
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

from .models import BalanceReading, Room, cents, number, row_amount
from .store import ReadingStore, _iso, parse_ts
from .summary import MIN_COVERAGE_RATIO, build_daily_summary, runtime_max_gap_minutes

RANGES = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}
TREND_BUCKETS = 720
BEIJING = ZoneInfo("Asia/Shanghai")
ELECTRICITY_HISTORY = timedelta(days=7)
ELECTRICITY_HORIZON_MINUTES = 30 * 24 * 60
ALERT_TYPES = {
    "balance_low": "余额偏低",
    "balance_critical": "余额告警",
    "balance_repeat": "低余额重复提醒",
    "balance_recovered": "余额恢复",
    "hourly_spike": "短时高耗",
    **{f"balance_level_{level}": f"{level} 级余额预警" for level in range(1, 5)},
}
ALERT_STATES = {"sent": "已触发", "deferred": "待处理", "cancelled": "已撤销"}


@dataclass(frozen=True)
class TrendPoint:
    at: datetime
    amount: Decimal
    break_before: bool


class DashboardStore:
    """Open the shared database without creating a file or migrating it."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def snapshot(self) -> Iterator[DashboardSnapshot]:
        connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN")
            yield DashboardSnapshot(connection)
        finally:
            connection.close()


class DashboardSnapshot(ReadingStore):
    """Reuse the window calculation within the same read transaction."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.columns = {row["name"] for row in connection.execute("PRAGMA table_info(readings)")}
        # Historical balance-only databases do not have a unit column.
        self.breaks: set[datetime] = set()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        yield self.connection

    def electricity_samples(
        self, room_code: str, now: datetime, max_gap: timedelta,
    ) -> list[tuple[datetime, Decimal]]:
        if not {"room_code", "amount", "fetched_at"} <= self.columns:
            return []
        rows = self.connection.execute(
            """SELECT * FROM readings WHERE room_code=? AND julianday(fetched_at)<=julianday(?)
               ORDER BY julianday(fetched_at) DESC""", (room_code, _iso(now)),
        )
        # 在第一个有效读数定位末周。表达式索引允许流式倒序扫描，遇下界立即停止。
        samples: dict[datetime, Decimal] = {}
        oldest = newer = None
        for row in rows:
            stamp = parse_ts(row["fetched_at"])
            if stamp is None or stamp > now:
                continue
            if oldest is not None and stamp < oldest:
                break
            amount = row_amount(dict(row))
            if amount is None:
                if newer:
                    self.breaks.add(newer)
                continue
            if oldest is None:
                oldest = stamp - ELECTRICITY_HISTORY - max_gap
            newer = stamp.astimezone(BEIJING)
            samples.setdefault(newer, amount)
        return sorted(samples.items())

    def first_sample(self, room_code: str, now: datetime) -> datetime | None:
        for row in self.connection.execute(
            """SELECT * FROM readings WHERE room_code=? AND julianday(fetched_at)<=julianday(?)
               ORDER BY julianday(fetched_at)""", (room_code, _iso(now)),
        ):
            at = parse_ts(row["fetched_at"])
            if at is not None and at <= now and row_amount(dict(row)) is not None:
                return at.astimezone(BEIJING)
        return None

    def trend(
        self, room_code: str, start: datetime, end: datetime, maximum_gap: timedelta
    ) -> list[dict]:
        rows = self.connection.execute(
            """SELECT * FROM readings WHERE room_code=?
                AND julianday(fetched_at) BETWEEN julianday(?) AND julianday(?) ORDER BY julianday(fetched_at)""",
            (room_code, _iso(start), _iso(end)),
        )
        bucket_width = (end - start).total_seconds() / TREND_BUCKETS

        def grouped_points():
            before = None
            segment = 0
            broken = False
            for row in rows:
                stamp = parse_ts(row["fetched_at"])
                amount = row_amount(dict(row))
                if stamp is None or amount is None or not start <= stamp <= end:
                    broken = True
                    continue
                stamp = stamp.astimezone(BEIJING)
                break_before = before is not None and (broken or stamp - before >= maximum_gap)
                broken = False
                segment += int(break_before)
                before = stamp
                bucket = int((stamp - start).total_seconds() / bucket_width)
                yield (segment, bucket), TrendPoint(stamp, amount, break_before)

        points = []
        for _, group in groupby(grouped_points(), key=lambda item: item[0]):
            samples = [point for _, point in group]
            if len(samples) > 4:
                lowest = min(samples, key=lambda point: point.amount)
                highest = max(samples, key=lambda point: point.amount)
                samples = sorted({samples[0], lowest, highest, samples[-1]}, key=lambda point: point.at)
            points.extend(
                {"at": point.at.isoformat(), "amount": f"{cents(point.amount):.2f}",
                 "break_before": point.break_before}
                for point in samples
            )
        return points

    def recent_alerts(self, room_code: str) -> list[dict]:
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(alerts)")}
        if not columns:
            return []
        kind = "kind" if "kind" in columns else "'balance_low'"
        rows = self.connection.execute(
            f"""SELECT created_at, amount, status, {kind} AS kind FROM alerts
                WHERE room_code=? ORDER BY julianday(created_at) DESC, id DESC LIMIT 10""",
            (room_code,),
        )
        alerts = []
        for row in rows:
            at = parse_ts(row["created_at"])
            amount = number(row["amount"])
            alerts.append({
                "at": at.isoformat() if at else None,
                "type": ALERT_TYPES.get(row["kind"], "其他告警"),
                "amount": f"{cents(amount):.2f}" if amount is not None else None,
                "unit": "元/小时" if row["kind"] == "hourly_spike" else "元",
                "status": ALERT_STATES.get(row["status"], "状态未知"),
            })
        return alerts


def dashboard_data(
    store: DashboardStore, room_code: str, range_name: str, now: datetime, interval: timedelta
) -> dict:
    start = now - RANGES[range_name]
    threshold = 2 * interval
    max_gap = timedelta(minutes=runtime_max_gap_minutes(None))
    with store.snapshot() as snapshot:
        samples = snapshot.electricity_samples(room_code, now, max_gap)
        reading = summary = history = None
        points = []
        if samples:
            sampled_at, amount = samples[-1]
            reading = BalanceReading(amount, room=Room(room_code=room_code), fetched_at=sampled_at)
            summary = build_daily_summary(snapshot, reading)
            first = snapshot.first_sample(room_code, now) or samples[0][0]
            history = {
                "first_at": first.isoformat(),
                "valid_seconds": summary["runtime_coverage_seconds"],
                "required_hours": summary["runtime_required_hours"],
            }
            points = snapshot.trend(room_code, start, now, threshold)
        alerts = snapshot.recent_alerts(room_code)

    stale = reading is not None and now - reading.fetched_at >= threshold
    balance = _balance_card(reading, summary, stale=stale)
    daily_spend = None
    insights = None
    if samples and summary is not None:
        spans = _spend_intervals(samples, max_gap, snapshot.breaks)
        days = _daily_spend(spans, sampled_at)
        daily_spend = {
            "sampled_at": sampled_at.isoformat(),
            "days": days,
        }
        insights = _dashboard_insights(
            samples, spans, days[-1]["spendCents"], now, max_gap, summary, snapshot.breaks,
        )
    return {
        "balance": balance,
        "history": history,
        "stale": stale,
        "trend": {"start": start.isoformat(), "end": now.isoformat(), "points": points},
        "daily_spend": daily_spend,
        "insights": insights,
        "alerts": alerts,
    }


def _balance_card(
    reading: BalanceReading | None, summary: dict | None, *, stale: bool,
) -> dict | None:
    if reading is None or summary is None:
        return None
    amount = reading.amount
    if amount <= 0:
        runtime = "0 小时（余额已耗尽）"
    elif stale or summary["runtime_stale"]:
        runtime = "数据过期，暂不预测"
    elif summary["avg7"] is None:
        runtime = "数据不足"
    elif summary["hours_left"] is None:
        runtime = "暂无可用估算"
    else:
        runtime = summary["runtime_text"]
    return {
        "amount": f"{cents(amount):.2f}",
        "fetched_at": reading.fetched_at.isoformat(),
        "expense_24h": summary["usage"]["spend_text"] if summary["usage"]["sufficient"] else None,
        "runtime": runtime,
    }


def _spend_intervals(
    samples: list[tuple[datetime, Decimal]], max_gap: timedelta, breaks=(),
) -> list[tuple[datetime, datetime, Decimal]]:
    return [
        (start, end, previous - current)
        for (start, previous), (end, current) in pairwise(samples)
        if end not in breaks and end - start <= max_gap and previous >= current
    ]


def _measure_spend(
    spans: list[tuple[datetime, datetime, Decimal]], start: datetime, end: datetime,
) -> tuple[Decimal, timedelta] | None:
    spend = Decimal(0)
    coverage = timedelta()
    # Spans are chronological. Stop once later ones can't intersect the window.
    for left, right, drop in spans:
        if left >= end:
            break
        if right <= start:
            continue
        overlap = min(right, end) - max(left, start)
        if overlap > timedelta():
            spend += drop * Decimal(str(overlap.total_seconds())) / Decimal(str((right - left).total_seconds()))
            coverage += overlap
    return (spend, coverage) if end > start and coverage >= (end - start) * MIN_COVERAGE_RATIO else None


def _cents(value: Decimal) -> int:
    return int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _yuan(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


def _daily_spend(spans: list[tuple[datetime, datetime, Decimal]], sampled_at: datetime) -> list[dict]:
    midnight = sampled_at.replace(hour=0, minute=0, second=0, microsecond=0)
    days = []
    for offset in range(ELECTRICITY_HISTORY.days - 1, -1, -1):
        start = midnight - timedelta(days=offset)
        usage = _measure_spend(spans, start, min(start + timedelta(days=1), sampled_at))
        days.append({"date": start.date().isoformat(), "spendCents": _cents(usage[0]) if usage else None})
    return days


def _dashboard_insights(
    samples: list[tuple[datetime, Decimal]],
    spans: list[tuple[datetime, datetime, Decimal]],
    today_cents: int | None,
    now: datetime,
    max_gap: timedelta,
    summary: dict,
    breaks=(),
) -> dict:
    """Use raw readings from the snapshot, independent of chart range and decimation."""
    sampled_at, amount = samples[-1]
    start = sampled_at - RANGES["24h"]
    recent = [span for span in spans if span[1] > start]
    # Count even partial coverage when a bucket has too little data to price.
    covered = sum((right - max(left, start) for left, right, _ in recent), timedelta())
    hour = timedelta(hours=1)
    hourly = []
    for offset in range(24):
        left = start + offset * hour
        usage = _measure_spend(recent, left, left + hour)
        hourly.append({
            "start": left.isoformat(),
            "spend": _yuan(_cents(usage[0])) if usage else None,
        })

    today = None
    if now.astimezone(BEIJING).date() == sampled_at.date() and today_cents is not None:
        today = _yuan(today_cents)
    change = previous = delta = None
    if len(samples) >= 2 and sampled_at not in breaks and sampled_at - samples[-2][0] <= max_gap:
        change = _yuan(_cents(amount - samples[-2][1]))
    if summary["prev_usage"]["sufficient"]:
        previous = summary["prev_usage"]["spend_text"]
        if summary["usage"]["sufficient"]:
            delta = summary["delta_prev_pct"]
    return {
        "change": change,
        "today": today,
        "avg7": summary["avg7_text"],
        "previous_24h": previous,
        "delta_pct": delta,
        "sample_count": sum(at >= start for at, _ in samples),
        "coverage_pct": round(100 * covered / RANGES["24h"], 1),
        "hourly": hourly,
    }


def electricity_data(
    store: DashboardStore, room_code: str, now: datetime, interval: timedelta,
) -> dict | None:
    max_gap = timedelta(minutes=runtime_max_gap_minutes(None))
    with store.snapshot() as snapshot:
        samples = snapshot.electricity_samples(room_code, now, max_gap)
    if not samples:
        return None

    sampled_at, amount = samples[-1]
    stale = (now - sampled_at >= 2 * interval or (len(samples) >= 2 and sampled_at - samples[-2][0] > max_gap))
    history = {
        int(at.timestamp()) // 600: {"updatedAt": at.isoformat(), "balanceCents": _cents(value)}
        for at, value in samples
        if at >= sampled_at - RANGES["24h"]
    }
    spans = _spend_intervals(samples, max_gap, snapshot.breaks)
    days = _daily_spend(spans, sampled_at)
    week = _measure_spend(spans, sampled_at - ELECTRICITY_HISTORY, sampled_at)
    average = _cents(week[0] * 86400 / Decimal(str(week[1].total_seconds()))) if week else None
    runtime_hours = 168 if week else 24
    runtime_usage = week or _measure_spend(spans, sampled_at - timedelta(hours=24), sampled_at)
    minutes = None
    if stale:
        state = "STALE"
    elif amount <= 0:
        state, minutes = "DEPLETED", 0
    elif runtime_usage is None:
        state = "INSUFFICIENT"
    elif runtime_usage[0] <= 0:
        state = "NO_SPEND"
    else:
        spend, coverage = runtime_usage
        remaining = amount * Decimal(str(coverage.total_seconds())) / (spend * 60)
        state = "OVER_HORIZON" if remaining > ELECTRICITY_HORIZON_MINUTES else "ESTIMATED"
        if state == "ESTIMATED":
            minutes = max(1, int(remaining.to_integral_value(rounding=ROUND_HALF_UP)))

    return {
        "roomLabel": "我的宿舍",
        "balanceCents": _cents(amount),
        "updatedAt": sampled_at.isoformat(),
        "source": "DEZHI",
        "stale": stale,
        "insights": {
            "runtimeState": state,
            "runtimeWindowHours": runtime_hours if state in {"ESTIMATED", "OVER_HORIZON"} else None,
            "runtimeMinutes": minutes,
            "todaySpendCents": days[-1]["spendCents"] if now.astimezone(BEIJING).date() == sampled_at.date() else None,
            "dailyAverageCents": average,
            "dailySpend": days,
            "balanceHistory": list(history.values()),
        },
    }
