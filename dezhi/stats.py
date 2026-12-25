"""统计口径：今日已花费、最近一小时费用、每日用电趋势。

三个指标的数据来源不同，混用会算错，这里统一定义：

    今日已花费  = todayElectricUsed × 电价
                  todayElectricUsed 随余额响应免费带回；电价来自
                  getElectricUnitPrice，缓存 stats.unit_price_ttl_hours 小时。

    最近一小时  = 小时表比较相邻扣费周期；其他表按实测间隔折算
                  平台的 2 小时桶是「累计到现在」的，不能当完整桶用，
                  所以短时速率只能靠本地读数差分。间隔过短（噪声）或过长
                  （错过巡检）都返回不可用，不猜。

    每日趋势    = deviceElectricTrending(MONTH) 的 electricGraph / feeGraph
                  平台按日返回，本地不重复造轮子。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, tzinfo
from decimal import Decimal
from typing import Any

from .balance import to_decimal
from .consumption import hourly_meter as uses_hourly_meter, meter_hour
from .models import Room, row_amount, cents, currency_amount
from .store import ReadingStore, parse_ts
from .summary import (
    RUNTIME_MAX_GAP_MINUTES, business_time, daily_average, runtime_forecast, window,
)

log = logging.getLogger("dezhi.stats")

UNIT_PRICE_KEY = "unit_price"

# 今日至少经过 8 小时才参与日均，避免用很短的时段代表全天的用电。
TODAY_MIN_HOURS_FOR_AVG = 8.0


def timezone_of(cfg: dict[str, Any] | None) -> tzinfo:
    """和调度、小时画像采用相同的缺省业务时区。"""
    return business_time(cfg, datetime.now().astimezone()).tzinfo


@dataclass(frozen=True)
class HourlyRate:
    """最近一个采样窗口的用电速率。"""

    rate: Decimal | None          # 元/小时
    delta: Decimal | None         # 窗口内花费（元）
    gap_minutes: float | None     # 两条读数的实际间隔
    status: str                   # ok | insufficient_data | too_close | stale | recharge
    prev_at: datetime | None = None
    at: datetime | None = None
    exact_rate: Decimal | None = None
    hourly_meter: bool = False
    new_charge: bool = True

    @property
    def usable(self) -> bool:
        return self.status == "ok" and self.rate is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "rate": str(self.rate) if self.rate is not None else None,
            "delta": str(self.delta) if self.delta is not None else None,
            "exact_rate": str(self.exact_rate) if self.exact_rate is not None else None,
            "gap_minutes": round(self.gap_minutes, 1) if self.gap_minutes is not None else None,
            "status": self.status,
            "hourly_meter": self.hourly_meter,
            "new_charge": self.new_charge,
            "prev_at": self.prev_at.isoformat(timespec="seconds") if self.prev_at else None,
            "at": self.at.isoformat(timespec="seconds") if self.at else None,
        }


def room_params(cfg: dict[str, Any], resolved: Room | None = None) -> dict[str, Any]:
    """按配置拼 roomId / roomType，供需要房间上下文的接口使用。"""
    room = cfg.get("room", {})
    if resolved and resolved.room_id and resolved.room_type:
        room = {"id": resolved.room_id, "type": resolved.room_type}
    params_cfg = cfg.get("params", {})
    params: dict[str, Any] = {}
    if room.get("id"):
        params[params_cfg.get("room_id", "roomId")] = room["id"]
    if room.get("type"):
        params[params_cfg.get("room_type", "roomType")] = room["type"]
    return params


def fetch_unit_price(
    client,
    cfg: dict[str, Any],
    store: ReadingStore,
    *,
    now: datetime | None = None,
    room: Room | None = None,
) -> Decimal | None:
    """电价（元/kWh）：优先取 ``stats.unit_price`` 固定值，否则带缓存调用接口。

    固定电价用于学校/园区统一定价，配了就不再请求电价接口，也不占用请求预算。
    统一保留 4 位小数（如 0.5500），便于报表展示。
    """
    moment = now or datetime.now().astimezone()
    fixed = cfg.get("stats", {}).get("unit_price")
    if fixed not in (None, ""):
        price = to_decimal(fixed)
        if price is None or price < 0:
            log.warning("配置电价无效，今日花费不可用")
            return None
        return price.quantize(Decimal("0.0001"))
    params = room_params(cfg, room)
    scope = [cfg.get("gateway", {}).get("base_url"), cfg["endpoints"].get("unit_price"),
             params, room.room_code if room else cfg.get("room", {}).get("code")]
    key = UNIT_PRICE_KEY + ":" + hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    ttl_hours = float(cfg.get("stats", {}).get("unit_price_ttl_hours", 24))
    cached = store.meta_get(key)
    updated = store.meta_updated_at(key)
    if cached and updated and timedelta() <= moment - updated < timedelta(hours=ttl_hours):
        price = to_decimal(cached)
        if price is not None and price >= 0:
            return price
    path = cfg["endpoints"].get("unit_price")
    if not path:
        return None
    try:
        data = client.get(path, params=params)
    except Exception as exc:  # noqa: BLE001 - 电价取不到不应中断查询
        log.warning("取电价失败 %s", type(exc).__name__)
        return None
    price = to_decimal(data)
    if price is None or price < 0:
        return None
    store.meta_set(key, price, now=moment)
    return price


def fetch_trend(
    client,
    cfg: dict[str, Any],
    *,
    granularity: str = "MONTH",
    room: Room | None = None,
) -> list[dict[str, Any]]:
    """拉平台趋势，返回 [{label, kwh, fee}]，按时间正序。"""
    path = cfg["endpoints"].get("trend")
    if not path:
        return []
    params = room_params(cfg, room)
    params[cfg["params"].get("time_granularity", "timeGranularity")] = granularity
    data = client.get(path, params=params)
    if not isinstance(data, dict):
        return []
    kwh_map = {str(p.get("x")): to_decimal(p.get("y")) for p in data.get("electricGraph") or []}
    fee_map = {str(p.get("x")): to_decimal(p.get("y")) for p in data.get("feeGraph") or []}
    rows: list[dict[str, Any]] = []
    for key in kwh_map.keys() | fee_map.keys():
        rows.append({
            "label": _label(key, granularity),
            "raw": key,
            "kwh": kwh_map.get(key),
            "fee": fee_map.get(key),
        })
    rows.sort(key=lambda r: r["raw"])
    return rows


def _label(raw: str, granularity: str) -> str:
    if granularity == "MONTH" and len(raw) == 8:
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    if granularity == "YEAR" and len(raw) == 6:
        return f"{raw[:4]}-{raw[4:]}"
    if granularity == "DAY":
        return f"{int(raw):02d}:00" if raw.isdigit() else raw
    return raw


def _meter_rate(store, code, curr, at, minimum, maximum):
    """本周期与上个周期比较。补读只更新展示，不重复告警。"""
    edge = meter_hour(at)
    after = row_amount(curr)
    if after is None:
        return HourlyRate(None, None, None, "insufficient_data")
    rows = store.readings_between(code, edge - timedelta(hours=1), at)
    # 同周期最后一笔扣费才是检测终点。晚些时候的补读沿用原观测间隔。
    observed = at
    newer = after
    baseline = None
    for row in reversed(rows[:-1]):
        stamp, amount = row["_ts"], row_amount(row)
        span = (observed - stamp).total_seconds() / 60
        cycle = meter_hour(stamp)
        # 上个周期可能也有补扣，不能退到补扣前的高余额。
        if baseline is not None and amount != baseline[1]:
            break
        if amount is None:
            return HourlyRate(None, None, span, "insufficient_data", stamp, at)
        if amount < newer:
            return HourlyRate(None, amount - newer, span, "recharge", stamp, at)
        if cycle == edge and amount == after:
            observed = stamp
        if cycle < edge:
            baseline = stamp, amount, span
            if span >= minimum:
                break
        newer = amount
    if baseline is None:
        return HourlyRate(None, None, None, "insufficient_data")
    stamp, before, span = baseline
    if span > maximum:
        return HourlyRate(None, None, span, "stale", stamp, observed)
    if span < minimum:
        return HourlyRate(None, None, span, "too_close", stamp, at)
    delta = before - after
    if not delta:
        return HourlyRate(None, delta, span, "unchanged", stamp, at)
    return HourlyRate(cents(delta), delta, span, "ok", stamp, observed, delta,
                      hourly_meter=True, new_charge=observed == at)


def hourly_rate(
    store: ReadingStore,
    room_code: str,
    *,
    window_minutes: int = 60,
    min_gap_minutes: float = 20,
    max_gap_minutes: float = 90,
    now: datetime | None = None,
    hourly_meter: bool = False,
) -> HourlyRate:
    """用最近一笔达到最小间隔的读数估算「最近一小时」的费用速率。

    之所以按速率而不是绝对差额：巡检间隔会有抖动（±几分钟），
    用 delta / 实际间隔小时数 换算成元/小时，才能和阈值直接比较。
    """
    rows = store.history(room_code, limit=2, through=now)
    if len(rows) < 2:
        return HourlyRate(None, None, None, "insufficient_data")
    curr, prev = rows[0], rows[1]
    t_curr = parse_ts(curr.get("fetched_at"))
    t_prev = parse_ts(prev.get("fetched_at"))
    if t_curr is None or t_prev is None:
        return HourlyRate(None, None, None, "insufficient_data")
    gap_minutes = (t_curr - t_prev).total_seconds() / 60.0
    if hourly_meter and 0 < gap_minutes <= max_gap_minutes:
        return _meter_rate(store, room_code, curr, t_curr, min_gap_minutes, max_gap_minutes)
    if 0 < gap_minutes < min_gap_minutes <= max_gap_minutes:
        # 高频轮询仍需跨足够长的时间来计算速率。向前找起点时，不能跨过
        # 无效读数或可见充值，否则两端净差会掩盖中途的余额变化。
        start = t_curr - timedelta(minutes=max_gap_minutes)
        newer_at, newer_amount = t_curr, row_amount(curr)
        for candidate in reversed(store.readings_between(room_code, start, t_curr)):
            stamp = candidate["_ts"]
            if stamp is None or stamp >= newer_at:
                continue
            amount = row_amount(candidate)
            if amount is None or newer_amount is None:
                return HourlyRate(None, None, None, "insufficient_data")
            if amount < newer_amount:
                rise_gap = (newer_at - stamp).total_seconds() / 60.0
                return HourlyRate(None, amount - newer_amount, rise_gap, "recharge", stamp, newer_at)
            span = (t_curr - stamp).total_seconds() / 60.0
            if span >= min_gap_minutes:
                prev, t_prev, gap_minutes = candidate, stamp, span
                break
            newer_at, newer_amount = stamp, amount
    if gap_minutes < min_gap_minutes:
        return HourlyRate(None, None, gap_minutes, "too_close", t_prev, t_curr)
    if gap_minutes > max_gap_minutes:
        return HourlyRate(None, None, gap_minutes, "stale", t_prev, t_curr)

    before, after = row_amount(prev), row_amount(curr)
    if before is None or after is None or gap_minutes <= 0:
        return HourlyRate(None, None, gap_minutes, "insufficient_data", t_prev, t_curr)
    delta = before - after
    if delta <= 0:
        # 余额上升 = 充值，或抄表还没刷新；不当作「负消耗」
        return HourlyRate(None, delta, gap_minutes, "recharge", t_prev, t_curr)

    rate = delta * 3600 / Decimal(str((t_curr - t_prev).total_seconds()))
    return HourlyRate(cents(rate), delta, gap_minutes, "ok", t_prev, t_curr, rate)


@dataclass(frozen=True)
class BalanceChange:
    """上一次有效余额 → 当前余额的变化。"""

    previous: Decimal | None
    current: Decimal | None
    delta: Decimal | None          # 正数 = 充值/增加，负数 = 消耗
    previous_at: datetime | None
    status: str                    # ok | no_history | no_current

    @property
    def recharged(self) -> bool:
        return self.delta is not None and self.delta > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "previous": str(self.previous) if self.previous is not None else None,
            "current": str(self.current) if self.current is not None else None,
            "delta": str(self.delta) if self.delta is not None else None,
            "previous_at": (
                self.previous_at.isoformat(timespec="seconds") if self.previous_at else None
            ),
            "status": self.status,
            "recharged": self.recharged,
        }


@dataclass(frozen=True)
class DayUsage:
    """一个自然日的用电估算（由余额下降额反推，非电表累计读数）。"""

    day: date
    spend: Decimal | None
    kwh: Decimal | None
    samples: int
    coverage_hours: float
    sufficient: bool
    is_today: bool
    counts_for_average: bool
    max_gap_minutes: float | None = None
    coverage_seconds: int = 0
    gap_seconds: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "spend": str(self.spend) if self.spend is not None else None,
            "kwh": str(self.kwh) if self.kwh is not None else None,
            "samples": self.samples,
            "coverage_hours": round(self.coverage_hours, 2),
            "gap_seconds": self.gap_seconds,
            "sufficient": self.sufficient,
            "is_today": self.is_today,
            "counts_for_average": self.counts_for_average,
            "max_gap_minutes": self.max_gap_minutes,
        }


def balance_change(
    store: ReadingStore,
    room_code: str,
    current: Decimal | None,
    at: datetime | None = None,
) -> BalanceChange:
    """当前余额 vs 该房间上一条有效读数。

    余额上升要识别成「充值/增加」，不能一律显示成消耗；没有历史记录时
    ``status=no_history``，调用方必须显示「暂无历史数据」而不是填 0。
    """
    if current is None:
        return BalanceChange(None, None, None, None, "no_current")
    if not room_code:
        return BalanceChange(None, current, None, None, "no_history")
    moment = at or datetime.now().astimezone()
    row = store.previous(room_code, moment)
    if not row:
        return BalanceChange(None, current, None, None, "no_history")
    previous = row_amount(row)
    if previous is None:
        return BalanceChange(None, current, None, None, "no_history")
    delta = current - previous
    return BalanceChange(previous, current, delta, parse_ts(row.get("fetched_at")), "ok")


def daily_series(
    store: ReadingStore,
    room_code: str,
    *,
    days: int = 7,
    now: datetime,
    unit_price: Decimal | None = None,
    tz: tzinfo | None = None,
    max_gap_minutes: float = RUNTIME_MAX_GAP_MINUTES,
) -> list[DayUsage]:
    """最近 N 个自然日（含今天）的每日用电与电费。

    按日累计有效区间及核对通过的整段断采，排除其他断档和可见充值区间。
    单日有效覆盖低于该窗口的 75% 时标记数据不足。

    今日窗口是 00:00 → now 的部分窗口，覆盖率按已过时长算；不足 8 小时的数据
    仍会展示，但不参与日均。
    """
    if days <= 0:
        raise ValueError("days 必须为正数")
    if not room_code:
        return []
    local_now = now.astimezone(tz) if tz else now
    today = local_now.date()
    out: list[DayUsage] = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        start = datetime.combine(day, dtime.min, tzinfo=local_now.tzinfo)
        end = min(start + timedelta(days=1), local_now)
        if end <= start:
            continue
        window_hours = (end - start).total_seconds() / 3600.0
        # 当天第一笔可由昨日末条与今日首条共同覆盖，仍需有效区间和覆盖率达标。
        usage = window(store, room_code, start, end, min_samples=1, include_gaps=True,
                       max_gap_minutes=max_gap_minutes, through=local_now)
        spend = usage.spend if usage.sufficient else None
        is_today = day == today
        counts = usage.sufficient and (not is_today or window_hours >= TODAY_MIN_HOURS_FOR_AVG)
        kwh = None
        if spend is not None and unit_price and unit_price > 0:
            kwh = (spend / unit_price).quantize(Decimal("0.01"))
        out.append(DayUsage(
            day=day,
            spend=spend,
            kwh=kwh,
            samples=usage.samples,
            coverage_hours=usage.coverage_hours,
            sufficient=usage.sufficient,
            is_today=is_today,
            counts_for_average=counts,
            max_gap_minutes=usage.max_gap_minutes,
            coverage_seconds=usage.coverage_seconds,
            gap_seconds=usage.gap_seconds,
        ))
    return out


def summarize_days(
    series: list[DayUsage],
    unit_price: Decimal | None = None,
) -> dict[str, Any]:
    """把日序列压成「今日 + 近 N 天日均」，并如实报告有效天数。"""
    used = [d for d in series if d.counts_for_average and d.spend is not None]
    avg = None
    avg_kwh = None
    if used:
        avg = daily_average(sum(d.spend for d in used), sum(d.coverage_seconds for d in used))
        if avg is not None and unit_price and unit_price > 0:
            avg_kwh = (avg / unit_price).quantize(Decimal("0.01"))
    today = next((d for d in series if d.is_today), None)
    return {
        "avg": avg,
        "avg_kwh": avg_kwh,
        "valid_days": len(used),
        "total_days": len(series),
        "today": today,
        "today_sufficient": bool(today and today.sufficient),
    }


def build_report(
    client,
    cfg: dict[str, Any],
    store: ReadingStore,
    reading,
    *,
    days: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """组装 report 命令的完整数据。"""
    moment = now or reading.fetched_at
    room_code = reading.room.room_code if reading.room else ""
    stats_cfg = cfg.get("stats", {})
    days = days or int(stats_cfg.get("trend_days", 7) or 7)

    price = reading.unit_price
    if price is None:
        price = fetch_unit_price(client, cfg, store, now=moment, room=reading.room)
    if price is not None and reading.unit_price is None:
        reading.unit_price = price

    spike_cfg = cfg["alert"].get("spike", {})
    rate = hourly_rate(
        store,
        room_code,
        now=moment,
        hourly_meter=uses_hourly_meter(cfg),
        window_minutes=int(spike_cfg.get("window_minutes", 60)),
        min_gap_minutes=float(spike_cfg.get("min_gap_minutes", 20)),
        max_gap_minutes=float(spike_cfg.get("max_gap_minutes", 90)),
    ) if room_code else HourlyRate(None, None, None, "insufficient_data")

    balance = currency_amount(reading.amount, reading.unit, reading.status)
    forecast = runtime_forecast(store, room_code, balance, reading.fetched_at, now=moment, cfg=cfg)
    burn = forecast.average
    days_left, hours_left = forecast.time_left

    trend: list[dict[str, Any]] = []
    try:
        trend = fetch_trend(client, cfg, granularity="MONTH", room=reading.room)[-days:]
    except Exception as exc:  # noqa: BLE001 - 趋势失败不影响余额
        log.warning("取趋势失败 %s", type(exc).__name__)

    return {
        "room": reading.room.as_dict() if reading.room else None,
        "balance": str(reading.amount) if reading.amount is not None else None,
        "today_kwh": str(reading.today_kwh) if reading.today_kwh is not None else None,
        "unit_price": str(price) if price is not None else None,
        "today_spend": str(reading.today_spend) if reading.today_spend is not None else None,
        "hourly_rate": rate.as_dict(),
        "daily_burn": str(burn) if burn is not None else None,
        "days_left": days_left,
        "hours_left": hours_left,
        "runtime_text": forecast.text(),
        "runtime_basis": forecast.as_dict(),
        "window_days": days,
        "trend": trend,
        "at": reading.fetched_at.isoformat(timespec="seconds"),
    }


def format_trend(rows: list[dict[str, Any]]) -> str:
    """把趋势渲染成终端表格 + 迷你条形图（不引入绘图依赖）。"""
    if not rows:
        return "(无趋势数据)"
    fees = [float(r["fee"]) for r in rows if r["fee"] is not None]
    peak = max(fees) if fees else 0.0
    lines = [f"{'日期':<12}{'用电(kWh)':>10}{'费用(元)':>10}  趋势"]
    for row in rows:
        kwh = f"{float(row['kwh']):.2f}" if row["kwh"] is not None else "-"
        fee = f"{float(row['fee']):.2f}" if row["fee"] is not None else "-"
        bar_len = 0
        if row["fee"] is not None and peak > 0:
            bar_len = max(1, round(float(row["fee"]) / peak * 20)) if float(row["fee"]) > 0 else 0
        lines.append(f"{row['label']:<12}{kwh:>10}{fee:>10}  {'█' * bar_len}")
    return "\n".join(lines)
