"""日报 / 周报的统计口径与发送时机。

数据全部来自本地 ``readings``，不额外请求平台接口：

    窗口消费 = 相邻读数中「余额下降」的部分累加
               充值造成的余额上升不计为负消费；
               两次读数之间「先充值后消费」会低估，这是稀疏采样的固有限制。

    数据充分 = 有效读数 ≥2 且窗口覆盖率 ≥ 75%
               24h 需覆盖 ≥18h，7d 需覆盖 ≥126h；
               不足时邮件明确标注「数据不足」，不把部分数据当完整周期。

日报与周报通过 meta 和 summary_delivery 管理周期占位与回执，发送动作由 CLI 负责。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from .models import BalanceReading, cents, currency_amount, money_text, row_amount
from zoneinfo import ZoneInfo
from .runtime import settings as runtime_settings
from .runtime import RuntimeEstimate, estimate_time_to_empty, shadow_compare
from .store import ReadingStore, parse_ts
from .consumption import MeterHour, balance_anchor, consumption_intervals, hourly_meter, meter_hour, settled_hours
from .calibration import adjustment, decimal_cost
from .forecast import curve_minutes, weekly_rates
from .levels import load_level_config
from .weekly import weekly_review

log = logging.getLogger("dezhi.summary")

DAILY_KEY = "daily_summary_date"
WEEKLY_KEY = "weekly_summary_week"
MIN_COVERAGE_RATIO = 0.75
RUNTIME_MAX_GAP_MINUTES = 180.0
MAIL_HORIZON_MINUTES = 30 * 24 * 60  # 与余额看板相同：超过 30 天不显示具体时点。
RATE_HOLD = timedelta(hours=3)
# 原本两次 30 分钟轮询可积累一小时证据。加密采样时保留这个时长门槛。
RATE_RECOVERY_COVERAGE = timedelta(hours=1)


@dataclass(frozen=True)
class WindowUsage:
    """一个统计窗口内的消费估算。"""

    spend: Decimal | None
    samples: int
    coverage_hours: float
    window_hours: float
    sufficient: bool
    first_at: datetime | None = None
    last_at: datetime | None = None
    max_gap_minutes: float | None = None
    required_hours: float | None = None
    prev_gap_minutes: float | None = None
    coverage_seconds: int = 0
    stale: bool = False
    last_row: dict | None = None
    invalid_samples: int = 0
    visible_drop: Decimal | None = None
    suspect_intervals: int = 0
    gap_seconds: int = 0
    cycles: tuple[MeterHour, ...] = ()

    def kwh(self, unit_price: Decimal | None) -> Decimal | None:
        if self.spend is None or unit_price is None or unit_price <= 0:
            return None
        return (self.spend / unit_price).quantize(Decimal("0.01"))

    def as_dict(self, unit_price: Decimal | None = None) -> dict[str, Any]:
        kwh = self.kwh(unit_price)
        return {
            "spend": str(self.spend) if self.spend is not None else None,
            "spend_text": _fmt2(self.spend),
            "kwh": str(kwh) if kwh is not None else None,
            "kwh_text": _fmt2(kwh),
            "samples": self.samples,
            "invalid_samples": self.invalid_samples,
            "visible_drop": _fmt2(self.visible_drop),
            "coverage_seconds": self.coverage_seconds,
            "sampled_seconds": self.coverage_seconds - self.gap_seconds,
            "gap_seconds": self.gap_seconds,
            "unknown_seconds": max(0, round(self.window_hours * 3600) - self.coverage_seconds),
            "coverage_hours": round(self.coverage_hours, 1),
            "window_hours": self.window_hours,
            "window_minutes": round(self.window_hours * 60.0, 1),
            "max_gap_minutes": self.max_gap_minutes,
            "prev_gap_minutes": self.prev_gap_minutes,
            "required_hours": (
                round(self.required_hours, 2) if self.required_hours is not None else None
            ),
            "sufficient": self.sufficient,
        }


def _fmt2(value: Decimal | None) -> str | None:
    return money_text(value) if value is not None else None


def _signed2(value: Decimal | None) -> str | None:
    return money_text(value, signed=True) if value is not None else None


def _parse_at(text: Any, *, default: str = "22:00") -> dtime | None:
    raw = str(text or default).strip()
    try:
        return datetime.strptime(raw, "%H:%M").time()
    except ValueError:
        log.warning("汇总时间格式错误：%r，已忽略", text)
        return None


def _section(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    stats = (cfg or {}).get("stats", {}) or {}
    value = stats.get(name) or {}
    return value if isinstance(value, dict) else {}


def window(
    store: ReadingStore,
    room_code: str,
    start: datetime,
    end: datetime,
    *,
    min_ratio: float = MIN_COVERAGE_RATIO,
    min_samples: int = 2,
    min_span_hours: float | None = None,
    max_gap_minutes: float | None = None,
    through: datetime | None = None,
    include_gaps: bool = False,
) -> WindowUsage:
    """读取一个窗口并判定数据是否充分。

    默认口径（日报 / 周报）：``coverage >= 窗口 × 75%``。

    ``min_span_hours`` 用于**采样间隔本身就大于窗口比例要求**的场景（例如 30 分钟
    轮询 + 60 分钟窗口：正常情况下首尾读数跨度只有 0.5 小时，永远达不到 0.75 小时，
    会把「采样能力不足」误报成「数据缺失」）。传入后要求降为
    ``min(窗口 × min_ratio, min_span_hours)``，即「至少覆盖一个采样周期」。
    无论哪种口径，都必须先满足 ``samples >= min_samples``。
    """
    hours = max((end - start).total_seconds() / 3600.0, 0.0)
    required = hours * min_ratio
    if min_span_hours is not None:
        required = min(required, max(float(min_span_hours), 0.0))
    if not room_code:
        return WindowUsage(None, 0, 0.0, hours, False, required_hours=required)
    raw = store.window_usage(room_code, start, end, max_gap_minutes=max_gap_minutes,
                             through=through, include_gaps=include_gaps)
    spend = raw.get("spend")
    coverage_seconds = raw["coverage_seconds"]
    coverage = coverage_seconds / 3600.0
    samples = int(raw.get("samples") or 0)
    sufficient = (
        spend is not None and samples >= min_samples and coverage >= required
    )
    prev_at = raw.get("prev_at")
    prev_gap = (
        round((end - prev_at).total_seconds() / 60.0, 1)
        if isinstance(prev_at, datetime) and end > prev_at
        else None
    )
    return WindowUsage(
        spend=spend if isinstance(spend, Decimal) else None,
        samples=samples,
        coverage_hours=coverage,
        window_hours=hours,
        sufficient=sufficient,
        first_at=raw.get("first_at"),
        last_at=raw.get("last_at"),
        max_gap_minutes=raw.get("max_gap_minutes"),
        required_hours=required,
        prev_gap_minutes=prev_gap,
        coverage_seconds=coverage_seconds,
        gap_seconds=raw.get("gap_seconds", 0),
        last_row=raw.get("last_row"),
        invalid_samples=raw.get("invalid_samples", 0),
        visible_drop=raw.get("visible_drop"),
        suspect_intervals=raw.get("suspect_intervals", 0),
        stale=max_gap_minutes is not None and runtime_is_stale(
            end, raw["last_at"], raw["last_gap_seconds"], max_gap_minutes,
        ),
    )


def runtime_max_gap_minutes(cfg: dict[str, Any] | None) -> float:
    levels = ((cfg or {}).get("alert") or {}).get("levels") or {}
    return float(levels.get("stale_after_minutes") or RUNTIME_MAX_GAP_MINUTES)


def runtime_is_stale(
    now: datetime, last_at: datetime | None, last_gap_seconds: float | None,
    max_gap_minutes: float,
) -> bool:
    limit = timedelta(minutes=max_gap_minutes)
    return (
        (last_at is not None and now - last_at > limit)
        or (last_gap_seconds is not None and last_gap_seconds > limit.total_seconds())
    )


def runtime_window(
    store: ReadingStore, room_code: str, days: int, now: datetime,
    *, cfg: dict[str, Any] | None = None,
) -> WindowUsage:
    """按可用于预测的采样时长检查滚动窗口。"""
    if days <= 0:
        raise ValueError("days 必须为正数")
    return _forecast_window(store, room_code, now, days * 24, cfg=cfg)


def _forecast_window(store, code, end, hours, *, cfg, through=None):
    """保留原始读数的新鲜度和异常标记，小时表只用相邻周期估费。"""
    span = timedelta(hours=hours)
    limit = runtime_max_gap_minutes(cfg)
    usage = window(store, code, end - span, end, through=through, max_gap_minutes=limit)
    if not code or not hourly_meter(cfg):
        return usage
    edge = meter_hour(end)
    # 取足左端所属周期。历史子窗口可看该周期的补读，但绝不看下个周期的扣费。
    cutoff = min(through or end, edge + timedelta(hours=1) - timedelta(seconds=1))
    # 多读一周期判断窗口左端是否漏补查，不能把前一周期的用量算入窗口。
    rows = store.readings_between(code, edge - span - timedelta(hours=1), cutoff)
    cycles = tuple(c for c in settled_hours(rows, timedelta(minutes=limit)) if c.start >= edge - span)
    count = len(cycles)
    return replace(usage, cycles=cycles, spend=sum(c.spend for c in cycles) if count else None,
                   coverage_seconds=count * 3600, coverage_hours=float(count),
                   sufficient=usage.samples >= 2 and count >= hours * MIN_COVERAGE_RATIO)


def sample_interval_minutes(
    store: ReadingStore,
    room_code: str,
    *,
    now: datetime | None = None,
    limit: int = 12,
    default: float = 30.0,
) -> float:
    """实测采样间隔（分钟）：最近 ``limit`` 条读数相邻间隔的**下四分位数**。

    配置里的 ``watch.*_interval_minutes`` 只是**计划**值，实际轮询会被网络故障、
    熔断、进程重启打断；统计口径必须按实测间隔自适应，否则窗口与覆盖率判定会
    长期失配。

    取下四分位而不是中位数：断档只会制造**大**间隔，用中位数会被断档污染
    （样本少时中位数甚至退化成均值），下四分位能稳定还原真实轮询节奏。
    读数不足 2 条时返回 ``default``。
    """
    if not room_code:
        return float(default)
    rows = store.history(room_code, limit=max(int(limit), 2) + 1, through=now)
    stamps = sorted(
        stamp for row in rows
        if (stamp := parse_ts(row.get("fetched_at"))) is not None
        and (now is None or stamp <= now)
    )
    if len(stamps) < 3:
        return float(default)
    gaps = [
        (later - earlier).total_seconds() / 60.0
        for earlier, later in zip(stamps, stamps[1:])
        if later > earlier
    ]
    if not gaps:
        return float(default)
    gaps.sort()
    value = gaps[max(0, (len(gaps) - 1) // 4)]
    return min(round(value, 1), max(default, 180.0)) if value > 0 else float(default)


def estimate_runtime(
    balance: Decimal | None,
    avg_daily: Decimal | None,
) -> tuple[float | None, float | None]:
    """按日均消费估算可用时长，返回 ``(天数, 小时数)``。

    换算关系：小时 = 余额 / 日均消费 × 24；天数 = 余额 / 日均消费。
    两个字段都从同一个未舍入的比值换算后再各自保留 1 位小数，
    避免先舍入天数再乘 24 造成误差放大或二次舍入不一致。
    余额 ≤0 视为已耗尽；日均缺失或 ≤0 时无法估算。
    """
    if balance is None or not balance.is_finite():
        return None, None
    if balance <= 0:
        return 0.0, 0.0
    if avg_daily is None or not avg_daily.is_finite() or avg_daily <= 0:
        return None, None
    raw_days = balance / avg_daily
    return float(round(raw_days, 1)), float(round(raw_days * 24, 1))


def format_runtime(
    balance: Decimal | None,
    days: float | None,
    hours: float | None,
    *,
    stale: bool = False,
) -> str:
    """统一展示可用时长，小时在前、天数在后：``16.8 小时（0.7 天）``。"""
    if balance is not None and balance.is_finite() and balance <= 0:
        return "0 小时（0 天，余额已耗尽）"
    if stale:
        return "数据过期，暂不预测"
    if days is None or hours is None:
        return "-"
    if hours <= 0:
        return "不足 0.1 小时（0.0 天）"
    return f"{hours:.1f} 小时（{days:.1f} 天）"


def _delta(current: Decimal | None, previous: Decimal | None) -> Decimal | None:
    if current is None or previous is None:
        return None
    return current - previous


def _delta_pct(delta: Decimal | None, base: Decimal | None) -> float | None:
    if delta is None or base is None or base <= 0:
        return None
    return round(float(delta / base * 100), 1)


def daily_average(spend: Decimal | None, coverage_seconds: int) -> Decimal | None:
    """用有效采样秒数折算日均，保留精度供时长计算。"""
    if spend is None or coverage_seconds <= 0:
        return None
    return spend * 86400 / coverage_seconds


def runtime_daily_average(usage: WindowUsage) -> Decimal | None:
    if not usage.sufficient or usage.stale:
        return None
    return daily_average(usage.spend, usage.coverage_seconds)


@dataclass(frozen=True)
class RuntimeForecast:
    balance: Decimal | None
    usage: WindowUsage
    stale: bool
    average: Decimal | None
    window_days: int | None
    source_at: datetime | None
    source_seconds: int | None
    reason: str
    elapsed_seconds: int | None = None
    profile_minutes: Decimal | None = None
    recharge_minutes: Decimal | None = None
    sampled_at: datetime | None = None
    evaluated_at: datetime | None = None
    base_minutes: Decimal | None = None
    expected_cost: Decimal | None = None
    factor: Decimal = Decimal(1)
    samples: int = 0
    anchor_sample: datetime | None = None
    gap: timedelta = timedelta(minutes=RUNTIME_MAX_GAP_MINUTES)

    def expired(self, sampled_at: datetime, now: datetime) -> bool:
        """预测时段已过与余额实际为零属于两种状态。"""
        if self.elapsed_seconds is None or self.raw_minutes is None or self.balance <= 0:
            return False
        return self.raw_minutes * 60 <= Decimal(str((now - sampled_at).total_seconds()))

    @property
    def past_estimate(self):
        return bool(self.sampled_at and self.evaluated_at and self.expired(self.sampled_at, self.evaluated_at))

    def recharge_hint(self, sampled_at, *, now=None, cfg=None):
        if self.recharge_minutes is None:
            return None
        sample = business_time(cfg, sampled_at)
        current = business_time(cfg, now or sampled_at)
        if current < sample:
            return None
        end = sample + timedelta(minutes=float(self.recharge_minutes))
        deadline = (end + timedelta(seconds=30)).replace(second=0, microsecond=0)
        if end <= current or deadline <= current:
            return "建议尽快充值"
        fmt = "%Y-%m-%d %H:%M" if deadline.year != current.year else "%m-%d %H:%M"
        return f"建议 {deadline.strftime(fmt)} 前充值"

    @property
    def time_left(self):
        if self.past_estimate:
            return None, None
        if self.elapsed_seconds is not None and self.raw_minutes is not None:
            minutes = self.raw_minutes
            return float(round(minutes / 1440, 1)), float(round(minutes / 60, 1))
        return estimate_runtime(self.balance, self.average)

    @property
    def raw_minutes(self):
        if self.average is None or self.average <= 0 or self.balance is None:
            return None
        # 同一扣费周期内余额未变，重复采样不能把预计耗尽时刻往后推。
        minutes = self.profile_minutes if self.profile_minutes is not None else self.balance * 1440 / self.average
        return max(Decimal(0), minutes - Decimal(self.elapsed_seconds or 0) / 60)

    def mail_until(
        self, sampled_at: datetime, *, now: datetime | None = None, cfg=None,
        estimate: RuntimeEstimate | None = None,
    ) -> str | None:
        """按本次余额采样时刻外推。source_at 是费率来源，充值后可能早于本次读数。"""
        if (self.stale or self.usage.suspect_intervals or self.balance is None
                or not self.balance.is_finite() or self.balance <= 0):
            return None
        if estimate is not None:
            # 仅用于确实采用了优化模型的邮件；截断结果是下限而不是耗尽时点。
            if (estimate.truncated or estimate.confidence not in {"medium", "high"}
                    or estimate.hours_p50 is None):
                return None
            minutes = Decimal(str(estimate.hours_p50)) * 60
        else:
            if self.average is None or not self.average.is_finite():
                return None
            minutes = self.raw_minutes
        if minutes is None or not minutes.is_finite() or not 0 < minutes <= MAIL_HORIZON_MINUTES:
            return None

        sample = business_time(cfg, sampled_at)
        sent = business_time(cfg, now or sampled_at).astimezone(timezone.utc)
        start = sample.astimezone(timezone.utc)
        if start > sent:
            return None
        # 用未舍入时长，按绝对时间相加，最后才将时点四舍五入到分钟。
        try:
            end = start + timedelta(minutes=float(minutes))
            rounded = (end + timedelta(seconds=30)).replace(second=0, microsecond=0)
            if end <= sent or rounded <= sent:
                return None
            local = rounded.astimezone(sample.tzinfo)
        except OverflowError:
            return None
        return local.strftime("%Y-%m-%d %H:%M" if local.year != sample.year else "%m-%d %H:%M")

    @property
    def note(self):
        if self.reason == "BALANCE_RISE":
            basis = "24 小时" if self.window_days == 1 else f"{self.window_days} 天"
            method = "分时耗费速率" if self.profile_minutes is not None else "耗费速率"
            return f"沿用余额上升前的 {basis} {method}"
        if self.reason == "LOAD_CHANGE":
            return "近期耗费升高，按近期 24 小时估算"
        if self.reason == "SHORT_WINDOW":
            return "七天覆盖不足，按近 24 小时估算"
        if self.usage.suspect_intervals:
            return "已排除可疑余额跳变，预测可信度降低"
        if self.profile_minutes is not None:
            return "按近 7 天分时耗费与上周同时段估算"
        if self.elapsed_seconds is not None:
            return "按小时扣费估算，已扣除本周期经过的时间"
        return ""

    def as_dict(self):
        return {
            "expired": self.past_estimate,
            "recharge_hint": self.recharge_hint(self.sampled_at, now=self.evaluated_at)
            if self.sampled_at else None,
            "reason": self.reason, "window_hours": self.window_days * 24 if self.window_days else None,
            "cycle_elapsed_seconds": self.elapsed_seconds,
            "source_at": self.source_at.isoformat() if self.source_at else None,
            "source_seconds": self.source_seconds, "current_seconds": self.usage.coverage_seconds,
            "stale": self.stale, "note": self.note, "suspect_intervals": self.usage.suspect_intervals,
        }

    def text(self):
        if self.past_estimate:
            return "预测时段已过，等待新读数"
        text = format_runtime(self.balance, *self.time_left, stale=self.stale)
        if self.stale and self.balance is not None and self.balance <= 0:
            return "0 小时（最后一次余额已耗尽，数据过期）"
        return text

    def display_minutes(self):
        if self.past_estimate:
            return 0
        return max(1, int(self.raw_minutes.to_integral_value(rounding=ROUND_HALF_UP)))


def runtime_forecast(
    store: ReadingStore, code: str, balance: Decimal | None, at: datetime, *,
    now: datetime | None = None, cfg=None, interval: timedelta | None = None, days: int = 7,
    calibrate: bool = True,
) -> RuntimeForecast:
    """在固定余额采样时点选费率，余额上升时短期沿用上升前的有效费率。"""
    sampled_at = at = at.replace(microsecond=0)
    now = now or at
    hourly = hourly_meter(cfg)
    if interval is None:
        interval = timedelta(minutes=60 if hourly else float(
            ((cfg or {}).get("watch") or {}).get("interval_minutes") or 30))
    gap = timedelta(minutes=runtime_max_gap_minutes(cfg))
    if hourly and code:
        # 冻结整套窗口，连续漏补查也不能移动耗尽时刻。多取一周期判断证据过期。
        recent = store.readings_between(code, meter_hour(at) - gap - timedelta(hours=1), at)
        at = balance_anchor(recent, at)
    primary = runtime_window(store, code, days, at, cfg=cfg)
    stale = now - sampled_at >= 2 * interval or sampled_at - at > gap or primary.stale
    if stale or balance is None or balance <= 0:
        reason = "DEPLETED" if balance is not None and balance <= 0 else "STALE" if stale else "INSUFFICIENT"
        return RuntimeForecast(balance, primary, stale, None, None, None, None, reason)

    def eligible(usage):
        avg = runtime_daily_average(usage)
        return avg if avg is not None and avg > 0 else None

    def best(end):
        long = primary if end == at else runtime_window(store, code, days, end, cfg=cfg)
        average = eligible(long)
        if average is not None:
            return days, average, long.coverage_seconds, long.cycles
        if days != 7:
            return None
        short = runtime_window(store, code, 1, end, cfg=cfg)
        rate = eligible(short)
        return (1, rate, short.coverage_seconds, ()) if rate is not None else None

    choice = best(at)
    reason, source = "ROLLING", at
    if choice is not None and days == 7 and choice[0] == 1:
        reason = "SHORT_WINDOW"
    if choice is not None and days == 7 and choice[0] == 7 and balance <= 3:
        midpoint = at - timedelta(hours=12)
        parts = [
            _forecast_window(store, code, midpoint, 12, through=at, cfg=cfg),
            _forecast_window(store, code, at, 12, cfg=cfg),
        ]
        if all(part.sufficient and daily_average(part.spend, part.coverage_seconds) >= choice[1] * 2
               for part in parts):
            coverage = sum(part.coverage_seconds for part in parts)
            recent_rate = daily_average(sum((part.spend for part in parts), Decimal(0)), coverage)
            choice, reason = (1, recent_rate, coverage, ()), "LOAD_CHANGE"

    if code:
        rows = store.readings_between(code, at - RATE_HOLD - gap, at)
        anchor = origin = last_end = None
        recovered = 0
        recovered_coverage = timedelta()
        for segment in consumption_intervals(rows, gap):
            if last_end != segment.start:
                anchor = origin = None
            last_end = segment.end
            if segment.rise:
                if origin is None:
                    origin = segment.start
                    if at - origin <= RATE_HOLD:
                        anchor = best(origin)
                recovered = 0
                recovered_coverage = timedelta()
            elif origin is not None:
                if segment.spend is None:
                    anchor = origin = None
                    continue
                duration = segment.end - segment.start
                if hourly:
                    duration = meter_hour(segment.end) - meter_hour(segment.start)
                    if duration != timedelta(hours=1):
                        continue
                recovered += 1
                recovered_coverage += duration
                seconds = Decimal(str(duration.total_seconds()))
                rate_changed = anchor and segment.metered and segment.spend * 86400 / seconds >= anchor[1] * 2
                recovered_rate = False
                if recovered >= 2 and recovered_coverage >= RATE_RECOVERY_COVERAGE:
                    current = choice if segment.end == at else best(segment.end)
                    recovered_rate = current is not None and (anchor is None or current[0] == anchor[0])
                if rate_changed or recovered_rate:
                    anchor = origin = None
        if (anchor is not None and last_end == at and now - origin <= RATE_HOLD
                and reason != "LOAD_CHANGE"):
            choice, reason, source = anchor, "BALANCE_RISE", origin
    if choice is not None:
        selected_days, rate, coverage, cycles = choice
        elapsed = profile = recharge = high = None
        factor, samples = Decimal(1), 0
        expected = base_minutes = None
        if hourly and code:
            edge = meter_hour(at)
            elapsed = int((sampled_at - edge).total_seconds())
            expected = rate / 24
            base = balance * 1440 / rate
            if selected_days == 7 and cycles:
                rates, upper = weekly_rates(edge, cycles)
                expected = decimal_cost(rates[0])
                base = profile = curve_minutes(balance, rates)
                if calibrate and reason == "ROLLING" and not primary.suspect_intervals:
                    factor, samples = adjustment(store, code, at, gap, base)
                    if factor != 1:
                        profile = curve_minutes(balance, rates, factor)
                # 费率下调不得把原先的保守充值参考延后。
                high = curve_minutes(balance, upper, max(Decimal(1), factor))
            if base is not None:
                base_minutes = max(Decimal(0), base - Decimal(elapsed) / 60)
            levels = load_level_config((cfg or {}).get("alert"))
            if balance <= levels.threshold_of(1) and not primary.suspect_intervals:
                minutes = high if high is not None else balance * 1440 / rate
                reserve = max(Decimal(0), minutes - Decimal(elapsed) / 60 - 60)
                if balance <= levels.threshold_of(3):
                    recharge = Decimal(0)
                elif reserve <= MAIL_HORIZON_MINUTES:
                    recharge = reserve
        return RuntimeForecast(balance, primary, False, rate, selected_days, source, coverage,
                               reason, elapsed, profile, recharge, sampled_at, now,
                               base_minutes, expected, factor, samples, at, gap)
    average = runtime_daily_average(primary)
    if average is None and days == 7:
        average = runtime_daily_average(runtime_window(store, code, 1, at, cfg=cfg))
    reason = "NO_SPEND" if average == 0 else "INSUFFICIENT"
    return RuntimeForecast(balance, primary, False, average, None, None, None, reason)


def _morning_target(cfg) -> dtime | None:
    target = _parse_at(_section(cfg, "morning_summary").get("at"), default="09:30")
    if target and dtime(6) < target < dtime(12):
        return target
    log.warning("晨报时间须晚于 06:00 且早于 12:00")
    return None


def build_morning_summary(store, reading, *, unit_price=None, now=None, cfg=None):
    """按最近已结束的夜间窗口统计，迟发时仍按计划时刻截断。"""
    moment = business_time(cfg, now or reading.fetched_at)
    target = _morning_target(cfg)
    if target is None:
        raise ValueError("晨报时间无效")
    end = datetime.combine(moment.date(), target, moment.tzinfo)
    day = timedelta(days=1)
    if moment < end:
        end -= day
    start = (end - day).replace(hour=22, minute=0)
    room = reading.room
    code = room.room_code if room else ""
    price = unit_price if unit_price is not None else reading.unit_price
    if price is not None and (not price.is_finite() or price <= 0):
        price = None

    def interval(left, right):
        return window(store, code, left, right, through=moment, include_gaps=True,
                      max_gap_minutes=runtime_max_gap_minutes(cfg))

    current = interval(start, end)
    previous = interval(start - day, end - day)
    delta = _delta(current.spend, previous.spend) if current.sufficient and previous.sufficient else None
    edges = [start, end.replace(hour=0, minute=0), end.replace(hour=6, minute=0), end]
    return {
        "kind": "morning", "at": moment.isoformat(timespec="seconds"),
        "start": start.isoformat(), "end": end.isoformat(),
        "room": room.as_dict() if room else None,
        "balance_text": _fmt2(currency_amount(reading.amount, reading.unit, reading.status)),
        "unit_price": str(price) if price else None,
        "usage": current.as_dict(price), "prev_usage": previous.as_dict(price),
        "delta_prev_text": _signed2(delta), "delta_prev_pct": _delta_pct(delta, previous.spend),
        "segments": [
            (f"{left:%H:%M}–{right:%H:%M}", interval(left, right).as_dict(price))
            for left, right in zip(edges, edges[1:])
        ],
    }


def build_daily_summary(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
    cfg: dict[str, Any] | None = None,
    forecast: RuntimeForecast | None = None,
) -> dict[str, Any]:
    """最近 24 小时汇总，含与前 24 小时、近 7 天日均的对比。"""
    moment = business_time(cfg, now or reading.fetched_at)
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    current = window(store, code, moment - timedelta(hours=24), moment,
                     include_gaps=True, max_gap_minutes=runtime_max_gap_minutes(cfg))
    previous = window(store, code, moment - timedelta(hours=48), moment - timedelta(hours=24),
                      through=moment, include_gaps=True, max_gap_minutes=runtime_max_gap_minutes(cfg))
    week = runtime_window(store, code, 7, moment, cfg=cfg)
    # 「今日」与「最近 24 小时」是两个口径：日报 22:00 发出时，今日只覆盖 22 小时，
    # 而 24 小时窗口会带上前一天晚上的用电。两个都给，读者才知道哪个是当天账。
    # 恰好 00:00:00 时窗口长度为 0，store.window_usage 会拒绝 end<=start，这里直接给空窗口。
    today_start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    today = (
        window(store, code, today_start, moment, min_samples=1, include_gaps=True,
               max_gap_minutes=runtime_max_gap_minutes(cfg)) if moment > today_start
        else WindowUsage(None, 0, 0.0, 0.0, False)
    )

    avg7 = runtime_daily_average(week)
    avg7_kwh = None
    if avg7 is not None and price is not None and price > 0:
        avg7_kwh = (avg7 / price).quantize(Decimal("0.01"))
    delta_prev = _delta(current.spend, previous.spend) if current.sufficient and previous.sufficient else None
    delta_avg7 = _delta(current.spend, avg7) if current.sufficient else None
    balance = currency_amount(reading.amount, reading.unit, reading.status)
    forecast = forecast or runtime_forecast(store, code, balance, reading.fetched_at, now=moment, cfg=cfg)
    days_left, hours_left = forecast.time_left

    return {
        "kind": "daily",
        "room": room.as_dict() if room else None,
        "at": moment.isoformat(timespec="seconds"),
        "balance": str(balance) if balance is not None else None,
        "balance_text": _fmt2(balance),
        "unit_price": str(price) if price is not None else None,
        "usage": current.as_dict(price),
        "prev_usage": previous.as_dict(price),
        "today": today.as_dict(price),
        "today_start": today_start.isoformat(timespec="seconds"),
        "delta_prev": str(delta_prev) if delta_prev is not None else None,
        "delta_prev_text": _signed2(delta_prev),
        "delta_prev_pct": _delta_pct(delta_prev, previous.spend),
        "avg7": str(avg7) if avg7 is not None else None,
        "avg7_text": _fmt2(avg7),
        "avg7_kwh": str(avg7_kwh) if avg7_kwh is not None else None,
        "avg7_kwh_text": _fmt2(avg7_kwh),
        "delta_avg7": str(delta_avg7) if delta_avg7 is not None else None,
        "delta_avg7_text": _signed2(delta_avg7),
        "delta_avg7_pct": _delta_pct(delta_avg7, avg7),
        "days_left": days_left,
        "hours_left": hours_left,
        "runtime_text": forecast.text(),
        "runtime_until": forecast.mail_until(reading.fetched_at, now=moment, cfg=cfg),
        "runtime_basis": forecast.as_dict(),
        "runtime_coverage_seconds": forecast.usage.coverage_seconds,
        "runtime_required_hours": week.required_hours,
        "runtime_stale": forecast.stale,
    }


def build_weekly_summary(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """滚动 7 天 vs 前 7 天的用电周报。"""
    moment = business_time(cfg, now or reading.fetched_at)
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    current = window(store, code, moment - timedelta(days=7), moment,
                     include_gaps=True, max_gap_minutes=runtime_max_gap_minutes(cfg))
    previous = window(store, code, moment - timedelta(days=14), moment - timedelta(days=7),
                      through=moment, include_gaps=True, max_gap_minutes=runtime_max_gap_minutes(cfg))

    runtime_usage = current
    avg_daily = runtime_daily_average(runtime_usage)
    delta = _delta(current.spend, previous.spend) if current.sufficient and previous.sufficient else None
    balance = currency_amount(reading.amount, reading.unit, reading.status)
    forecast = runtime_forecast(store, code, balance, reading.fetched_at, now=moment, cfg=cfg)
    days_left, hours_left = forecast.time_left

    avg_kwh = None
    if avg_daily is not None and price is not None and price > 0:
        avg_kwh = (avg_daily / price).quantize(Decimal("0.01"))

    return {
        "kind": "weekly",
        "review": weekly_review(
            store, code, moment, max_gap=timedelta(minutes=runtime_max_gap_minutes(cfg)),
            ratio=MIN_COVERAGE_RATIO, average=avg_daily,
            balance=None if forecast.stale else balance, compare=delta is not None,
        ),
        "room": room.as_dict() if room else None,
        "at": moment.isoformat(timespec="seconds"),
        "period": {
            "start": (moment - timedelta(days=7)).date().isoformat(),
            "end": moment.date().isoformat(),
        },
        "balance": str(balance) if balance is not None else None,
        "balance_text": _fmt2(balance),
        "unit_price": str(price) if price is not None else None,
        "usage": current.as_dict(price),
        "prev_usage": previous.as_dict(price),
        "delta": str(delta) if delta is not None else None,
        "delta_text": _signed2(delta),
        "delta_pct": _delta_pct(delta, previous.spend),
        "daily_avg": str(avg_daily) if avg_daily is not None else None,
        "daily_avg_text": _fmt2(avg_daily),
        "daily_avg_kwh": str(avg_kwh) if avg_kwh is not None else None,
        "daily_avg_kwh_text": _fmt2(avg_kwh),
        "days_left": days_left,
        "hours_left": hours_left,
        "runtime_text": forecast.text(),
        "runtime_until": forecast.mail_until(reading.fetched_at, now=moment, cfg=cfg),
        "runtime_basis": forecast.as_dict(),
        "runtime_stale": forecast.stale,
    }


def repeat_context(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """低余额提醒邮件需要的近期用电窗口、近 7 天日均与可用时间。

    窗口长度按**实测采样间隔**自适应：``max(60 分钟, 2 × 采样间隔)``，并把
    「数据充分」的门槛降为「至少覆盖一个采样周期」。固定 60 分钟窗口 + 75% 覆盖率
    在 30 分钟轮询下永远无法满足（首尾读数跨度最多 0.5 小时），会把采样能力不足
    误报成数据缺失。

    小时表与看板共用主预测。其他电表由 ``stats.runtime.mode`` 控制备用算法：

        off    不计算；
        shadow 计算并记日志对比，``days_left``/``hours_left`` 仍为旧口径（默认）；
        on     展示口径切到新算法 P50；新算法 fallback 时自动保留旧结果。
    """
    moment = business_time(cfg, now or reading.fetched_at)
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    watch_cfg = ((cfg or {}).get("watch", {}) or {})
    planned = float(
        watch_cfg.get("low_interval_minutes")
        or watch_cfg.get("interval_minutes")
        or 30
    )
    interval_minutes = sample_interval_minutes(
        store, code, now=moment, default=planned,
    )
    # 兜底：实测间隔不得超过「4 个计划周期」或 4 小时，避免极端断档把窗口撑到几天
    # 窗口取 2 个采样周期 + 5 分钟容差：轮询时间戳会漂移（实测每次 +2~4 秒），
    # 没有容差时 t-2×interval 那条读数会以「差几秒」被挤出窗口，凭空少一条样本。
    window_minutes = max(60.0, 2.0 * interval_minutes + 5.0)
    usage = window(
        store,
        code,
        moment - timedelta(minutes=window_minutes),
        moment,
        min_span_hours=interval_minutes / 60.0,
        max_gap_minutes=runtime_max_gap_minutes(cfg),
    )
    week = runtime_window(store, code, 7, moment, cfg=cfg)
    if not usage.sufficient:
        log.info(
            "repeat 窗口数据不足 room=%s window=%.0fmin interval=%.1fmin samples=%s "
            "coverage=%.2fh required=%.2fh max_gap=%smin",
            code or "-", window_minutes, interval_minutes, usage.samples,
            usage.coverage_hours, float(usage.required_hours or 0.0),
            usage.max_gap_minutes,
        )
    avg7 = runtime_daily_average(week)
    avg7_kwh = None
    if avg7 is not None and price is not None and price > 0:
        avg7_kwh = (avg7 / price).quantize(Decimal("0.01"))
    balance = currency_amount(reading.amount, reading.unit, reading.status)
    forecast = runtime_forecast(store, code, balance, reading.fetched_at, now=moment, cfg=cfg)
    days_left, hours_left = forecast.time_left
    # 旧口径算不出数时，邮件必须能说清「差多少覆盖」，而不是把整行删掉。
    # 冷启动前 5.25 天（7 天 × 75%）一定落在这个分支里。
    avg_window = {
        "window_days": 7,
        "coverage_hours": round(week.coverage_hours, 1),
        "required_hours": round(float(week.required_hours or 0.0), 1),
        "samples": week.samples,
        "sufficient": week.sufficient,
        "stale": forecast.stale,
        "spend_text": _fmt2(week.spend),
    }

    runtime_dict: dict[str, Any] | None = None
    displayed_estimate = None
    rs = runtime_settings(cfg)
    # 小时表只有一个对外预测。旧估算器按当前周期起算，等待补查时会多给一小时。
    if (not hourly_meter(cfg) and rs["mode"] != "off" and not forecast.stale
            and code and balance is not None):
        est = estimate_time_to_empty(store, code, reading.amount, business_time(cfg, reading.fetched_at), cfg)
        comparison = shadow_compare(days_left, hours_left, est)
        mode = "shadow" if forecast.reason in {"BALANCE_RISE", "LOAD_CHANGE"} else rs["mode"]
        runtime_dict = {"mode": mode, **est.as_dict()}
        log.info(
            "runtime[%s] room=%s balance=%s old=%sh new=%sh cons=%sh delta=%sh "
            "conf=%s method=%s scale=%s r_recent=%s",
            rs["mode"], code, reading.amount,
            _num(hours_left), _num(est.hours_p50), _num(est.hours_cons),
            _num(comparison.get("delta_hours")), est.confidence, est.method,
            _num(est.scale), _num(est.rate_recent),
        )
        # 与 render_repeat 的展示选择一致：on 优先，shadow 只在旧值缺失时补位。
        if est.hours_p50 is not None and (mode == "on" or hours_left is None):
            displayed_estimate = est
            if mode == "on":
                days_left, hours_left = est.days_p50, est.hours_p50

    previous = store.previous(code, moment) if code else None
    previous_amount = row_amount(previous) if previous else None
    return {
        "previous_amount": previous_amount,
        "usage": usage.as_dict(price),
        "avg7": {
            "avg7": str(avg7) if avg7 is not None else None,
            "avg7_text": _fmt2(avg7),
            "avg7_kwh": str(avg7_kwh) if avg7_kwh is not None else None,
            "avg7_kwh_text": _fmt2(avg7_kwh),
        },
        "avg_window": avg_window,
        "days_left": days_left,
        "hours_left": hours_left,
        "runtime": runtime_dict,
        "runtime_until": forecast.mail_until(reading.fetched_at, now=moment, cfg=cfg,
                                              estimate=displayed_estimate),
        "runtime_basis": forecast.as_dict(),
    }


def _num(value: float | None) -> str:
    return "-" if value is None else f"{cents(value):.2f}"


def build_summary(
    kind: str,
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if kind == "morning":
        return build_morning_summary(store, reading, unit_price=unit_price, now=now, cfg=cfg)
    if kind == "daily":
        return build_daily_summary(store, reading, unit_price=unit_price, now=now, cfg=cfg)
    if kind == "weekly":
        return build_weekly_summary(store, reading, unit_price=unit_price, now=now, cfg=cfg)
    raise ValueError(f"未知汇总类型：{kind}")


# ------------------------------------------------------------------ 发送时机
def business_time(cfg, moment: datetime) -> datetime:
    try:
        zone = ZoneInfo((cfg or {}).get("stats", {}).get("timezone") or "Asia/Shanghai")
    except (KeyError, ValueError):
        zone = ZoneInfo("Asia/Shanghai")
    return moment.astimezone(zone) if moment.tzinfo else moment.replace(tzinfo=zone)


def iso_week(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


def daily_due(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> bool:
    """日报是否启用、已到发送时间且当天尚未占位。"""
    now = business_time(cfg, now)
    section = _section(cfg, "daily_summary")
    if not section.get("enabled"):
        return False
    target = _parse_at(section.get("at"))
    if target is None:
        return False
    if now.timetz().replace(tzinfo=None) < target:
        return False
    return _summary_unclaimed("daily", store, now)


def weekly_due(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> bool:
    """周报是否该发：开关 + 星期 + 到点 + **本 ISO 周未发过**。口径同 :func:`daily_due`。"""
    now = business_time(cfg, now)
    section = _section(cfg, "weekly_summary")
    if not section.get("enabled"):
        return False
    try:
        weekday = int(section.get("weekday", 6))
    except (TypeError, ValueError):
        log.warning("weekly_summary.weekday 非法：%r，已忽略", section.get("weekday"))
        return False
    if not 0 <= weekday <= 6:
        log.warning("weekly_summary.weekday 超出 0-6：%r，已忽略", weekday)
        return False
    if now.weekday() != weekday:
        return False
    target = _parse_at(section.get("at"))
    if target is None:
        return False
    if now.timetz().replace(tzinfo=None) < target:
        return False
    return _summary_unclaimed("weekly", store, now)


def due_summaries(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> list[str]:
    due: list[str] = []
    now = business_time(cfg, now)
    if _section(cfg, "morning_summary").get("enabled"):
        target = _morning_target(cfg)
        if target and target <= now.time() < dtime(12) and _summary_unclaimed("morning", store, now):
            due.append("morning")
    if daily_due(cfg, now, store):
        due.append("daily")
    if weekly_due(cfg, now, store):
        due.append("weekly")
    return due


def _dedup_value(kind: str, now: datetime) -> tuple[str, str]:
    """返回旧版去重键及其周期值。日报按自然日，周报按 ISO 周。"""
    if kind == "morning":
        return "morning_summary_date", now.strftime("%Y-%m-%d")
    if kind == "daily":
        return DAILY_KEY, now.strftime("%Y-%m-%d")
    if kind == "weekly":
        return WEEKLY_KEY, iso_week(now)
    raise ValueError(f"未知汇总类型：{kind}")


def _summary_unclaimed(kind: str, store: ReadingStore, now: datetime) -> bool:
    key, value = _dedup_value(kind, now)
    return store.summary_available(key, value, now)


def claim_summary(kind: str, store: ReadingStore, now: datetime) -> bool:
    """原子抢占本周期发送权。每个周期用独立键，跨周期的轮询互不覆盖。"""
    key, value = _dedup_value(kind, now)
    if store.meta_get(key) == value:
        return False
    return store.meta_claim(f"{key}:{value}", value, now=now)


def release_summary(kind: str, store: ReadingStore, now: datetime) -> bool:
    """释放失败的本周期占位，供下一轮重试。"""
    key, value = _dedup_value(kind, now)
    return store.meta_release(f"{key}:{value}", value)


def mark_sent(kind: str, store: ReadingStore, now: datetime) -> None:
    """记录本周期已发送。自动调度直接保留发送前的占位。"""
    claim_summary(kind, store, now)


def _next_daily(now: datetime, target: dtime) -> datetime:
    candidate = datetime.combine(now.date(), target, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def _next_weekly(now: datetime, weekday: int, target: dtime) -> datetime:
    delta_days = (weekday - now.weekday()) % 7
    day: date = now.date() + timedelta(days=delta_days)
    candidate = datetime.combine(day, target, tzinfo=now.tzinfo)
    if candidate <= now:
        candidate += timedelta(days=7)
    return candidate


def next_summary_wake(cfg: dict[str, Any], now: datetime) -> datetime | None:
    """下一个严格晚于 now 的汇总时刻；用于把下一次轮询提前到点。"""
    now = business_time(cfg, now)
    candidates: list[datetime] = []

    if _section(cfg, "morning_summary").get("enabled"):
        target = _morning_target(cfg)
        if target:
            candidates.append(_next_daily(now, target))

    daily = _section(cfg, "daily_summary")
    if daily.get("enabled"):
        target = _parse_at(daily.get("at"))
        if target is not None:
            candidates.append(_next_daily(now, target))

    weekly = _section(cfg, "weekly_summary")
    if weekly.get("enabled"):
        target = _parse_at(weekly.get("at"))
        try:
            weekday = int(weekly.get("weekday", 6))
        except (TypeError, ValueError):
            weekday = -1
        if target is not None and 0 <= weekday <= 6:
            candidates.append(_next_weekly(now, weekday, target))

    return min(candidates) if candidates else None
