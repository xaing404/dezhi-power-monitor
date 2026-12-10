"""日报 / 周报的统计口径与发送时机。

数据全部来自本地 ``readings``，不额外请求平台接口：

    窗口消费 = 相邻读数中「余额下降」的部分累加
               充值造成的余额上升不计为负消费；
               两次读数之间「先充值后消费」会低估，这是稀疏采样的固有限制。

    数据充分 = 有效读数 ≥2 且窗口覆盖率 ≥ 75%
               24h 需覆盖 ≥18h，7d 需覆盖 ≥126h；
               不足时邮件明确标注「数据不足」，不把部分数据当完整周期。

日报 / 周报的触发只依赖配置与 ``meta`` 去重键，发送动作由 CLI 负责。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Any

from .models import BalanceReading
from .runtime import settings as runtime_settings
from .runtime import estimate_time_to_empty, shadow_compare
from .store import ReadingStore, parse_ts

log = logging.getLogger("dezhi.summary")

DAILY_KEY = "daily_summary_date"
WEEKLY_KEY = "weekly_summary_week"
MIN_COVERAGE_RATIO = 0.75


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
    return f"{float(value):.2f}" if value is not None else None


def _signed2(value: Decimal | None) -> str | None:
    return f"{float(value):+.2f}" if value is not None else None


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
    raw = store.window_usage(room_code, start, end)
    spend = raw.get("spend")
    coverage = float(raw.get("coverage_hours") or 0.0)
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
    )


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
    rows = store.history(room_code, limit=max(int(limit), 2) + 1)
    stamps = sorted(
        stamp for row in rows
        if (stamp := parse_ts(row.get("fetched_at"))) is not None
        and (now is None or stamp <= now)
    )
    if len(stamps) < 2:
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
    return round(float(value), 1) if value > 0 else float(default)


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
    if balance is None or avg_daily is None:
        return None, None
    if balance <= 0:
        return 0.0, 0.0
    if avg_daily <= 0:
        return None, None
    raw_days = float(balance / avg_daily)
    return round(raw_days, 1), round(raw_days * 24.0, 1)


def format_runtime(
    balance: Decimal | None,
    days: float | None,
    hours: float | None,
) -> str:
    """统一展示可用时长，小时在前、天数在后：``16.8 小时（0.7 天）``。"""
    if balance is not None and balance <= 0:
        return "0 小时（0 天，余额已耗尽）"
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


def _avg_per_day(usage: WindowUsage, days: int) -> Decimal | None:
    """窗口消费折算成日均，分母用**实际覆盖天数**而非固定 ``days``。

    docs/14 §P1-2：窗口覆盖率只要 ≥75% 就算「数据充分」，但分母仍写死 7 天时，
    126h 覆盖（5.25 天）的 21.00 元会被算成 3.00 元/天，真实是 4.00 元/天 ——
    日均低估 25%，可用时长高估 33.3%。分母必须换成 ``coverage_hours / 24``。

    ``days`` 仅保留在签名里兼容旧调用；覆盖时长为 0 时返回 None。
    """
    if not usage.sufficient or usage.spend is None:
        return None
    covered = usage.coverage_hours / 24.0
    if covered <= 0:
        return None
    return (usage.spend / Decimal(str(covered))).quantize(Decimal("0.01"))


def build_daily_summary(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """最近 24 小时汇总，含与前 24 小时、近 7 天日均的对比。"""
    moment = now or reading.fetched_at
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    current = window(store, code, moment - timedelta(hours=24), moment)
    previous = window(store, code, moment - timedelta(hours=48), moment - timedelta(hours=24))
    week = window(store, code, moment - timedelta(days=7), moment)
    # 「今日」与「最近 24 小时」是两个口径：日报 22:00 发出时，今日只覆盖 22 小时，
    # 而 24 小时窗口会带上前一天晚上的用电。两个都给，读者才知道哪个是当天账。
    # 恰好 00:00:00 时窗口长度为 0，store.window_usage 会拒绝 end<=start，这里直接给空窗口。
    today_start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    today = (
        window(store, code, today_start, moment) if moment > today_start
        else WindowUsage(None, 0, 0.0, 0.0, False)
    )

    avg7 = _avg_per_day(week, 7)
    avg7_kwh = None
    if avg7 is not None and price is not None and price > 0:
        avg7_kwh = (avg7 / price).quantize(Decimal("0.01"))
    delta_prev = _delta(current.spend, previous.spend) if previous.sufficient else None
    delta_avg7 = _delta(current.spend, avg7) if current.sufficient else None
    balance = reading.amount
    days_left, hours_left = estimate_runtime(balance, avg7)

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
        "runtime_text": format_runtime(balance, days_left, hours_left),
    }


def build_weekly_summary(
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """滚动 7 天 vs 前 7 天的用电周报。"""
    moment = now or reading.fetched_at
    room = reading.room
    code = (room.room_code if room else "") or ""
    price = unit_price if unit_price is not None else reading.unit_price

    current = window(store, code, moment - timedelta(days=7), moment)
    previous = window(store, code, moment - timedelta(days=14), moment - timedelta(days=7))

    avg_daily = _avg_per_day(current, 7)
    delta = _delta(current.spend, previous.spend) if previous.sufficient else None
    balance = reading.amount
    days_left, hours_left = estimate_runtime(balance, avg_daily)

    avg_kwh = None
    if avg_daily is not None and price is not None and price > 0:
        avg_kwh = (avg_daily / price).quantize(Decimal("0.01"))

    return {
        "kind": "weekly",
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
        "runtime_text": format_runtime(balance, days_left, hours_left),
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

    ``stats.runtime.mode`` 控制优化算法（``dezhi.runtime``）的参与方式：

        off    不计算；
        shadow 计算并记日志对比，``days_left``/``hours_left`` 仍为旧口径（默认）；
        on     展示口径切到新算法 P50；新算法 fallback 时自动保留旧结果。
    """
    moment = now or reading.fetched_at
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
    interval_minutes = min(interval_minutes, max(4.0 * planned, 240.0))
    # 窗口取 2 个采样周期 + 5 分钟容差：轮询时间戳会漂移（实测每次 +2~4 秒），
    # 没有容差时 t-2×interval 那条读数会以「差几秒」被挤出窗口，凭空少一条样本。
    window_minutes = max(60.0, 2.0 * interval_minutes + 5.0)
    usage = window(
        store,
        code,
        moment - timedelta(minutes=window_minutes),
        moment,
        min_span_hours=interval_minutes / 60.0,
    )
    week = window(store, code, moment - timedelta(days=7), moment)
    if not usage.sufficient:
        log.info(
            "repeat 窗口数据不足 room=%s window=%.0fmin interval=%.1fmin samples=%s "
            "coverage=%.2fh required=%.2fh max_gap=%smin",
            code or "-", window_minutes, interval_minutes, usage.samples,
            usage.coverage_hours, float(usage.required_hours or 0.0),
            usage.max_gap_minutes,
        )
    avg7 = _avg_per_day(week, 7)
    avg7_kwh = None
    if avg7 is not None and price is not None and price > 0:
        avg7_kwh = (avg7 / price).quantize(Decimal("0.01"))
    days_left, hours_left = estimate_runtime(reading.amount, avg7)
    # 旧口径算不出数时，邮件必须能说清「差多少覆盖」，而不是把整行删掉。
    # 冷启动前 5.25 天（7 天 × 75%）一定落在这个分支里。
    avg_window = {
        "window_days": 7,
        "coverage_hours": round(week.coverage_hours, 1),
        "required_hours": round(float(week.required_hours or 0.0), 1),
        "samples": week.samples,
        "sufficient": week.sufficient,
        "spend_text": _fmt2(week.spend),
    }

    runtime_dict: dict[str, Any] | None = None
    rs = runtime_settings(cfg)
    if rs["mode"] != "off" and code and reading.amount is not None:
        est = estimate_time_to_empty(store, code, reading.amount, moment, cfg)
        comparison = shadow_compare(days_left, hours_left, est)
        runtime_dict = {"mode": rs["mode"], **est.as_dict()}
        log.info(
            "runtime[%s] room=%s balance=%s old=%sh new=%sh cons=%sh delta=%sh "
            "conf=%s method=%s scale=%s r_recent=%s",
            rs["mode"], code, reading.amount,
            _num(hours_left), _num(est.hours_p50), _num(est.hours_cons),
            _num(comparison.get("delta_hours")), est.confidence, est.method,
            _num(est.scale), _num(est.rate_recent),
        )
        if rs["mode"] == "on" and est.hours_p50 is not None:
            days_left, hours_left = est.days_p50, est.hours_p50

    return {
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
    }


def _num(value: float | None) -> str:
    return "-" if value is None else f"{float(value):.2f}"


def build_summary(
    kind: str,
    store: ReadingStore,
    reading: BalanceReading,
    *,
    unit_price: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if kind == "daily":
        return build_daily_summary(store, reading, unit_price=unit_price, now=now)
    if kind == "weekly":
        return build_weekly_summary(store, reading, unit_price=unit_price, now=now)
    raise ValueError(f"未知汇总类型：{kind}")


# ------------------------------------------------------------------ 发送时机
def iso_week(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


def daily_due(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> bool:
    """日报是否该发：只看开关与时间点，**不再按天去重**。

    已取消「每天只发一封」的数量上限：到点后每次轮询都会发一封日报。
    ``DAILY_KEY`` 仍由 :func:`mark_sent` 写入，仅作留痕，不再拦截发送。
    """
    section = _section(cfg, "daily_summary")
    if not section.get("enabled"):
        return False
    target = _parse_at(section.get("at"))
    if target is None:
        return False
    return now.timetz().replace(tzinfo=None) >= target


def weekly_due(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> bool:
    """周报是否该发：只看开关、星期与时间点，**不再按 ISO 周去重**。

    已取消「每周只发一封」的数量上限：周日到点后每次轮询都会发一封周报。
    ``WEEKLY_KEY`` 仍由 :func:`mark_sent` 写入，仅作留痕，不再拦截发送。
    """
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
    return now.timetz().replace(tzinfo=None) >= target


def due_summaries(
    cfg: dict[str, Any],
    now: datetime,
    store: ReadingStore,
) -> list[str]:
    due: list[str] = []
    if daily_due(cfg, now, store):
        due.append("daily")
    if weekly_due(cfg, now, store):
        due.append("weekly")
    return due


def mark_sent(kind: str, store: ReadingStore, now: datetime) -> None:
    if kind == "daily":
        store.meta_set(DAILY_KEY, now.strftime("%Y-%m-%d"), now=now)
    elif kind == "weekly":
        store.meta_set(WEEKLY_KEY, iso_week(now), now=now)
    else:
        raise ValueError(f"未知汇总类型：{kind}")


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
    candidates: list[datetime] = []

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
