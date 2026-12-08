"""统计口径：今日已花费、最近一小时费用、每日用电趋势。

三个指标的数据来源不同，混用会算错，这里统一定义：

    今日已花费  = todayElectricUsed × 电价
                  todayElectricUsed 随余额响应免费带回；电价来自
                  getElectricUnitPrice，缓存 stats.unit_price_ttl_hours 小时。

    最近一小时  = (上一条余额 − 当前余额) / 间隔小时数
                  平台的 2 小时桶是「累计到现在」的，不能当完整桶用，
                  所以短时速率只能靠本地读数差分。间隔过短（噪声）或过长
                  （错过巡检）都返回不可用，不猜。

    每日趋势    = deviceElectricTrending(MONTH) 的 electricGraph / feeGraph
                  平台按日返回，本地不重复造轮子。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from .balance import to_decimal
from .store import ReadingStore, parse_ts
from .summary import estimate_runtime, format_runtime

log = logging.getLogger("dezhi.stats")

UNIT_PRICE_KEY = "unit_price"


@dataclass(frozen=True)
class HourlyRate:
    """最近一个采样窗口的用电速率。"""

    rate: Decimal | None          # 元/小时
    delta: Decimal | None         # 窗口内花费（元）
    gap_minutes: float | None     # 两条读数的实际间隔
    status: str                   # ok | insufficient_data | too_close | stale | recharge
    prev_at: datetime | None = None
    at: datetime | None = None

    @property
    def usable(self) -> bool:
        return self.status == "ok" and self.rate is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "rate": str(self.rate) if self.rate is not None else None,
            "delta": str(self.delta) if self.delta is not None else None,
            "gap_minutes": round(self.gap_minutes, 1) if self.gap_minutes is not None else None,
            "status": self.status,
            "prev_at": self.prev_at.isoformat(timespec="seconds") if self.prev_at else None,
            "at": self.at.isoformat(timespec="seconds") if self.at else None,
        }


def room_params(cfg: dict[str, Any]) -> dict[str, Any]:
    """按配置拼 roomId / roomType，供需要房间上下文的接口使用。"""
    room = cfg.get("room", {})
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
) -> Decimal | None:
    """电价（元/kWh）：优先取 ``stats.unit_price`` 固定值，否则带缓存调用接口。

    固定电价用于学校/园区统一定价，配了就不再请求电价接口，也不占用请求预算。
    统一保留 4 位小数（如 0.5500），便于报表展示。
    """
    moment = now or datetime.now().astimezone()
    fixed = cfg.get("stats", {}).get("unit_price")
    if fixed not in (None, ""):
        price = to_decimal(fixed)
        if price is not None:
            return price.quantize(Decimal("0.0001"))

    ttl_hours = float(cfg.get("stats", {}).get("unit_price_ttl_hours", 24) or 24)
    cached = store.meta_get(UNIT_PRICE_KEY)
    updated = store.meta_updated_at(UNIT_PRICE_KEY)
    if cached and updated and (moment - updated) <= timedelta(hours=ttl_hours):
        price = to_decimal(cached)
        if price is not None:
            return price

    path = cfg["endpoints"].get("unit_price")
    if not path:
        return None
    try:
        data = client.get(path, params=room_params(cfg))
    except Exception as exc:  # noqa: BLE001 - 电价取不到不应中断查询
        log.warning("取电价失败：%s", exc)
        return None
    price = to_decimal(data)
    if price is not None:
        store.meta_set(UNIT_PRICE_KEY, price, now=moment)
    return price


def fetch_trend(
    client,
    cfg: dict[str, Any],
    *,
    granularity: str = "MONTH",
) -> list[dict[str, Any]]:
    """拉平台趋势，返回 [{label, kwh, fee}]，按时间正序。"""
    path = cfg["endpoints"].get("trend")
    if not path:
        return []
    params = dict(room_params(cfg))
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


def hourly_rate(
    store: ReadingStore,
    room_code: str,
    *,
    window_minutes: int = 60,
    min_gap_minutes: float = 20,
    max_gap_minutes: float = 90,
) -> HourlyRate:
    """用最近两条读数估算「最近一小时」的费用速率。

    之所以按速率而不是绝对差额：巡检间隔会有抖动（±几分钟），
    用 delta / 实际间隔小时数 换算成元/小时，才能和阈值直接比较。
    """
    rows = store.history(room_code, limit=2)
    if len(rows) < 2:
        return HourlyRate(None, None, None, "insufficient_data")
    curr, prev = rows[0], rows[1]
    t_curr = parse_ts(curr.get("fetched_at"))
    t_prev = parse_ts(prev.get("fetched_at"))
    if t_curr is None or t_prev is None:
        return HourlyRate(None, None, None, "insufficient_data")
    gap_minutes = (t_curr - t_prev).total_seconds() / 60.0
    if gap_minutes < min_gap_minutes:
        return HourlyRate(None, None, gap_minutes, "too_close", t_prev, t_curr)
    if gap_minutes > max_gap_minutes:
        return HourlyRate(None, None, gap_minutes, "stale", t_prev, t_curr)

    try:
        delta = Decimal(str(prev["amount"])) - Decimal(str(curr["amount"]))
    except (TypeError, InvalidOperation, ArithmeticError):
        return HourlyRate(None, None, gap_minutes, "insufficient_data", t_prev, t_curr)
    if delta <= 0:
        # 余额上升 = 充值，或抄表还没刷新；不当作「负消耗」
        return HourlyRate(None, delta, gap_minutes, "recharge", t_prev, t_curr)

    rate = delta / (Decimal(str(gap_minutes)) / Decimal(60))
    return HourlyRate(rate.quantize(Decimal("0.01")), delta, gap_minutes, "ok", t_prev, t_curr)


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

    price = fetch_unit_price(client, cfg, store, now=moment)
    if price is not None and reading.unit_price is None:
        reading.unit_price = price

    spike_cfg = cfg["alert"].get("spike", {})
    rate = hourly_rate(
        store,
        room_code,
        window_minutes=int(spike_cfg.get("window_minutes", 60)),
        min_gap_minutes=float(spike_cfg.get("min_gap_minutes", 20)),
        max_gap_minutes=float(spike_cfg.get("max_gap_minutes", 90)),
    ) if room_code else HourlyRate(None, None, None, "insufficient_data")

    burn = store.daily_burn(room_code, days=days, now=moment) if room_code else None
    days_left, hours_left = (None, None)
    if burn and burn > 0 and reading.amount is not None:
        days_left, hours_left = estimate_runtime(reading.amount, burn)

    trend: list[dict[str, Any]] = []
    try:
        trend = fetch_trend(client, cfg, granularity="MONTH")[-days:]
    except Exception as exc:  # noqa: BLE001 - 趋势失败不影响余额
        log.warning("取趋势失败：%s", exc)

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
        "runtime_text": format_runtime(reading.amount, days_left, hours_left),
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
