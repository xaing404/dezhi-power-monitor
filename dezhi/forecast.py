"""用可观测的整小时扣费推算首次用尽时间。所有金额均为元。"""

from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache

from .consumption import MeterHour


def curve_minutes(balance: Decimal, rates: tuple[Fraction, ...], factor: Decimal = Decimal(1)) -> Decimal | None:
    """只跳过确定不会耗尽的整周，保留末周零消耗尾段之前的首次交点。"""
    total = sum(rates)
    if total <= 0:
        return None
    amount = Fraction(balance)
    if factor != 1:
        # 修正只影响首日。超过首日的部分按原曲线继续，避免将近期偏差外推数周。
        day = sum(rates[:24])
        scale = Fraction(factor)
        amount = amount / scale if amount <= day * scale else amount - day * (scale - 1)
    weeks, left = divmod(amount, total)
    if not left:
        weeks -= 1
        left = total
    used = Fraction(0)
    for offset, cost in enumerate(rates):
        if cost > 0 and used + cost >= left:
            minutes = (weeks * len(rates) + offset + (left - used) / cost) * 60
            return Decimal(minutes.numerator) / minutes.denominator
        used += cost
    return None


def weekly_minutes(balance: Decimal, anchor: datetime,
                   cycles: tuple[MeterHour, ...]) -> tuple[Decimal | None, Decimal | None]:
    """返回自计费锚点起的主预测和较高用量情景。两个结果都未扣除已过时间。"""
    expected, high = weekly_rates(anchor, cycles)
    return curve_minutes(balance, expected), curve_minutes(balance, high)


@lru_cache(maxsize=512)
def weekly_rates(anchor: datetime, cycles: tuple[MeterHour, ...]) -> tuple[tuple[Fraction, ...], tuple[Fraction, ...]]:
    """历史回放与在线共用同一分时曲线。缓存只按不可变的周期内容和锚点命中。"""
    if not cycles:
        return (), ()
    # 均值可能为循环小数。用分数找到首次交点，避免整周余额因累加误差
    # 跨过零消耗尾段，被推迟至下一周。
    slots = [[] for _ in range(24)]
    previous = {}
    for cycle in cycles:
        cost = Fraction(cycle.spend)
        slots[cycle.start.hour].append(cost)
        previous[cycle.start.weekday(), cycle.start.hour] = cost
    fallback = sum(map(sum, slots)) / len(cycles)
    means, upper = [], []
    for slot in slots:
        avg = sum(slot) / len(slot) if len(slot) >= 3 else fallback
        means.append(avg)
        # 最近秩法，n 个有效样本取第 ceil(3n/4) 项。
        p75 = sorted(slot)[(3 * len(slot) - 1) // 4] if len(slot) >= 3 else avg
        upper.append(max(avg, p75))

    expected, high = [], []
    for offset in range(168):
        stamp = anchor + timedelta(hours=offset)
        avg = means[stamp.hour]
        same = previous.get((stamp.weekday(), stamp.hour), avg)
        rate = (avg + min(same, avg * 2)) / 2
        expected.append(rate)
        high.append(max(rate, upper[stamp.hour]))
    return tuple(expected), tuple(high)
