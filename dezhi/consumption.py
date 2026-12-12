"""相邻余额的消费证据，供统计和预计可用时长共用。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import pairwise

from .models import number, row_amount

_CST = timezone(timedelta(hours=8))
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class ConsumptionInterval:
    start: datetime
    end: datetime
    drop: Decimal
    spend: Decimal | None
    rise: bool
    suspect: bool
    metered: bool


def _meter_spend(left, right, start, end):
    if not (left.get("meter_verified") and right.get("meter_verified")):
        return None
    if start.astimezone(_CST).date() != end.astimezone(_CST).date():
        return None
    if left.get("endpoint") != right.get("endpoint"):
        return None
    before, after = (number(row.get("today_kwh")) for row in (left, right))
    prices = [number(row.get("unit_price")) for row in (left, right)]
    if before is None or after is None or not (0 <= before <= after):
        return None
    if prices[0] is None or prices[0] <= 0 or prices[0] != prices[1]:
        return None
    spend = (after - before) * prices[0]
    return spend if spend <= Decimal(50) * Decimal(str((end - start).total_seconds())) / 3600 else None


def consumption_intervals(rows, max_gap: timedelta):
    """坏点断开两侧。只有可核实的计量才覆盖余额净差。"""
    readings = [(row, row.get("_ts"), row_amount(row)) for row in rows]
    pairs = []
    for (left, start, before), (right, end, after) in pairwise(readings):
        if start is None or end is None or before is None or after is None or end <= start:
            pairs.append(None)
            continue
        drop = before - after
        eligible = end - start <= max_gap
        metered = _meter_spend(left, right, start, end) if eligible else None
        spend = None
        if eligible and metered is not None and metered > max(drop, Decimal(0)) + _CENT:
            spend = metered
        elif eligible and drop >= 0:
            spend = drop
        if (before == after <= 0 and str(left.get("status") or "").lower() in {"power_off", "停供"}
                and str(right.get("status") or "").lower() in {"power_off", "停供"}):
            spend = None
        pairs.append((start, end, drop, spend, eligible, metered))

    suspect = set()
    for index, (left, right) in enumerate(pairwise(pairs)):
        if left is None or right is None or not (left[4] and right[4]):
            continue
        drop, rebound = left[2], -right[2]
        if drop < 5 or abs(drop - rebound) > drop * Decimal("0.20"):
            continue
        if left[5] is not None and left[5] >= drop * Decimal("0.80"):
            continue
        suspect.update((index, index + 1))

    for index, pair in enumerate(pairs):
        if pair is None:
            continue
        start, end, drop, spend, eligible, evidence = pair
        excluded = index in suspect
        yield ConsumptionInterval(
            start, end, drop, None if excluded else spend,
            eligible and drop < 0 and not excluded, excluded, evidence is not None,
        )
