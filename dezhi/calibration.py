"""从已结算的小时学习费率偏差，按历史同额回放估计耗尽时点的误差。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING
from fractions import Fraction
from functools import lru_cache
from typing import TYPE_CHECKING

from .consumption import MeterHour, consumption_intervals, meter_hour, settled_hours
from .forecast import curve_minutes, weekly_rates
from .forecast_log import conflicted_hours, depletion_errors, matched_predictions

if TYPE_CHECKING:
    from .summary import RuntimeForecast

HOUR = timedelta(hours=1)
WEEK = 168 * HOUR
ONE = Decimal(1)
MIN_FIT = 48
MIN_RANGE = 24
SHORT_MINUTES = 6 * 60


@dataclass(frozen=True)
class Comparison:
    start: datetime
    expected: Decimal
    actual: Decimal
    rates: tuple[Fraction, ...]


def decimal_cost(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / value.denominator


@lru_cache(maxsize=8)
def _comparisons(cycles: tuple[MeterHour, ...], recorded: tuple) -> tuple[Comparison, ...]:
    """逐时向前回放。费率仅用起点之前的七天，实测费用取紧随其后的完整一小时。"""
    if not cycles:
        return ()
    logged = dict(recorded)
    result = []
    left = 0
    for i, cycle in enumerate(cycles):
        boundary = cycle.start - WEEK
        if boundary < cycles[0].start:
            continue
        while cycles[left].start < boundary:
            left += 1
        if i - left < 126:
            continue
        rates, _ = weekly_rates(cycle.start, cycles[left:i])
        expected = logged.get(cycle.start, decimal_cost(rates[0]))
        result.append(Comparison(cycle.start, expected, cycle.spend, rates))
    return tuple(result)


def _history(store, code, at, gap):
    edge = meter_hour(at)
    # 两周样本，另取一周作为第一批回放的费率历史。不能从数据库最新时刻反推。
    start = edge - 3 * WEEK
    rows = store.readings_between(code, start - HOUR, at)
    blocked = conflicted_hours(store, code, start, at)
    blocked.update(meter_hour(p.end) - HOUR for p in consumption_intervals(rows, gap)
                   if p.rise or p.suspect or p.spend is None)
    cycles = tuple(c for c in settled_hours(rows, gap)
                   if start <= c.start < edge and c.start not in blocked
                   and not (c.end == edge and c.spend >= 5))
    logged = matched_predictions(store, code, start + WEEK, edge)
    return _comparisons(cycles, tuple(sorted(logged.items())))


def _fit(points, edge):
    # 每周期至多一个样本，以未校准预测为分母，避免反复叠乘已校准的偏差。
    recent = [p for p in points if edge - WEEK <= p.start < edge]
    n = len(recent)
    if n < MIN_FIT:
        return ONE, n
    # 两个不重叠的 24 小时均有足够覆盖且偏差同向，才采信较小一侧。
    biases = []
    for stop in (edge, edge - 24 * HOUR):
        block = [p for p in recent if stop - 24 * HOUR <= p.start < stop]
        expected = sum(p.expected for p in block)
        if len(block) < 18 or expected <= 0:
            return ONE, n
        biases.append(sum(p.actual for p in block) / expected - 1)
    bias = min(biases, key=abs)
    if biases[0] * biases[1] <= 0 or abs(bias) < Decimal(".05"):
        return ONE, n
    return ONE + max(Decimal("-.10"), min(Decimal(".10"), bias / 3)), n


def adjustment(store, code, at, gap, base):
    factor, n = _fit(_history(store, code, at, gap), meter_hour(at))
    return (factor if base and base > SHORT_MINUTES else ONE), n


def _replay(points, balance):
    """同额模拟耗尽只接受连续扣费。长时缺少标签时单独统计 24 小时用量敏感度。"""
    errors, relative = [], []
    for i, origin in enumerate(points):
        remaining, total = balance, Decimal(0)
        crossing = day = None
        for j in range(i, len(points)):
            p = points[j]
            if p.start != origin.start + (j - i) * HOUR:
                break
            if crossing is None and p.actual >= remaining:
                crossing = ((j - i) + remaining / p.actual) * 60
            remaining -= p.actual
            total += p.actual
            if j - i == 23:
                day = total
            if crossing is not None and day is not None:
                break
        factor, _ = _fit(points[:i], origin.start)
        if crossing is not None:
            predicted = curve_minutes(balance, origin.rates)
            if predicted and predicted > SHORT_MINUTES and factor != ONE:
                predicted = curve_minutes(balance, origin.rates, factor)
            if predicted is not None:
                errors.append(abs(predicted - crossing))
        if day is not None and day > 0:
            expected = decimal_cost(sum(origin.rates[:24])) * factor
            relative.append(abs(ONE - expected / day))
    return errors, relative


def _p90(values):
    return sorted(values)[(len(values) * 9 - 1) // 10]


def error_range(store, code, forecast: RuntimeForecast):
    """用统计误差生成北京时间区间。日耗波动情景未经长时耗尽样本验证。"""
    f = forecast
    if (not f.sampled_at or f.elapsed_seconds is None or f.stale or f.usage.suspect_intervals
            or f.past_estimate or not f.raw_minutes or not 0 < f.raw_minutes <= 30 * 1440):
        return None
    edge = f.sampled_at - timedelta(seconds=f.elapsed_seconds)
    through = f.anchor_sample or f.sampled_at
    observed = depletion_errors(store, code, through, f.raw_minutes)
    if len(observed) >= MIN_RANGE:
        margin, n, source = _p90(list(map(abs, observed))), len(observed), "observed"
    elif f.reason == "ROLLING" and f.window_days == 7:
        points = _history(store, code, through, f.gap)
        errors, relative = _replay(points, f.balance)
        if len(errors) >= MIN_RANGE:
            margin, n, source = _p90(errors), len(errors), "replay"
        elif len(relative) >= MIN_RANGE and f.profile_minutes >= 1440:
            margin, n, source = _p90(relative) * f.profile_minutes, len(relative), "scenario"
        else:
            return None
    else:
        return None
    # 一小时为计费分辨率。即使历史恰好匀速，也不宣称分钟级精度。
    minutes = max(60, int(margin.to_integral_value(rounding=ROUND_CEILING)))
    if minutes > 30 * 1440:
        return None
    end = edge + timedelta(minutes=float(f.raw_minutes), seconds=f.elapsed_seconds + 30)
    end = end.replace(second=0, microsecond=0).astimezone(meter_hour(edge).tzinfo)
    earliest = max(end - timedelta(minutes=minutes), f.sampled_at.astimezone(end.tzinfo))
    return {"source": source, "samples": n, "minutes": minutes, "earliest": earliest.isoformat(),
            "latest": (end + timedelta(minutes=minutes)).isoformat()}
