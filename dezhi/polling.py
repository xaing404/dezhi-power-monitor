"""小时表的主查与补查记录。变动指余额变化，不能据此判断上游刷新时间。"""

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal

from .consumption import POLL_MINUTE, RETRY_MINUTE
from .store import ReadingStore, parse_ts


_LABELS = {"changed": "变化", "unchanged": "持平", "failed": "失败", "initial": "无基准"}


def _result(before, after):
    if after is None:
        return "failed"
    if before is None:
        return "initial"
    return "unchanged" if before == after else "changed"


def record_poll(store: ReadingStore, room: str, local: datetime, previous: Decimal | None,
                amount: Decimal | None) -> tuple[str, bool]:
    """按发起时间归组，返回本次日志和是否仍需定时补查。"""
    slot = local.replace(minute=POLL_MINUTE, second=0, microsecond=0)
    result = _result(previous, amount)
    if local.minute == POLL_MINUTE and store.start_poll(room, slot, local, result, amount):
        return f"主查={_LABELS[result]}", result == "unchanged"

    if POLL_MINUTE <= local.minute <= RETRY_MINUTE:
        # 重启或有额外报表唤醒时，仍以本轮主查金额为准。
        rows = store.poll_cycles(room, local)
        row = rows[-1] if rows else None
        if (row and parse_ts(row["slot_at"]) == slot and row["primary_result"] == "unchanged"
                and row["recheck_result"] is None):
            if local.minute < RETRY_MINUTE:
                return f"额外查询={_LABELS[result]}", True
            result = _result(Decimal(row["primary_amount"]), amount)
            if store.finish_recheck(room, slot, local, result):
                return f"补查={_LABELS[result]}", False
    return f"额外查询={_LABELS[result]}", False


def poll_stats(store: ReadingStore, room: str, now: datetime) -> dict:
    rows = store.poll_cycles(room, now)
    first = Counter(row["primary_result"] for row in rows)
    retries = Counter(row["recheck_result"] for row in rows if row["recheck_result"])
    # 补查分钟尚未结束时，不能把正在等候的查询计为漏查。
    grace = timedelta(minutes=RETRY_MINUTE - POLL_MINUTE + 1)
    pending = sum(1 for row in rows if row["primary_result"] == "unchanged"
                  and not row["recheck_result"] and parse_ts(row["slot_at"]) + grace > now)
    count = sum(retries.values())
    return {
        "through": now.isoformat(timespec="seconds"),
        "primary": len(rows), "changed": first["changed"], "unchanged": first["unchanged"],
        "initial": first["initial"], "failed": first["failed"],
        "rechecks": count, "recheck_changed": retries["changed"],
        "recheck_unchanged": retries["unchanged"], "recheck_failed": retries["failed"],
        "recheck_rate_pct": round(100 * count / len(rows), 1) if rows else None,
        "pending": pending, "missed": first["unchanged"] - count - pending,
        "cycles": [{k: r[k] for k in ("slot_at", "primary_at", "primary_result",
                                      "recheck_at", "recheck_result")} for r in rows],
    }


def format_poll_stats(stats: dict) -> str:
    rate = stats["recheck_rate_pct"]
    pct = "暂无" if rate is None else f"{rate:.1f}%"
    return (
        f"近24小时 主查={stats['primary']} 变化={stats['changed']} 持平={stats['unchanged']} "
        f"无基准={stats['initial']} 失败={stats['failed']} | 补查={stats['rechecks']} 补查率={pct} "
        f"补查变化={stats['recheck_changed']} 仍持平={stats['recheck_unchanged']} "
        f"补查失败={stats['recheck_failed']} 待补查={stats['pending']} 漏补查={stats['missed']}"
    )
