"""相邻余额的消费证据，供统计和预计可用时长共用。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import groupby, pairwise

from .models import number, row_amount

_CST = timezone(timedelta(hours=8))
_CENT = Decimal("0.01")
_MAX_RECOVERY_GAP = timedelta(hours=12)
POLL_MINUTE = 45
RETRY_MINUTE = 50
_HOUR = timedelta(hours=1)


def hourly_meter(cfg) -> bool:
    """只有已确认按小时刷新的电表才启用，保留其他电表的间隔模式。"""
    return ((cfg or {}).get("watch") or {}).get("hourly_meter") is True


def meter_hour(at: datetime) -> datetime:
    """历史分钟级采样约束出的更新分界（北京时间），并非平台返回的时间戳。"""
    local = at.astimezone(_CST)
    edge = local.replace(minute=38, second=59, microsecond=0)
    return edge if edge <= local else edge - _HOUR


def balance_anchor(rows, at: datetime) -> datetime:
    """向前跳过连续待补查的持平周期，返回支持当前余额的采样时刻。"""
    edge = meter_hour(at)
    if not rows:
        return at
    amount = row_amount(rows[-1])
    for row in reversed(rows):
        if at >= edge.replace(minute=RETRY_MINUTE, second=0):
            break
        if amount is None or row_amount(row) != amount:
            break
        if row["_ts"] < edge:
            if row["_ts"] < edge - _HOUR:
                break
            at = row["_ts"]
            edge -= _HOUR
    return at


@dataclass(frozen=True)
class ConsumptionInterval:
    start: datetime
    end: datetime
    drop: Decimal
    spend: Decimal | None
    rise: bool
    suspect: bool
    metered: bool
    # 仅供完整包含该段的消费汇总使用。不能按比例分摊或作为连续采样。
    gap_spend: Decimal | None = None


def _meter_delta(left, right, start, end):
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


def _gap_spend(left, right, start, end, drop, after):
    """累计电量只用于交叉核对，绝不凭未核验的电量单独推断消费。"""
    if (end - start > _MAX_RECOVERY_GAP or not 0 < drop < 5 or after <= 0
            or not left.get("endpoint")):
        return None
    estimate = _meter_delta(left, right, start, end)
    if estimate is not None and estimate > 0 and abs(estimate - drop) <= _CENT:
        return drop
    return None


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
        verified = eligible and left.get("meter_verified") and right.get("meter_verified")
        metered = _meter_delta(left, right, start, end) if verified else None
        gap_spend = None if eligible else _gap_spend(left, right, start, end, drop, after)
        spend = None
        if eligible and metered is not None and metered > max(drop, Decimal(0)) + _CENT:
            spend = metered
        elif eligible and drop >= 0:
            spend = drop
        if (before == after <= 0 and str(left.get("status") or "").lower() in {"power_off", "停供"}
                and str(right.get("status") or "").lower() in {"power_off", "停供"}):
            spend = None
        pairs.append((start, end, drop, spend, eligible, metered, gap_spend))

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
        start, end, drop, spend, eligible, evidence, gap_spend = pair
        excluded = index in suspect
        yield ConsumptionInterval(
            start, end, drop, None if excluded else spend,
            eligible and drop < 0 and not excluded, excluded, evidence is not None,
            gap_spend,
        )


@dataclass(frozen=True)
class MeterHour:
    start: datetime
    end: datetime
    spend: Decimal


def settled_hours(rows, max_gap: timedelta):
    """同一周期的补读合并计费。断档、坏点、跨周期充值不补成有效小时。"""
    segments = consumption_intervals(rows, max_gap)
    unresolved = None
    for end, group in groupby(segments, key=lambda s: meter_hour(s.end)):
        first = next(group)
        if meter_hour(first.start) != end - _HOUR or first.spend is None:
            continue
        spend, last = first.spend, first.end
        for part in group:
            # 周期内充值不抹去此前已观测到的扣费，也不把充值当作消费。
            if part.start != last or part.rise or part.spend is None:
                break
            spend += part.spend
            last = part.end
        # 主查持平可能只是延迟，等补查后才把最新的零消耗计入。
        if not spend and last < end.replace(minute=RETRY_MINUTE, second=0):
            unresolved = end
            continue
        # 漏补查后，下一次下降可能混入上周期的延迟扣费。
        if unresolved == end - _HOUR:
            continue
        yield MeterHour(end - _HOUR, end, spend)
