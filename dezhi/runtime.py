"""「预计可用时长」的优化估算 —— docs/12 推荐算法的生产实现。

与 ``summary.estimate_runtime()``（日均 = 7 天窗口消费 ÷ 固定 7）相比，本模块：

    1. 近期速率   r_recent = 最近 ``recent_hours`` 小时消费区间的加权中位数（元/小时）
    2. 历史日消费 D_hist   = 近 ``history_days`` 天逐日消费的中位数（元/天，仅统计有效日）
    3. 小时画像   p_hour  = 24 小时消费占比画像（``smoothing_hours`` 环形平滑）
    4. 融合       r_eff(t) = scale × D_hist × p_hour(t)
                  scale    = w × (r_recent / r_hist_now) + (1 - w)，w = n_eff / (n_eff + k)
    5. 时间积分   T 满足 ∫₀ᵀ r_eff(t) dt = 余额
    6. 保守值     T_cons  = P75 日消费 + P75 近期速率情景（消费越高时间越短，落时间低分位）

鲁棒性约定：

    - 异常值只按物理上限 ``max_rate`` 过滤（默认 50 元/小时），不做 MAD 上下界裁剪，
      真实高耗与夜间低耗都不会被误删；MAD 只用于置信度评估。
    - 充值造成的余额上升区间天然被跳过（delta < 0 不构成消费区间）；
      **零消费区间（delta == 0）必须保留并计入覆盖率** —— ``amount`` 只有 2 位小数，
      0.01 元 = 持续 1 小时的 18.2 W 负载，宿舍待机永远跨不过这个量化门槛。
    - 数据不足时逐级降级：blend → hist → recent → fallback（返回 None，由调用方保留旧估算）。
    - 小时归属按区间在各地.grey小时内跨越的时长比例分摊（跨整点的区间不再整体记到结束小时）；
      跨午夜的区间，日消费仍整体记入结束日（稀疏采样下无法拆分）。
    - 单位过滤：``readings.unit`` 非 CNY/元（如 kWh）的读数不参与，避免电量口径混入金额计算。

模式（``stats.runtime.mode``）：

    off    不计算（零开销）
    shadow 计算 + 日志对比，邮件仍展示旧算法结果（Phase 1 默认，先观察不切换）
    on     邮件展示新算法 P50 + 保守值；P50 缺失时自动回退旧结果

告警触发逻辑不在本模块职责内，本模块只负责估算与展示。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any, Iterable, Iterator, Sequence
from zoneinfo import ZoneInfo

from .models import row_amount, CURRENCY_UNITS, number
from .store import parse_ts
from .consumption import consumption_intervals, hourly_meter, meter_hour, settled_hours

log = logging.getLogger("dezhi.runtime")

DEFAULTS: dict[str, Any] = {
    "mode": "shadow",
    "recent_hours": 6.0,
    "history_days": 7.0,
    "min_gap_minutes": 10.0,
    "max_gap_minutes": 180.0,
    "min_intervals": 4,
    "max_rate": 50.0,
    "shrink_k": 4.0,
    "weight_min": 0.2,
    "weight_max": 0.9,
    "scale_min": 0.2,
    "scale_max": 10.0,
    "smoothing_hours": 3,
    "min_profile_days": 3,
    "min_day_intervals": 4,
    "min_day_coverage_hours": 20.0,
    "conservative_quantile": 0.75,
    "max_horizon_days": 30.0,
    "min_rate": 0.01,
}

MODES = ("off", "shadow", "on")
# 视为「货币金额」的单位（小写比较）；空字符串/None 表示库里没记单位，放行



# ------------------------------------------------------------------ 配置
def _coerce(value: Any, default: Any) -> Any:
    """按默认值类型收敛配置，非法值抛 TypeError/ValueError 由调用方兜底。"""
    if isinstance(default, bool):
        return bool(value)
    if isinstance(default, int):
        return int(float(value))
    if isinstance(default, float):
        return float(value)
    return str(value)


def _safe_zone(name: str):
    try:
        return ZoneInfo(name or "Asia/Shanghai")
    except (KeyError, ValueError):
        log.warning("业务时区不可用，使用 Asia/Shanghai")
        return ZoneInfo("Asia/Shanghai")


def settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """合并 ``stats.runtime`` 配置并做边界收敛；非法项告警后用默认值。"""
    stats = (cfg or {}).get("stats", {}) or {}
    raw = stats.get("runtime") or {}
    if not isinstance(raw, dict):
        raw = {}
    s: dict[str, Any] = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        if raw.get(key) is None:
            continue
        try:
            s[key] = _coerce(raw[key], default)
        except (TypeError, ValueError):
            log.warning("stats.runtime.%s=%r 非法，使用默认 %s", key, raw[key], default)
    s["_tz"] = _safe_zone(str(stats.get("timezone") or "").strip())
    s["hourly_meter"] = hourly_meter(cfg)

    selected = raw.get("mode", DEFAULTS["mode"])
    mode = ("on" if selected else "off") if isinstance(selected, bool) else str(selected).strip().lower()
    if mode not in MODES:
        log.warning("stats.runtime.mode=%r 非法（可选 off/shadow/on），按 shadow 处理", raw.get("mode"))
        mode = "shadow"
    s["mode"] = mode

    # 边界收敛：防止配置把算法推到退化状态
    s["recent_hours"] = min(max(s["recent_hours"], 0.5), 48.0)
    s["history_days"] = min(max(s["history_days"], 1.0), 90.0)
    if s["max_gap_minutes"] <= s["min_gap_minutes"]:
        log.warning(
            "stats.runtime.max_gap_minutes(%s) <= min_gap_minutes(%s)，已修正为 min+1",
            s["max_gap_minutes"], s["min_gap_minutes"],
        )
        s["max_gap_minutes"] = s["min_gap_minutes"] + 1.0
    s["min_intervals"] = max(int(s["min_intervals"]), 1)
    if s["max_rate"] <= 0:
        log.warning("stats.runtime.max_rate=%r 非法，使用默认 %s", raw.get("max_rate"), DEFAULTS["max_rate"])
        s["max_rate"] = DEFAULTS["max_rate"]
    s["shrink_k"] = max(s["shrink_k"], 0.1)
    s["weight_min"] = min(max(s["weight_min"], 0.0), 1.0)
    s["weight_max"] = min(max(s["weight_max"], 0.0), 1.0)
    if s["weight_min"] > s["weight_max"]:
        s["weight_min"], s["weight_max"] = s["weight_max"], s["weight_min"]
    s["scale_min"] = max(s["scale_min"], 1e-6)
    s["scale_max"] = max(s["scale_max"], s["scale_min"])
    smoothing = max(int(s["smoothing_hours"]), 1)
    if smoothing % 2 == 0:
        smoothing += 1
    s["smoothing_hours"] = min(max(smoothing, 1), 7)
    s["min_profile_days"] = max(int(s["min_profile_days"]), 1)
    s["min_day_intervals"] = max(int(s["min_day_intervals"]), 1)
    s["min_day_coverage_hours"] = min(max(s["min_day_coverage_hours"], 0.0), 24.0)
    s["conservative_quantile"] = min(max(s["conservative_quantile"], 0.5), 0.99)
    s["max_horizon_days"] = min(max(s["max_horizon_days"], 1.0), 365.0)
    s["min_rate"] = max(s["min_rate"], 0.0)
    return s


# ------------------------------------------------------------------ 结果对象
def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


@dataclass(frozen=True)
class RuntimeEstimate:
    """一次「预计可用时长」估算的完整结果。

    method:  blend（近期+历史融合）| hist（仅历史画像）| recent（仅近期速率）
             | zero_balance（余额≤0）| fallback（数据不足，无结果）
    notes:   降级/过滤原因，供日志与回测归因。
    """

    hours_p50: float | None = None
    hours_cons: float | None = None
    rate_recent: float | None = None
    rate_hist_now: float | None = None
    scale: float | None = None
    weight_recent: float = 0.0
    confidence: str = "low"          # high | medium | low
    method: str = "fallback"
    notes: tuple[str, ...] = ()
    samples: int = 0                 # 近期窗口内的消费区间数
    intervals: int = 0               # 全窗口有效消费区间数
    coverage_hours: float = 0.0      # 有效区间总时长
    valid_days: int = 0              # 参与画像的有效天数
    truncated: bool = False          # 触达 max_horizon_days 积分上限（结果为下限值）

    @property
    def days_p50(self) -> float | None:
        return None if self.hours_p50 is None else round(self.hours_p50 / 24.0, 1)

    @property
    def days_cons(self) -> float | None:
        return None if self.hours_cons is None else round(self.hours_cons / 24.0, 1)

    def as_dict(self) -> dict[str, Any]:
        return {
            "hours_p50": _r(self.hours_p50),
            "hours_cons": _r(self.hours_cons),
            "days_p50": self.days_p50,
            "days_cons": self.days_cons,
            "rate_recent": _r(self.rate_recent),
            "rate_hist_now": _r(self.rate_hist_now),
            "scale": _r(self.scale),
            "weight_recent": _r(self.weight_recent, 3),
            "confidence": self.confidence,
            "method": self.method,
            "notes": list(self.notes),
            "samples": self.samples,
            "intervals": self.intervals,
            "coverage_hours": _r(self.coverage_hours),
            "valid_days": self.valid_days,
            "truncated": self.truncated,
        }


def shadow_compare(
    days_old: float | None,
    hours_old: float | None,
    est: RuntimeEstimate,
) -> dict[str, Any]:
    """新旧算法对比快照，供 shadow 模式日志与回测归档。"""
    delta = None
    if hours_old is not None and est.hours_p50 is not None:
        delta = round(est.hours_p50 - hours_old, 2)
    return {"old_hours": hours_old, "old_days": days_old, "delta_hours": delta, "new": est.as_dict()}


# ------------------------------------------------------------------ 鲁棒统计
def _weighted_median(values: Sequence[float], weights: Sequence[float]) -> float:
    pairs = sorted(zip(values, weights))
    total = sum(weights)
    if total <= 0:
        return median(values)
    acc = 0.0
    for value, weight in pairs:
        acc += weight
        if acc >= total / 2:
            return value
    return pairs[-1][0]


def _mad(values: Sequence[float]) -> float:
    med = median(values)
    return median([abs(v - med) for v in values])


def _quantile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("empty")
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


# ------------------------------------------------------------------ 消费区间
def _bucket_shares(start: datetime, end: datetime, tz) -> dict[tuple[str, int], float]:
    """区间在各 ``(自然日, 小时)`` 桶内的时长占比。

    与只按小时归桶的 ``_hour_shares`` 不同，这里把「日」也作为桶键的一部分：
    docs/14 §P1-5 的跨午夜缺陷正是「小时已分摊、日归属却整体记到结束日」——
    一条 ``[23:00, 00:00]`` 的区间会被整段记到次日，导致次日 23 点档位被重复计入、
    首日 23 点档位缺失，画像相位失真（实测 ``r_hist_now`` 高估 6.7%）。

    小时边界按配置时区（tz）对齐，而不是按读数原始偏移，避免 UTC 读数在
    ``Asia/Shanghai`` 下整段错位 8 小时。
    """
    buckets: dict[tuple[str, int], float] = {}
    cursor = start
    while cursor < end:
        local = cursor.astimezone(tz)
        nxt_local = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        nxt = min(nxt_local.astimezone(cursor.tzinfo), end)
        if nxt <= cursor:  # 防御 DST 回拨造成的零长度步进
            nxt = end
        key = (local.date().isoformat(), local.hour)
        buckets[key] = buckets.get(key, 0.0) + (nxt - cursor).total_seconds() / 3600.0
        cursor = nxt
    total = sum(buckets.values()) or 1.0
    return {k: v / total for k, v in buckets.items()}


def _hour_shares(start: datetime, end: datetime, tz) -> dict[int, float]:
    """区间在各小时桶内的时长占比（跨日聚合，保留旧接口）。"""
    shares: dict[int, float] = {}
    for (_day, hour), share in _bucket_shares(start, end, tz).items():
        shares[hour] = shares.get(hour, 0.0) + share
    return shares


def _daily_totals(intervals: list[dict], s: dict[str, Any]) -> dict[str, float]:
    """按自然日分摊后的消费总额（元），供画像与回测归因使用。

    docs/14 §P1-5 的修法：跨午夜的区间按在各地自然日内的时长比例分摊，
    而不是整体记入结束日。返回 ``{YYYY-MM-DD: 消费额}``。
    """
    tz = s["_tz"]
    totals: dict[str, float] = {}
    for iv in intervals:
        delta_f = float(iv["delta"])
        for (day, _hour), share in _bucket_shares(iv["start"], iv["end"], tz).items():
            totals[day] = totals.get(day, 0.0) + delta_f * share
    return totals


def _intervals(rows: Iterable[dict], s: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """把升序读数切成消费区间；充值（delta < 0）与过短/过长间隔不计入。

    返回 ``(intervals, notes)``。区间字段：
    ``start``/``end``（datetime）、``gap``（小时）、``delta``（Decimal 元）、
    ``rate``（元/小时）、``zero``（delta == 0，零消费区间）。

    **零消费区间必须保留**（docs/14 §P0-2）：``amount`` 只有 2 位小数，
    0.01 元 = 持续 1 小时的 18.2 W 负载，宿舍待机（路由器 10 W）永远跨不过这个
    量化门槛。若按 ``delta > 0`` 过滤，待机房间的每日有效时长永远不达
    ``min_day_coverage_hours``，画像建不起来 → 永久 fallback。
    """
    notes: list[str] = []
    min_gap = s["min_gap_minutes"] / 60.0
    out: list[dict] = []
    skipped_unit = 0
    skipped_bad = 0
    points = []
    for row in rows:
        stamp = row.get("_ts") or parse_ts(row.get("fetched_at"))
        amount = row_amount(row)
        if stamp is None or amount is None:
            if str(row.get("unit", "CNY")).strip().lower() not in CURRENCY_UNITS:
                skipped_unit += 1
            else:
                skipped_bad += 1
        points.append(dict(row, _ts=stamp))
    intervals = settled_hours if s.get("hourly_meter") else consumption_intervals
    for segment in intervals(points, timedelta(minutes=s["max_gap_minutes"])):
        gap = (segment.end - segment.start).total_seconds() / 3600.0
        if segment.spend is None or gap < min_gap:
            continue
        out.append({
            "start": segment.start, "end": segment.end, "gap": gap, "delta": segment.spend,
            "rate": float(segment.spend) / gap, "zero": segment.spend == 0,
        })
    if skipped_unit:
        notes.append(f"已忽略 {skipped_unit} 条非货币单位（如 kWh）读数")
    if skipped_bad:
        notes.append(f"已忽略 {skipped_bad} 条时间戳/金额无法解析的读数")
    return out, notes


def _clean(intervals: list[dict], max_rate: float) -> list[dict]:
    """只按物理上限过滤：0 ≤ rate ≤ max_rate。MAD 不参与，避免误删真实高耗/夜间低耗。"""
    return [iv for iv in intervals if 0 <= iv["rate"] <= max_rate]


def _daily_profile(
    intervals: list[dict],
    s: dict[str, Any],
    notes: list[str] | None = None,
) -> tuple[float | None, float | None, list[float], int]:
    """从有效区间构造历史日消费与 24 小时画像。

    有效日 = 当日区间数 ≥ ``min_day_intervals`` 且有效区间总时长 ≥ ``min_day_coverage_hours``
    （用区间时长和，而不是首尾跨度，中间断档不算已覆盖）。

    **日归属按区间在各自然日内的时长比例分摊**（docs/14 §P1-5）：跨午夜的区间
    不再整体记到结束日。否则 ``[23:00, 00:00]`` 会同时造成「首日 23 点档位缺失」
    与「次日 23 点档位翻倍」，画像相位失真。

    返回 ``(D_hist, D_p75, p_hour[24], 有效天数)``；有效日不足时 D_hist/D_p75 为 None。
    """
    tz = s["_tz"]
    by_day: dict[str, dict[str, Any]] = {}
    for iv in intervals:
        delta_f = float(iv["delta"])
        touched: set[str] = set()
        for (day, hour), share in _bucket_shares(iv["start"], iv["end"], tz).items():
            slot = by_day.setdefault(
                day, {"total": 0.0, "coverage": 0.0, "count": 0, "hours": [0.0] * 24, "observed": [0.0] * 24},
            )
            slot["total"] += delta_f * share
            slot["hours"][hour] += delta_f * share
            slot["observed"][hour] += iv["gap"] * share
            slot["coverage"] += iv["gap"] * share
            if day not in touched:
                slot["count"] += 1
                touched.add(day)

    daily: list[float] = []
    shares: list[list[float]] = []
    for _key, slot in sorted(by_day.items()):
        total = slot["total"]
        if (
            total <= 0
            or slot["count"] < s["min_day_intervals"]
            or slot["coverage"] < s["min_day_coverage_hours"]
        ):
            continue
        mean = total / slot["coverage"]
        daily.append(24 * mean)
        rates = [x / h if h else mean for x, h in zip(slot["hours"], slot["observed"])]
        if min(slot["observed"]) == 0 and notes is not None and "缺采小时按当日有效均速补估" not in notes:
            notes.append("缺采小时按当日有效均速补估")
        shares.append([x / sum(rates) for x in rates])

    if len(daily) < s["min_profile_days"]:
        return None, None, [1.0 / 24.0] * 24, len(daily)

    d_hist = median(daily)
    d_p75 = _quantile(daily, s["conservative_quantile"])
    flat = [median([sh[h] for sh in shares]) for h in range(24)]
    width = s["smoothing_hours"]
    half = width // 2
    smooth = []
    for h in range(24):
        window = [flat[(h + o) % 24] for o in range(-half, half + 1)]
        smooth.append(sum(window) / len(window))
    total = sum(smooth)
    if total <= 1e-12:
        # 错峰扣费可能使逐小时中位数全部为零。改用有效日合并分布。
        smooth = [sum(sh[h] * d for sh, d in zip(shares, daily)) for h in range(24)]
        total = sum(smooth)
        if notes is not None:
            notes.append("小时扣费分散，按跨日合并占比估算")
    if not math.isfinite(total) or total <= 0 or min(smooth) < 0:
        return None, None, [1 / 24] * 24, len(daily)
    return d_hist, d_p75, [x / total for x in smooth], len(daily)


# ------------------------------------------------------------------ 时间积分
def _walk(start: datetime, horizon: float) -> Iterator[tuple[datetime, float]]:
    """从 start 起按整点对齐步进，产出 ``(cursor, dt)``；总时长恰为 horizon。

    第一段不足 1 小时时按实际分钟数计，保证起始时刻非整点也不错位。
    """
    if start.tzinfo is None:  # 防御：调用方应传 aware datetime
        start = start.astimezone()
    cursor = start
    t = 0.0
    while t < horizon - 1e-9:
        nxt = min(
            cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
            start + timedelta(hours=horizon),
        )
        dt = (nxt - cursor).total_seconds() / 3600.0
        yield cursor, dt
        t += dt
        cursor = nxt


def _time_to_empty(
    balance: float,
    start: datetime,
    daily: float,
    profile: Sequence[float],
    scale: float,
    s: dict[str, Any],
) -> tuple[float | None, bool]:
    """求 T 使 ∫₀ᵀ daily × profile(hour) × scale dt = balance（小时）。

    返回 ``(T, truncated)``：

    * 只有 ``rate <= 0`` 的小时才只推进时间不扣余额（画像零档位不应产生无限时长）。
      **不要用 ``min_rate`` 上抬** —— docs/14 §0.3 实测证明 ``max(rate, min_rate)`` 兜底
      会把低耗房间的速率抬成 0.01，反而制造 −20% 偏差；``max_horizon_days`` 已经界定了
      积分上限，对「无限时长」的担忧是多余的。
    * 超过 ``max_horizon_days`` 仍未耗尽时返回上限值并置 ``truncated=True``
      （docs/14 §P0-3）。余额越充足越不该静默返回 None —— 那会让调用方回退到
      偏差最大的旧口径（充值场景下旧口径直接返回 0）。
    """
    if balance <= 0:
        return 0.0, False
    if (not math.isfinite(daily) or daily <= 0 or not math.isfinite(scale) or scale <= 0
            or len(profile) != 24 or any(not math.isfinite(x) or x < 0 for x in profile)
            or not math.isclose(sum(profile), 1.0, abs_tol=1e-9)):
        return None, False
    tz = s["_tz"]
    horizon = s["max_horizon_days"] * 24.0
    remaining = float(balance)
    for cursor, dt in _walk(start, horizon):
        rate = daily * profile[cursor.astimezone(tz).hour] * scale
        if rate <= 0:
            continue
        capacity = rate * dt
        if remaining <= capacity:
            elapsed = (cursor - start).total_seconds() / 3600.0
            return round(elapsed + remaining / rate, 3), False
        remaining -= capacity
    return horizon, True


def projected_spend(prep: "_Prepared", start: datetime, hours: float) -> float | None:
    """按融合速率投影 [start, start+hours) 的消费（元），供回测对比。"""
    if prep.method == "recent" and prep.r_recent is not None:
        return prep.r_recent * hours
    if prep.daily is None or prep.scale <= 0:
        return None
    tz = prep.s["_tz"]
    total = 0.0
    for cursor, dt in _walk(start, hours):
        total += prep.daily * prep.profile[cursor.astimezone(tz).hour] * prep.scale * dt
    return total


# ------------------------------------------------------------------ 数据准备
@dataclass(frozen=True)
class _Prepared:
    """融合阶段产物：estimate 与回测投影共用，避免两处各算一套。"""

    s: dict[str, Any]
    intervals: list[dict]
    recent: list[dict]
    r_recent: float | None
    n_eff: float
    sigma: float
    daily: float | None
    d_p75: float | None
    profile: list[float]
    r_hist_now: float | None
    valid_days: int
    coverage_hours: float
    w: float
    scale: float
    scale_cons: float
    method: str
    notes: list[str] = field(default_factory=list)
    med_rate: float | None = None      # 近期逐区间速率加权中位数，仅用于异常检测/置信度
    r_hist_win: float | None = None    # 历史画像在近期窗口上的平均速率（scale 分母）


def _prepare(store, room_code: str, now: datetime, s: dict[str, Any]) -> _Prepared | None:
    """加载窗口数据并完成区间构造与融合；数据不足返回 None。"""
    anchor = meter_hour(now) if s.get("hourly_meter") else now
    start = anchor - timedelta(days=s["history_days"])
    try:
        rows = store.readings_between(room_code, start, now)
    except AttributeError:
        # 兼容旧 store（无 readings_between）：退回 history(limit=2000)
        rows = [
            row for row in store.history(room_code, limit=2000)
            if (ts := parse_ts(row.get("fetched_at"))) is not None and start <= ts <= now
        ]
        rows = sorted(rows, key=lambda r: parse_ts(r["fetched_at"]))
    if len(rows) < 2:
        return None

    notes: list[str] = []
    intervals, iv_notes = _intervals(rows, s)
    notes.extend(iv_notes)
    intervals = _clean(intervals, s["max_rate"])
    if not intervals:
        notes.append("窗口内没有满足采样间隔的有效消费区间")
        return _Prepared(
            s, [], [], None, 0.0, 0.0, None, None, [1 / 24] * 24, None, 0,
            0.0, 0.0, 1.0, 1.0, "fallback", notes,
        )

    coverage = sum(iv["gap"] for iv in intervals)

    recent_cutoff = anchor - timedelta(hours=s["recent_hours"])
    recent = []
    for iv in intervals:
        if iv["end"] <= recent_cutoff:
            continue
        if iv["start"] < recent_cutoff:
            gap = (iv["end"] - recent_cutoff).total_seconds() / 3600
            iv = dict(iv, start=recent_cutoff, gap=gap, delta=iv["delta"] * Decimal(str(gap / iv["gap"])))
        recent.append(iv)
    recent_rates = [iv["rate"] for iv in recent]
    weights = [min(iv["gap"], 1.0) for iv in recent]

    r_recent: float | None = None
    med_rate: float | None = None
    n_eff = 0.0
    sigma = 0.0
    if len(recent) >= s["min_intervals"] and sum(weights) > 0:
        # P1-1：近期速率用比率估计量 Σdelta/Σgap，对 0.01 元量化与平台阶梯刷新滞后都免疫
        #（滞后只改变 delta 的时间分布，不改变 Σdelta 与 Σgap 的比值）。
        # 必须纳入零消费区间（delta == 0），但排除充值（delta < 0 区间在 _intervals 已剔除）。
        # 逐区间速率的中位数只用于异常检测与置信度，不再当速率估计量。
        tot_d = sum(float(iv["delta"]) for iv in recent)
        tot_g = sum(iv["gap"] for iv in recent)
        r_recent = tot_d / tot_g if tot_g > 0 else None
        med_rate = _weighted_median(recent_rates, weights)
        n_eff = (sum(weights) ** 2) / sum(w * w for w in weights)
        sigma = 1.4826 * _mad(recent_rates) / max(n_eff ** 0.5, 1e-9)
        if sigma == 0 and len(recent) >= 3:
            # docs/14 §P2-1：sigma=0 不是「数据质量好」，而是 0.01 元量化把所有区间
            # 速率压成同一个值。此时 rel=0 会让 _confidence 只剩样本数条件，虚高成 high。
            notes.append("近期区间速率的 MAD 为零（可能受 0.01 元量化限制），置信度降级为 medium")
    elif recent_rates:
        notes.append(f"近期区间不足（{len(recent_rates)} < {s['min_intervals']}），仅用历史画像")
    else:
        notes.append(f"近期 {s['recent_hours']:.0f} 小时无消费区间")

    daily, d_p75, profile, valid_days = _daily_profile(intervals, s, notes)

    r_hist_now = daily * profile[now.astimezone(s["_tz"]).hour] if daily is not None else None
    r_hist_win = None
    if daily is not None and recent:
        r_hist_win = daily * sum(
            iv["gap"] * sum(profile[h] * share for h, share in _hour_shares(iv["start"], iv["end"], s["_tz"]).items())
            for iv in recent
        ) / sum(iv["gap"] for iv in recent)
    w, scale, scale_cons, method = 0.0, 1.0, 1.0, "hist"

    if daily is None:
        # 历史画像不可用：仅近期速率
        method = "recent"
        if r_recent is None or r_recent <= 0:
            method = "fallback"
            notes.append("历史画像与近期速率均不可用")
        else:
            notes.append("历史数据不足，按近期恒定速率估算")
            w, scale, scale_cons = 1.0, 1.0, 1.0
    elif r_recent is None:
        method = "hist"
        notes.append("近期样本不足，仅按历史画像估算")
    elif r_recent <= 0:
        # P1-1 副作用：近期窗口全是零消费区间时比率估计量给 0，不能拿它去压低画像
        method = "hist"
        notes.append(
            f"近期 {s['recent_hours']:.0f} 小时无消费区间（余额未变化），仅用历史画像"
        )
    elif r_hist_win is not None and r_hist_win <= 0:
        # 画像在近期窗口上均值为 0 但近期有消费：近期恒定速率兜底
        method = "recent"
        notes.append("历史画像近期窗口均值为 0，按近期速率兜底")
        w, scale, scale_cons = 1.0, 1.0, 1.0
    elif r_hist_win:
        method = "blend"
        w = n_eff / (n_eff + s["shrink_k"])
        w = min(max(w, s["weight_min"]), s["weight_max"])
        # P1-6：分母用窗口对齐的 r_hist_win，不再用单小时 r_hist_now
        scale = min(max(w * (r_recent / r_hist_win) + (1 - w), s["scale_min"]), s["scale_max"])
        if recent_rates:
            r_p75 = _quantile(recent_rates, s["conservative_quantile"])
            scale_cons = min(
                max(w * (r_p75 / r_hist_win) + (1 - w), s["scale_min"]), s["scale_max"],
            )

    return _Prepared(
        s=s, intervals=intervals, recent=recent, r_recent=r_recent, n_eff=n_eff,
        sigma=sigma, daily=daily, d_p75=d_p75, profile=profile, r_hist_now=r_hist_now,
        valid_days=valid_days, coverage_hours=coverage, w=w, scale=scale,
        scale_cons=scale_cons, method=method, notes=notes, med_rate=med_rate,
        r_hist_win=r_hist_win,
    )


def _confidence(prep: _Prepared) -> str:
    if prep.method == "fallback" or any("缺采" in n or "分散" in n for n in prep.notes):
        return "low"
    if prep.sigma == 0 and len(prep.recent) >= 3:
        # docs/14 §P2-1：区间速率全同 → 受 0.01 元量化限制，不允许 high。
        return "medium"
    if prep.method == "hist":
        return "medium" if prep.valid_days >= 5 else "low"
    if prep.r_recent is None or prep.r_recent <= 0:
        return "low"
    rel = prep.sigma / prep.r_recent
    if prep.n_eff >= 8 and prep.valid_days >= 5 and rel <= 0.3:
        return "high"
    if prep.n_eff >= 4 and prep.valid_days >= 3 and rel <= 0.6:
        return "medium"
    return "low"


# ------------------------------------------------------------------ 主入口
def estimate_time_to_empty(
    store,
    room_code: str,
    balance: Decimal | float | None,
    now: datetime,
    cfg: dict[str, Any] | None,
) -> RuntimeEstimate:
    """估算余额还能用多久。返回完整结果对象；数据不足时 method=fallback、hours 为 None。"""
    s = settings(cfg)
    notes: list[str] = []
    balance = number(balance)
    if balance is None:
        return RuntimeEstimate(method="fallback", notes=("余额缺失",), samples=0, intervals=0)
    if balance <= 0:
        return RuntimeEstimate(
            0.0, 0.0, confidence="high", method="zero_balance", notes=("余额已耗尽",),
        )
    if not room_code:
        return RuntimeEstimate(method="fallback", notes=("房间编码缺失",))

    prep = _prepare(store, room_code, now, s)
    if prep is None:
        return RuntimeEstimate(method="fallback", notes=("窗口内读数不足 2 条",))

    method = prep.method
    if method == "fallback":
        return RuntimeEstimate(
            None, None, prep.r_recent, None, None, prep.w, "low", method,
            tuple(prep.notes), len(prep.recent), len(prep.intervals),
            prep.coverage_hours, prep.valid_days,
        )
    if method == "recent" and (prep.r_recent is None or prep.r_recent <= 0):
        return RuntimeEstimate(
            None, None, prep.r_recent, None, None, prep.w, "low", "fallback",
            tuple(prep.notes), len(prep.recent), len(prep.intervals),
            prep.coverage_hours, prep.valid_days,
        )

    anchor = meter_hour(now) if s["hourly_meter"] else now
    if method == "recent":
        t50 = float(balance) / prep.r_recent if prep.r_recent else None
        t_cons = t50
        horizon = s["max_horizon_days"] * 24
        truncated = t50 is not None and t50 > horizon
        if truncated:
            t50 = horizon
        rates = [iv["rate"] for iv in prep.recent]
        if rates and t50 is not None:
            # 保守值：按近期速率 P75（高消费情景，时间更短）
            t_cons = float(balance) / max(_quantile(rates, s["conservative_quantile"]), 1e-9)
            if t_cons > t50:
                t_cons = t50
    else:
        t50, truncated = _time_to_empty(
            float(balance), anchor, prep.daily, prep.profile, prep.scale, s,
        )
        t_cons, _trunc_cons = _time_to_empty(
            float(balance), anchor, prep.d_p75 or prep.daily, prep.profile, prep.scale_cons, s,
        )
        if t_cons is not None and t50 is not None and t_cons > t50:
            # 保守值口径上应不晚于 P50（高消费情景）；数值兜底防画像分位倒挂
            t_cons = t50

    elapsed = (now - anchor).total_seconds() / 3600
    return RuntimeEstimate(
        max(0.0, t50 - elapsed) if t50 is not None else None,
        max(0.0, t_cons - elapsed) if t_cons is not None else None, prep.r_recent, prep.r_hist_now,
        prep.scale if method == "blend" else None,
        prep.w, _confidence(prep), method, tuple(prep.notes),
        len(prep.recent), len(prep.intervals), prep.coverage_hours, prep.valid_days,
        truncated,
    )
