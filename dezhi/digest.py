"""邮件数据包：把一次告警需要的统计、预测与图表一次性组装好。

分层原因：
    * ``notify`` 只负责排版，不碰数据库、不碰 matplotlib；
    * ``cli`` 只负责调度，不拼业务数字；
    * 这里集中做「取数 → 算统计 → 生成图」，任何一步失败都降级而不是抛给主流程。

降级策略（对应需求七）：
    * 历史不足 → ``change.status=no_history``、``avg.valid_days=0``，模板显示「暂无」；
    * 采集断档 → ``stale=True``，不给预测值，避免用过期数据算出误导性时长；
    * 图表失败 → ``charts=[]`` + ``chart_error``，邮件照常发，只是没有图。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from .charts import ChartImage, build_balance_chart, build_charts
from .levels import LevelSpec
from .models import BalanceReading, row_amount, money_text, currency_amount
from .stats import (
    balance_change,
    daily_series,
    summarize_days,
    timezone_of,
)
from .store import ReadingStore
from .summary import (
    business_time, format_runtime, runtime_forecast, runtime_max_gap_minutes,
    sample_interval_minutes, window as summary_window,
)

log = logging.getLogger("dezhi.digest")


def _chart_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    section = ((cfg or {}).get("stats", {}) or {}).get("charts", {}) or {}
    return section if isinstance(section, dict) else {}


def _runtime_block(
    forecast,
    *,
    basis: str,
    valid_days: int,
    stale_reason: str,
) -> dict[str, Any]:
    amount, avg = forecast.balance, forecast.average
    if amount is None or not amount.is_finite():
        return {"hours": None, "days": None, "text": "暂无数据（未取到余额）", "basis": basis}
    if amount <= 0:
        return {"hours": 0.0, "days": 0.0, "text": format_runtime(amount, 0.0, 0.0), "basis": basis}
    if stale_reason:
        return {
            "hours": None,
            "days": None,
            "text": "暂不预测（数据已过期，见下方说明）",
            "basis": stale_reason,
        }
    if avg is None:
        return {
            "hours": None,
            "days": None,
            "text": f"数据不足（近 7 天有效 {valid_days} 天，暂无法推算）",
            "basis": basis,
        }
    days, hours = forecast.time_left
    if hours is None:
        return {"hours": None, "days": None, "text": "暂无可用估算（有效区间内余额无下降）", "basis": basis}
    # 余额不足 1 天时「0.0 天」是纯噪音，只给小时；≥1 天才补上天数便于直观判断
    if hours == 0:
        text = format_runtime(amount, days, hours)
    elif hours < 24.0:
        text = f"约 {float(hours):.1f} 小时（不足 1 天）"
    else:
        text = f"约 {float(hours):.1f} 小时（{float(days):.1f} 天）"
    return {"hours": hours, "days": days, "text": text, "basis": basis}


def build_digest(
    cfg: dict[str, Any],
    store: ReadingStore,
    reading: BalanceReading,
    *,
    level: LevelSpec | None = None,
    threshold: Decimal | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """组装一封预警邮件需要的全部数据（纯字典，方便模板与测试断言）。"""
    moment = now or reading.fetched_at
    room = reading.room
    room_code = (room.room_code if room else "") or ""
    price = reading.unit_price
    tz = timezone_of(cfg)
    stale_minutes = runtime_max_gap_minutes(cfg)

    # 1) 上一次余额与变化
    change = balance_change(store, room_code, reading.amount, reading.fetched_at)

    # 2) 近 7 天日序列（含今天）
    try:
        series = daily_series(
            store, room_code, days=7, now=moment, unit_price=price, tz=tz,
            max_gap_minutes=stale_minutes,
        )
    except Exception as exc:  # noqa: BLE001 - 统计失败不能拖垮告警
        log.warning("日统计失败 room=%s: %s", room_code or "-", exc)
        series = []
    summary = summarize_days(series, price)

    # 3) 最近一个采样窗口（与 3 元提醒同口径，自适应采样间隔）
    watch_cfg = (cfg or {}).get("watch", {}) or {}
    planned = float(
        watch_cfg.get("low_interval_minutes") or watch_cfg.get("interval_minutes") or 30
    )
    interval = sample_interval_minutes(store, room_code, now=moment, default=planned)
    window_minutes = max(60.0, 2.0 * interval + 5.0)
    try:
        usage = summary_window(
            store, room_code, moment - timedelta(minutes=window_minutes), moment,
            min_span_hours=interval / 60.0, max_gap_minutes=stale_minutes,
        ).as_dict(price)
    except Exception as exc:  # noqa: BLE001
        log.warning("窗口统计失败 room=%s: %s", room_code or "-", exc)
        usage = {"spend_text": None, "samples": 0, "coverage_hours": 0.0,
                 "window_minutes": round(window_minutes, 1), "sufficient": False}

    # 4) 数据新鲜度：相邻读数间隔超过阈值就不预测
    balance = currency_amount(reading.amount, reading.unit, reading.status)
    forecast = runtime_forecast(store, room_code, balance, reading.fetched_at, now=moment, cfg=cfg)
    stale = forecast.stale
    stale_reason = (
        f"最新余额过旧或最近采样有断档（阈值 {stale_minutes / 60.0:.1f} 小时），数据已过期"
        if stale else ""
    )
    avg = summary["avg"]
    basis = f"近 7 天按有效采样时长折算（{summary['valid_days']} 天有有效数据）"
    runtime = _runtime_block(
        forecast, basis=forecast.note or "按日均消费推算",
        valid_days=summary["valid_days"], stale_reason=stale_reason,
    )
    runtime_basis = forecast.as_dict()
    if runtime_basis.get("expired"):
        runtime.update(hours=None, days=None, text=forecast.text())
    runtime["until"] = forecast.mail_until(reading.fetched_at, now=moment, cfg=cfg)
    if stale and forecast.reason == "DEPLETED":
        runtime["text"] = forecast.text()

    # 5) 图表（失败降级）
    charts: list[ChartImage] = []
    chart_error = None
    settings = _chart_settings(cfg)
    if settings.get("enabled", True) and series:
        try:
            charts = build_charts(
                series,
                width=float(settings.get("width", 5.5) or 5.5),
                height=float(settings.get("height", 2.2) or 2.2),
                dpi=int(settings.get("dpi", 110) or 110),
            )
        except Exception as exc:  # noqa: BLE001 - 图表失败不影响预警
            chart_error = f"{type(exc).__name__}: {exc}"
            log.warning("图表生成失败 room=%s: %s", room_code or "-", chart_error)

    # 5b) 余额历史折线（有足够读数才画；不足时静默跳过，模板不会留空块）
    # 主图失败说明绘图链路本身不可用，此时不再尝试第二张图——避免出现
    # 「chart_error 已记录但 charts 里还有一张图」的自相矛盾状态。
    if not chart_error and settings.get("enabled", True) and room_code:
        try:
            history = store.readings_between(
                room_code, moment - timedelta(days=7), moment,
            )
            points = [(row.get("_ts"), row_amount(row)) for row in history]
            balance_img = build_balance_chart(
                points, max_gap_minutes=stale_minutes,
                width=float(settings.get("width", 5.5) or 5.5),
                height=float(settings.get("balance_height", 1.9) or 1.9),
                dpi=int(settings.get("dpi", 110) or 110),
            )
            if balance_img is not None:
                charts.append(balance_img)
        except Exception as exc:  # noqa: BLE001 - 余额图失败不影响主图与预警
            log.warning("余额历史图生成失败 room=%s: %s", room_code or "-", exc)

    return {
        "level": level,
        "threshold": threshold,
        "change": change.as_dict(),
        "today": summary["today"].as_dict() if summary["today"] else None,
        "today_sufficient": summary["today_sufficient"],
        "avg": {
            "value": str(avg) if avg is not None else None,
            "value_text": money_text(avg) if avg is not None else None,
            "kwh_text": (
                f"{float(summary['avg_kwh']):.2f}" if summary["avg_kwh"] is not None else None
            ),
            "valid_days": summary["valid_days"],
            "total_days": summary["total_days"],
            "basis": basis,
        },
        "usage": usage,
        "runtime": runtime,
        "runtime_basis": runtime_basis,
        "stale": stale,
        "stale_reason": stale_reason,
        "series": series,
        "charts": charts,
        "chart_error": chart_error,
        # 电表编号：优先用读数带来的 device_id（走 overview 慢路径时才有），
        # 快路径下接口不返回，回落到配置 room.device_id。两者都没有才显示「-」。
        "device_no": (
            (room.device_id if room else None)
            or ((cfg or {}).get("room", {}) or {}).get("device_id")
            or "-"
        ),
        "unit_price": str(price) if price is not None else None,
        "window_minutes": round(window_minutes, 1),
        "updated_at": business_time(cfg, reading.fetched_at),
        "room_code": room_code,
        "room_name": (room.name if room else "") or "",
    }
