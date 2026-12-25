"""保存每次采样的原始预测，用后续确认到账的扣费核对。"""

from datetime import datetime, timedelta
from decimal import Decimal

from .consumption import consumption_intervals, meter_hour, settled_hours
from .models import number, row_amount
from .store import _iso, parse_ts


HOUR = timedelta(hours=1)


def _readings(conn, code, start, end):
    rows = conn.execute(
        "SELECT r.*, EXISTS(SELECT 1 FROM reading_conflicts WHERE reading_id=r.id) AS conflicted "
        "FROM readings r WHERE room_code=? AND julianday(fetched_at) BETWEEN julianday(?) "
        "AND julianday(?) ORDER BY julianday(fetched_at), id",
        (code, _iso(start), _iso(end)),
    )
    return [dict(row, _ts=parse_ts(row["fetched_at"])) for row in rows]


def _outcome(rows, anchor, sampled_at, at, max_gap):
    """只核对以 anchor 为起点的一个扣费小时，不能用下个小时的费用补缺。"""
    target = anchor + HOUR
    evidence = [r for r in rows if anchor <= r["_ts"] < target + HOUR]
    if any(r["conflicted"] for r in evidence):
        return "conflict", None
    if any(row_amount(r) is None for r in evidence):
        return "invalid", None
    if not any(r["_ts"] >= target for r in evidence):
        return "gap", None
    for part in consumption_intervals(rows, max_gap):
        if not (sampled_at < part.end < target + HOUR):
            continue
        if part.suspect:
            return "suspect", None
        if part.rise:
            return "recharge", None
        if part.spend is None:
            return "gap", None
        if part.end < target and part.spend:
            # 预测刚发出，同一周期又补扣。只有补扣后重新计算的起点可参与拟合。
            return "revised", None
    for cycle in settled_hours(rows, max_gap):
        if cycle.start == anchor:
            # 大幅突降可能是坏点，等一次后续采样以便检查反弹。
            if cycle.spend >= 5 and rows[-1]["_ts"] < target + HOUR:
                return "pending", None
            return "matched", cycle.spend
    return ("pending" if at < target + HOUR else "unconfirmed"), None


def _settle(conn, code, at, max_gap):
    edge = meter_hour(at)
    # 同周期内追加读数时复核已匹配的金额。无变化不更新首次可见的时间。
    records = conn.execute(
        "SELECT * FROM forecast_log WHERE room_code=? AND sampled_at<? AND anchor_at<=? "
        "AND (status='pending' OR (status='matched' AND anchor_at=? AND matched_at<=?))",
        (code, _iso(at), _iso(edge - HOUR), _iso(edge - HOUR), _iso(at)),
    ).fetchall()
    for rec in records:
        anchor = parse_ts(rec["anchor_at"])
        rows = _readings(conn, code, anchor - HOUR, min(at, anchor + 3 * HOUR))
        status, cost = _outcome(rows, anchor, parse_ts(rec["sampled_at"]), at, max_gap)
        if status == rec["status"] and cost == number(rec["actual_cost"]):
            continue
        error = cost - Decimal(rec["expected_cost"]) * Decimal(rec["factor"]) if cost is not None else None
        conn.execute(
            "UPDATE forecast_log SET status=?, actual_cost=?, error=?, matched_at=? "
            "WHERE room_code=? AND sampled_at=?",
            (status, str(cost) if cost is not None else None, str(error) if error is not None else None,
             _iso(at) if cost is not None else None, code, rec["sampled_at"]),
        )


def _depletion(conn, code, at, max_gap):
    """在连续、无充值的有效小时中插值余额过零时刻，误差为预测减实际（分钟）。"""
    edge = meter_hour(at)
    previous = conn.execute(
        "SELECT * FROM readings WHERE room_code=? AND julianday(fetched_at)<julianday(?) "
        "ORDER BY julianday(fetched_at) DESC LIMIT 1", (code, _iso(edge)),
    ).fetchone()
    if not previous or (row_amount(dict(previous)) or 0) <= 0:
        # 零余额持续多天时，只在首次过零的周期内检查补扣。
        return
    rows = _readings(conn, code, edge - timedelta(days=90), at)
    if not rows:
        return
    balance = row_amount(rows[-1])
    if balance is None or balance > 0:
        return
    blocked = {meter_hour(r["_ts"]) for r in rows if r["conflicted"] or row_amount(r) is None}
    blocked.update(meter_hour(p.end) for p in consumption_intervals(rows, max_gap)
                   if p.rise or p.suspect or p.spend is None)
    costs = {c.end: c.spend for c in settled_hours(rows, max_gap)}
    cost = costs.get(edge)
    if not cost or cost + balance <= 0 or cost >= 5 or edge in blocked:
        return
    start = edge
    while start in costs and start not in blocked:
        start -= HOUR
    candidates = conn.execute(
        "SELECT sampled_at, minutes, depletion_error FROM forecast_log "
        "WHERE room_code=? AND status='matched' AND anchor_at>=? AND anchor_at<? "
        "AND (depletion_matched_at IS NULL OR depletion_matched_at BETWEEN ? AND ?)",
        (code, _iso(start), _iso(edge), _iso(edge), _iso(at)),
    ).fetchall()
    for rec in candidates:
        delta = edge - parse_ts(rec["sampled_at"])
        actual = Decimal(int(delta.total_seconds())) / 60 + balance * 60 / cost
        error = Decimal(rec["minutes"]) - actual
        if actual > 0 and error != number(rec["depletion_error"]):
            conn.execute(
                "UPDATE forecast_log SET depletion_error=?, depletion_matched_at=? "
                "WHERE room_code=? AND sampled_at=?",
                (str(error), _iso(at), code, rec["sampled_at"]),
            )


def record_forecast(store, code, balance, at, forecast, *, max_gap):
    """写入者在余额入库后调用。无新预测的读数也能结算以前的预测。"""
    if not code or getattr(store, "readonly", True):
        return
    at = parse_ts(_iso(at))
    with store._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _settle(conn, code, at, max_gap)
        # 同一小时补扣或充值可能使先前的插值无效，甚至把交点移到采样之前。
        # 仅当该周期余额发生修订才撤销原标签，持平重读保留首次核对时间。
        edge = meter_hour(at)
        previous = conn.execute(
            "SELECT * FROM readings WHERE room_code=? AND julianday(fetched_at)>=julianday(?) "
            "AND julianday(fetched_at)<julianday(?) ORDER BY julianday(fetched_at) DESC LIMIT 1",
            (code, _iso(edge), _iso(at)),
        ).fetchone()
        if previous and row_amount(dict(previous)) != balance:
            conn.execute(
                "UPDATE forecast_log SET depletion_error=NULL, depletion_matched_at=NULL "
                "WHERE room_code=? AND depletion_matched_at BETWEEN ? AND ?",
                (code, _iso(edge), _iso(at)),
            )
        if balance is not None and balance <= 0:
            _depletion(conn, code, at, max_gap)
        if (forecast is None or forecast.stale or forecast.past_estimate or forecast.usage.suspect_intervals
                or forecast.elapsed_seconds is None or balance is None or balance <= 0
                or forecast.raw_minutes is None or forecast.raw_minutes <= 0
                or forecast.base_minutes is None or forecast.expected_cost is None):
            return
        anchor = at - timedelta(seconds=forecast.elapsed_seconds)
        conn.execute(
            "INSERT OR IGNORE INTO forecast_log "
            "(room_code, sampled_at, anchor_at, balance, reason, base_minutes, minutes, factor, expected_cost) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (code, _iso(at), _iso(anchor), str(balance), forecast.reason, str(forecast.base_minutes),
             str(forecast.raw_minutes), str(forecast.factor), str(forecast.expected_cost)),
        )


def conflicted_hours(store, code, start, end) -> set[datetime]:
    """按读数时间而非修订入库时间查找歧义点，两侧扣费区间均不可用于拟合。"""
    with store._conn() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reading_conflicts'").fetchone():
            return set()
        rows = conn.execute(
            "SELECT DISTINCT r.fetched_at FROM reading_conflicts c JOIN readings r ON r.id=c.reading_id "
            "WHERE r.room_code=? AND julianday(r.fetched_at) BETWEEN julianday(?) AND julianday(?)",
            (code, _iso(start), _iso(end)),
        )
        edges = [meter_hour(parse_ts(r["fetched_at"])) for r in rows]
    return {anchor for edge in edges for anchor in (edge - HOUR, edge) if start <= anchor < end}


def _history(store, code, start, end, field):
    with store._conn() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='forecast_log'").fetchone():
            return []
        return conn.execute(
            "SELECT anchor_at, sampled_at, expected_cost, minutes, depletion_error FROM forecast_log "
            "WHERE room_code=? AND status='matched' AND anchor_at>=? AND anchor_at<? "
            f"AND {field}<=? ORDER BY sampled_at",
            (code, _iso(start), _iso(end), _iso(end)),
        ).fetchall()


def matched_predictions(store, code, start, end) -> dict[datetime, Decimal]:
    """每个已结算周期只取首个预先发出的费率预测，不让补查重复计权。"""
    values = {}
    for row in _history(store, code, start, end, "matched_at"):
        anchor = parse_ts(row["anchor_at"])
        expected = number(row["expected_cost"])
        if expected is not None and expected >= 0 and parse_ts(row["sampled_at"]) < anchor + HOUR:
            values.setdefault(anchor, expected)
    return values


def depletion_errors(store, code, through, minutes) -> list[Decimal]:
    """近 90 天相近预测跨度的带符号耗尽误差。历史查看不能引用未来才确认的结果。"""
    values = {}
    minutes = Decimal(str(minutes))
    for row in _history(store, code, through - timedelta(days=90), through, "depletion_matched_at"):
        span, error = number(row["minutes"]), number(row["depletion_error"])
        if span is not None and error is not None and minutes * 3 <= span * 4 <= minutes * 5:
            values.setdefault(row["anchor_at"], error)
    return list(values.values())
