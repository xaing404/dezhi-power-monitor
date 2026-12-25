"""滚动周报。按报告时刻切日，工作日和周末按当地午夜分界。"""
from datetime import timedelta
from decimal import Decimal

from .consumption import consumption_intervals
from .models import money_text


def weekly_review(store, code, end, *, max_gap, ratio, average, balance, compare):
    end = end.replace(microsecond=0)
    start = end - timedelta(days=14)
    amounts = [Decimal(0)] * 336
    seconds = [0] * 336
    gap_cost = [Decimal(0)] * 14
    gap_seconds = [0] * 14
    group_cost = [Decimal(0), Decimal(0)]
    group_time = [0, 0]
    slot_cost = [Decimal(0)] * 4
    slot_time = [0] * 4
    rows = store.readings_between(code, start - max_gap, end) if code else []
    for part in consumption_intervals(rows, max_gap):
        # 整段只能记入完整包含它的滚动日，不能据此猜测每个小时的用电。
        if part.gap_spend is not None and part.start >= start:
            day = (part.start - start).days
            if part.end <= start + timedelta(days=day + 1):
                gap_cost[day] += part.gap_spend
                gap_seconds[day] += int((part.end - part.start).total_seconds())
        if part.spend is None:
            continue
        duration = int((part.end - part.start).total_seconds())
        cursor = max(start, part.start.astimezone(end.tzinfo))
        while cursor < part.end:
            index = int((cursor - start).total_seconds() // 3600)
            slot = cursor.hour // 6
            boundary = cursor.replace(hour=slot * 6, minute=0, second=0) + timedelta(hours=6)
            stop = min(start + timedelta(hours=index + 1), boundary, part.end.astimezone(end.tzinfo))
            span = int((stop - cursor).total_seconds())
            cost = part.spend * span / duration
            amounts[index] += cost
            seconds[index] += span
            if index >= 168:
                slot_cost[slot] += cost
                slot_time[slot] += span
                group = int(cursor.weekday() >= 5)
                group_time[group] += span
                group_cost[group] += cost
            cursor = stop

    def total(offset, length):
        day = offset // 24
        extra = gap_seconds[day] if length == 24 else 0
        if sum(seconds[offset:offset + length]) + extra >= length * 3600 * ratio:
            return money_text(sum(amounts[offset:offset + length]) + (gap_cost[day] if extra else 0))
        return None

    def group_average(group, days):
        if group_time[group] >= days * 86400 * ratio:
            return money_text(group_cost[group] * 86400 / group_time[group])
        return None

    budget = average * 7 if average is not None else None
    gap = max(Decimal(0), budget - balance) if budget is not None and balance is not None else None
    return {
        "labels": [(end - timedelta(days=n)).strftime("%m/%d") for n in reversed(range(7))],
        "cutoff": end.strftime("%H:%M"),
        "daily": [total(i, 24) for i in range(168, 336, 24)],
        "prior": [total(i, 24) if compare else None for i in range(0, 168, 24)],
        "heat": [[total(i + j, 1) for j in range(24)] for i in range(168, 336, 24)],
        "slots": [money_text(cost) if span >= 42 * 3600 * ratio else None
                  for cost, span in zip(slot_cost, slot_time)],
        "weekday": group_average(0, 5),
        "weekend": group_average(1, 2),
        "budget": money_text(budget) if budget is not None else None,
        "shortfall": money_text(gap) if gap is not None else None,
    }
