"""Read-only queries and display values for the local dashboard."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from itertools import groupby
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

from .models import BalanceReading, Room, cents, number, row_amount
from .store import ReadingStore, _iso, parse_ts
from .summary import MIN_COVERAGE_RATIO, RuntimeForecast, build_daily_summary, runtime_forecast, runtime_max_gap_minutes
from .consumption import consumption_intervals
from .calibration import error_range
from .stats import daily_series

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
        self.spend_intervals = []

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        yield self.connection

    def forecast_config(self) -> dict:
        # 与采集进程在同一数据库快照中对齐口径；早期只含 readings 的库没有 meta。
        if self.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
            return {"watch": {"hourly_meter": self.meta_get("watch:hourly_meter") == "1"}}
        return {}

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
        points = []
        oldest = newer = None
        for row in rows:
            stamp = parse_ts(row["fetched_at"])
            if stamp is None or stamp > now:
                continue
            if oldest is not None and stamp < oldest:
                break
            points.append(dict(row, _ts=stamp.astimezone(BEIJING)))
            amount = row_amount(points[-1])
            if amount is None:
                if newer:
                    self.breaks.add(newer)
                continue
            if oldest is None:
                oldest = stamp - ELECTRICITY_HISTORY - max_gap
            newer = stamp.astimezone(BEIJING)
            samples.setdefault(newer, amount)
        self.spend_intervals = [
            (segment.start, segment.end, segment.spend)
            for segment in consumption_intervals(reversed(points), max_gap)
            if segment.spend is not None
        ]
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
        runtime_until = bounds = calibration = None
        points = []
        if samples:
            sampled_at, amount = samples[-1]
            reading = BalanceReading(amount, room=Room(room_code=room_code), fetched_at=sampled_at)
            cfg = snapshot.forecast_config()
            forecast = runtime_forecast(snapshot, room_code, amount, sampled_at, now=now, interval=interval, cfg=cfg)
            summary = build_daily_summary(snapshot, reading, forecast=forecast, cfg=cfg)
            days = _daily_spend(snapshot, room_code, sampled_at)
            runtime_until = _runtime_until(forecast, sampled_at, now)
            if runtime_until and forecast.elapsed_seconds is not None:
                calibration = {"samples": forecast.samples, "factor": float(forecast.factor)}
                bounds = error_range(snapshot, room_code, forecast)
            first = snapshot.first_sample(room_code, now) or samples[0][0]
            history = {
                "first_at": first.isoformat(),
                "valid_seconds": summary["runtime_coverage_seconds"],
                "required_hours": summary["runtime_required_hours"],
            }
            points = snapshot.trend(room_code, start, now, threshold)
        alerts = snapshot.recent_alerts(room_code)

    stale = bool(summary and summary["runtime_stale"])
    balance = _balance_card(reading, summary, stale=stale, runtime_until=runtime_until)
    if balance is not None:
        balance.update(runtime_range=bounds, calibration=calibration)
    daily_spend = None
    insights = None
    if samples and summary is not None:
        spans = snapshot.spend_intervals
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


def _runtime_until(forecast: RuntimeForecast, sampled_at: datetime, now: datetime) -> str | None:
    """只按看板当前采用的未舍入耗费模型外推，以人民币余额的采样时刻为起点。"""
    if (forecast.stale or forecast.usage.suspect_intervals
            or forecast.balance is None or not forecast.balance.is_finite() or forecast.balance <= 0
            or forecast.average is None or not forecast.average.is_finite()):
        return None
    minutes = forecast.raw_minutes
    if minutes is None or not minutes.is_finite() or not 0 < minutes <= ELECTRICITY_HORIZON_MINUTES:
        return None
    start, viewed_at = sampled_at.astimezone(timezone.utc), now.astimezone(timezone.utc)
    if start > viewed_at:
        return None
    try:
        # 与邮件一致：绝对时间相加，最后才把时点四舍五入到分钟。
        end = start + timedelta(minutes=float(minutes))
        rounded = (end + timedelta(seconds=30)).replace(second=0, microsecond=0)
        if end <= viewed_at or rounded <= viewed_at:
            return None
        return rounded.astimezone(BEIJING).isoformat(timespec="seconds")
    except OverflowError:
        return None


def _balance_card(
    reading: BalanceReading | None, summary: dict | None, *, stale: bool, runtime_until: str | None,
) -> dict | None:
    if reading is None or summary is None:
        return None
    amount = reading.amount
    basis = summary["runtime_basis"]
    if amount <= 0 and stale:
        runtime = "0 小时（最后一次余额已耗尽，数据过期）"
    elif amount <= 0:
        runtime = "0 小时（余额已耗尽）"
    elif stale or summary["runtime_stale"]:
        runtime = "数据过期，暂不预测"
    elif basis["reason"] == "INSUFFICIENT":
        runtime = "数据不足"
    elif summary["hours_left"] is None and not basis["expired"]:
        runtime = "暂无可用估算"
    else:
        runtime = summary["runtime_text"]
    return {
        "amount": f"{cents(amount):.2f}",
        "fetched_at": reading.fetched_at.isoformat(),
        "expense_24h": summary["usage"]["spend_text"] if summary["usage"]["sufficient"] else None,
        "gap_seconds_24h": summary["usage"]["gap_seconds"],
        "gap_seconds_previous": summary["prev_usage"]["gap_seconds"],
        "runtime": runtime,
        "runtime_until": runtime_until,
        "recharge_hint": basis["recharge_hint"],
        "runtime_basis": basis,
    }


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


def _daily_spend(snapshot: DashboardSnapshot, room_code: str, sampled_at: datetime) -> list[dict]:
    """看板与邮件使用同一自然日口径，分时曲线仍只取实际有效段。"""
    days = []
    for use in daily_series(snapshot, room_code, days=ELECTRICITY_HISTORY.days, now=sampled_at):
        day = {"date": use.day.isoformat(), "spendCents": _cents(use.spend) if use.spend is not None else None}
        if use.gap_seconds:
            day["gapSeconds"] = use.gap_seconds
        days.append(day)
    # 零点整，日序列会跳过零长度窗口，不能把昨天的花费当成今天。
    if not days or days[-1]["date"] != sampled_at.date().isoformat():
        days.append({"date": sampled_at.date().isoformat(), "spendCents": None})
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
        cfg = snapshot.forecast_config()
        forecast = runtime_forecast(snapshot, room_code, amount, sampled_at, now=now, interval=interval,
                                    cfg=cfg)
        days = _daily_spend(snapshot, room_code, sampled_at)
    history = {
        int(at.timestamp()) // 600: {"updatedAt": at.isoformat(), "balanceCents": _cents(value)}
        for at, value in samples
        if at >= sampled_at - RANGES["24h"]
    }
    week = forecast.usage
    average = _cents(week.spend * 86400 / week.coverage_seconds) if week.sufficient else None
    minutes = None
    state = forecast.reason
    if state == "DEPLETED":
        minutes = 0
    elif forecast.past_estimate:
        # 正余额超过预测期限不代表已确认停电。兼容客户端已有的状态集合。
        state = "INSUFFICIENT"
    elif forecast.raw_minutes is not None:
        state = "OVER_HORIZON" if forecast.raw_minutes > ELECTRICITY_HORIZON_MINUTES else "ESTIMATED"
        if state == "ESTIMATED":
            minutes = forecast.display_minutes()

    basis = forecast.as_dict()
    return {
        "roomLabel": "我的宿舍",
        "balanceCents": _cents(amount),
        "updatedAt": sampled_at.isoformat(),
        "source": "DEZHI",
        "stale": forecast.stale,
        "runtimeBasis": basis,
        "insights": {
            "runtimeState": state,
            "runtimeWindowHours": forecast.window_days * 24 if state in {"ESTIMATED", "OVER_HORIZON"} else None,
            "runtimeMinutes": minutes,
            **({"rechargeHint": basis["recharge_hint"]} if cfg.get("watch", {}).get("hourly_meter") else {}),
            "todaySpendCents": days[-1]["spendCents"] if now.astimezone(BEIJING).date() == sampled_at.date() else None,
            "dailyAverageCents": average,
            "dailySpend": days,
            "balanceHistory": list(history.values()),
        },
    }
