"""在指定房间的只读历史上隐藏中间读数，检验断采补算。仅输出汇总。"""
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

if __name__ == "__main__" and "__file__" in globals():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dezhi.consumption import consumption_intervals
from dezhi.models import number, row_amount
from dezhi.store import ReadingStore

BEIJING = timezone(timedelta(hours=8))
SHORT = timedelta(hours=3)
LONG = timedelta(hours=12)


def verify(rows):
    """每个候选窗口只把首尾交给生产算法，对照值独立累加未遮挡的下降额。"""
    candidates = recovered = rises = rejected_rises = near_eight = 0
    absolute_error = Decimal(0)
    for i, left in enumerate(rows):
        start = left["_ts"]
        before = row_amount(left)
        if start is None or before is None or number(left.get("today_kwh")) is None:
            continue
        original = Decimal(0)
        previous = start
        rise = False
        for j in range(i + 1, len(rows)):
            right = rows[j]
            end = right["_ts"]
            after = row_amount(right)
            if (after is None or end is None or not previous < end <= previous + SHORT
                    or end - start > LONG or start.astimezone(BEIJING).date() != end.astimezone(BEIJING).date()):
                break
            rise |= after > before
            original += max(Decimal(0), before - after)
            previous, before = end, after
            if end - start <= SHORT or number(right.get("today_kwh")) is None:
                continue
            candidates += 1
            rises += rise
            segment, = consumption_intervals([left, right], SHORT)
            if segment.gap_spend is None:
                rejected_rises += rise
                continue
            recovered += 1
            absolute_error += abs(segment.gap_spend - original)
            near_eight += 7 * 3600 <= (end - start).total_seconds() <= 9 * 3600

    print(f"candidates={candidates} recovered={recovered} near_8h={near_eight} "
          f"rises_rejected={rejected_rises}/{rises} total_abs_error={absolute_error}")
    return bool(recovered and not absolute_error and rejected_rises == rises)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--end", type=datetime.fromisoformat, required=True, help="北京时间或带时区的 ISO 时间")
    args = parser.parse_args()
    code = os.environ.get("DEZHI_WEB_ROOM_CODE") or os.environ.get("DEZHI_ROOM_CODE")
    if not code:
        parser.error("需使用看板或采集服务已配置的房间环境变量")
    end = args.end if args.end.tzinfo else args.end.replace(tzinfo=BEIJING)
    start = end.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)
    store = ReadingStore(args.db, readonly=True)
    return 0 if verify(store.readings_between(code, start, end)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
