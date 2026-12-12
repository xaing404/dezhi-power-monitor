"""命令行入口。

    python cli.py doctor                 # 连通性 + 配置 + 通知通道自检
    python cli.py login                  # 账号密码登录，token 落盘（C 端不可用）
    python cli.py rooms                  # 列出账号下房间
    python cli.py balance                # 查余额（房间默认取配置）
    python cli.py report --days 7        # 余额 + 今日花费 + 最近一小时 + 每日趋势
    python cli.py trend --days 7         # 日均消耗 / 可用天数
    python cli.py alerts --room YOUR_ROOM_CODE
    python cli.py notify-test            # 发一封测试邮件，验证 SMTP
    python cli.py probe                  # 探测候选端点，输出判定表
    python cli.py watch --interval 1800  # 常驻监控（余额 + 短时高耗）
    python cli.py maintenance --days 90  # 清理 90 天前的读数与告警
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from dezhi import AlertDecision, AlertPolicy, DezhiService, EmailNotifier, load_config, to_decimal
from dezhi import levels as levels_mod
from dezhi import summary as summary_mod
from dezhi.alert import KIND_REPEAT, KIND_SPIKE
from dezhi.client import dump, redact
from dezhi.digest import build_digest
from dezhi.errors import AuthError, ConfigError, DezhiError, NotifyError
from dezhi.models import BalanceReading, Room
from dezhi.notify import (
    render_alert,
    render_auth_failure,
    render_daily_summary,
    render_level_alert,
    render_repeat,
    render_self_test,
    render_spike,
    render_weekly_summary,
)
from dezhi import runtime as runtime_mod
from dezhi.probe import PRESETS, probe_many, summarize
from dezhi.stats import build_report, format_trend, hourly_rate
from dezhi.store import parse_ts

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"

RATE_STATUS_HINTS = {
    "too_close": "间隔过短，稍后再测",
    "stale": "间隔过长，巡检断档",
    "recharge": "余额未下降（充值或抄表延迟）",
    "insufficient_data": "样本不足",
}

AUTH_FAILURE_KEY = "alert:auth_failure:last_notified"


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=LOG_FORMAT,
        datefmt="%H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# --------------------------------------------------------------------- alerts
def push(cfg: dict[str, Any], text: str) -> None:
    """可选的 webhook 推送（企业微信 / 钉钉 / Server酱 / 通用）。"""
    url = cfg["alert"].get("webhook") or ""
    if not url:
        return
    kind = cfg["alert"].get("webhook_kind", "generic")
    if kind == "wecom":
        payload: Any = {"msgtype": "text", "text": {"content": text}}
    elif kind == "dingtalk":
        payload = {"msgtype": "text", "text": {"content": text}}
    elif kind == "serverchan":
        payload = {"title": "德智用电余额提醒", "desp": text}
    else:
        payload = {"text": text, "source": "dezhi-probe"}
    try:
        resp = requests.post(url, json=payload, timeout=10)
        logging.info("webhook %s -> %s", url, resp.status_code)
    except requests.RequestException as exc:
        logging.warning("webhook failed: %s", exc)


def _send_level_email(
    cfg: dict[str, Any],
    decision: AlertDecision,
    notifier: EmailNotifier,
    reading,
    store,
) -> bool:
    """四级预警邮件：统计 + 图表 + 卡片模板；任何增强步骤失败都退回文字邮件。"""
    level = None
    threshold = None
    if decision.level:
        level = levels_mod.LEVEL_BY_NUMBER.get(int(decision.level))
        if level is not None:
            threshold = levels_mod.load_level_config(cfg.get("alert")).threshold_of(level.level)
    elif decision.kind == levels_mod.KIND_RECOVERED:
        threshold = levels_mod.load_level_config(cfg.get("alert")).recovery_threshold

    try:
        digest = build_digest(
            cfg, store, reading, level=level, threshold=threshold,
            now=reading.fetched_at,
        )
        subject, body, html, images = render_level_alert(
            reading, cfg, decision, digest, balance_chart=_mail_balance_chart(cfg, store, reading),
        )
        notifier.send(subject, body, html, images=images)
        return True
    except NotifyError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统计/绘图异常不能阻断预警
        logging.error("预警增强内容生成失败，退回纯文字邮件：%s", exc)
        subject, body, html = render_alert(
            reading, cfg, level="critical", days_left=None, hours_left=None,
        )
        notifier.send(subject, body, html)
        return True


def _spike_baseline(store, reading) -> dict[str, Any] | None:
    """短时高耗邮件用的「平时用电水平」：近 7 天日均 ÷ 24 = 元/小时。

    历史不足时返回 ``None``，模板会写「暂无法对比平时用电水平」——
    不给数字比编一个数字更诚实。任何取数异常都降级为 None，不阻断告警。
    """
    if store is None or reading is None or reading.room is None:
        return None
    room_code = reading.room.room_code or ""
    if not room_code:
        return None
    try:
        burn = store.daily_burn(room_code, days=7, now=reading.fetched_at)
    except Exception as exc:  # noqa: BLE001 - 基线只是增强
        logging.debug("高耗基线计算失败：%s", exc)
        return None
    if burn is None or burn <= 0:
        return None
    return {"avg_daily": burn, "days": 7}


def _last_repeat_alert(store, reading, decision) -> dict[str, Any] | None:
    """上一条**已发送**的低余额提醒，用于展示「距上次通知的状态变化」。

    当前这条告警在 ``_evaluate_repeat`` 里已经写库，所以取最近两条并把
    ``decision.alert_id`` 自己排除掉；拿不到就返回 None，模板退化为
    「较上一条读数」。
    """
    if store is None or reading is None or reading.room is None:
        return None
    room_code = reading.room.room_code or ""
    if not room_code:
        return None
    try:
        rows = store.alerts(room_code, kind=KIND_REPEAT, status="sent", limit=3)
    except Exception as exc:  # noqa: BLE001
        logging.debug("上次提醒查询失败：%s", exc)
        return None
    for row in rows:
        if decision.alert_id is not None and row.get("id") == decision.alert_id:
            continue
        at = parse_ts(row.get("sent_at") or row.get("created_at"))
        minutes = None
        if at is not None and reading.fetched_at is not None:
            minutes = round((reading.fetched_at - at).total_seconds() / 60.0, 1)
            if minutes < 0:
                minutes = None
        return {"amount": row.get("amount"), "at": at, "minutes": minutes}
    return None


def deliver_email(
    cfg: dict[str, Any],
    decision: AlertDecision,
    notifier: EmailNotifier,
    reading,
    rate=None,
    days_left: float | None = None,
    hours_left: float | None = None,
    context: dict[str, Any] | None = None,
    store=None,
) -> None:
    """按决策发邮件；未配置或发送失败只记日志，不打断主流程。"""
    if not decision.email:
        return
    ready, why = notifier.readiness()
    if not ready:
        logging.warning("邮件未发送：%s", why)
        return
    try:
        if decision.level is not None or decision.kind == levels_mod.KIND_RECOVERED:
            if store is None:
                raise RuntimeError("缺少 store，无法生成统计与图表")
            _send_level_email(cfg, decision, notifier, reading, store)
            return
        balance_chart = _mail_balance_chart(cfg, store, reading)
        if decision.kind == KIND_SPIKE and rate is not None:
            subject, body, html = render_spike(
                reading, cfg, rate,
                baseline=_spike_baseline(store, reading),
                balance_chart=balance_chart,
            )
        elif decision.kind == KIND_REPEAT:
            # context 自带 days_left/hours_left 时以它为准（与邮件里的日均同源）；
            # context 给不出数（None）时用 unify_runtime_caliber 的兜底值补位，
            # 不能让模板收不到 —— 那会让「预计可用」整行消失。
            payload: dict[str, Any] = dict(context or {})
            if payload.get("days_left") is None:
                payload["days_left"] = days_left
            if payload.get("hours_left") is None:
                payload["hours_left"] = hours_left
            payload["last_alert"] = _last_repeat_alert(store, reading, decision)
            subject, body, html = render_repeat(reading, cfg, **payload, balance_chart=balance_chart)
        else:
            subject, body, html = render_alert(
                reading, cfg, level="critical", rate=rate,
                days_left=days_left, hours_left=hours_left, balance_chart=balance_chart,
            )
        notifier.send(subject, body, html)
    except NotifyError as exc:
        logging.error("邮件发送失败：%s", exc)
        if store is not None and decision.alert_id:
            store.meta_set(
                f"alert:last_error:{decision.alert_id}",
                f"{datetime.now().astimezone():%Y-%m-%dT%H:%M:%S} {exc}",
            )


def emit_alerts(
    cfg: dict[str, Any],
    decisions: list[AlertDecision],
    *,
    notifier: EmailNotifier | None = None,
    reading=None,
    rate=None,
    days_left: float | None = None,
    hours_left: float | None = None,
    context: dict[str, Any] | None = None,
    store=None,
) -> None:
    """把策略决策落到本地日志，并按需发邮件 / webhook。

    输出约定：需要人看见的行以 ``ALERT`` / ``DEFER`` 开头，字段固定；
    被去重或静默丢弃的只在 DEBUG 日志里留痕，避免刷屏。
    """
    notifier = notifier or EmailNotifier(cfg)
    for decision in decisions:
        if decision.status == "sent":
            print("\n⚠ " + decision.message())
            print(decision.line())
            logging.info(
                "告警已记录 id=%s kind=%s level=%s code=%s amount=%s reason=%s",
                decision.alert_id, decision.kind, decision.level, decision.room_code,
                decision.amount, decision.reason,
            )
            push(cfg, decision.message())
            if reading is not None:
                deliver_email(cfg, decision, notifier, reading, rate=rate,
                              days_left=days_left, hours_left=hours_left,
                              context=context, store=store)
        elif decision.status == "deferred":
            print(decision.line())
        elif decision.status == "cancelled":
            print(
                f"静默期告警已撤销（余额已恢复）：code={decision.room_code or '-'} "
                f"amount={decision.amount}"
            )
        else:
            logging.debug("%s", decision.line())


def notify_auth_failure(
    svc: DezhiService,
    cfg: dict[str, Any],
    notifier: EmailNotifier,
    exc: Exception,
    *,
    now: datetime | None = None,
) -> str:
    """Token 失效提醒：邮件 + webhook。

    已取消发送上限：每次 token 失效都立即发一封，不再按
    ``alert.auth_failure.min_interval_hours`` 节流。``AUTH_FAILURE_KEY``
    仍会写入，仅作为「最近一次提醒时间」的留痕，不再参与拦截。

    返回可直接打印的一行中文状态，便于 watch 日志排查。
    """
    conf = cfg["alert"].get("auth_failure") or {}
    if not conf.get("enabled", True):
        return "Token 失效提醒已关闭（alert.auth_failure.enabled=false）"

    now = now or datetime.now().astimezone()

    ready, why = notifier.readiness()
    email_sent = False
    if ready:
        subject, body, html = render_auth_failure(exc, cfg, when=now)
        try:
            notifier.send(subject, body, html)
            email_sent = True
        except NotifyError as send_exc:
            logging.error("Token 失效提醒邮件发送失败：%s", send_exc)
    else:
        logging.warning("Token 失效提醒邮件未发送：%s", why)

    webhook = bool(cfg["alert"].get("webhook"))
    if webhook:
        push(
            cfg,
            "【德智用电】Token 已失效，余额监控暂停。\n"
            f"{exc}\n请重新抓包，并通过 DEZHI_TOKEN 更新容器。",
        )

    if email_sent or webhook:
        svc.store.meta_set(AUTH_FAILURE_KEY, int(now.timestamp()), now=now)
        channels = " + ".join(
            name for name, ok in (("邮件", email_sent), ("webhook", webhook)) if ok
        )
        return f"已发送 Token 失效提醒（{channels}），请重新抓包后更新 token"
    return f"Token 失效提醒未发送：{why}"


def clear_auth_failure_flag(store) -> None:
    """查询恢复成功后清空去重键，下一次失效立即提醒。"""
    if store.meta_get(AUTH_FAILURE_KEY):
        store.meta_set(AUTH_FAILURE_KEY, None)


def check_reading(
    svc: DezhiService,
    cfg: dict[str, Any],
    policy: AlertPolicy,
    reading,
) -> tuple[list[AlertDecision], Any]:
    """一次读数跑完整判定：余额两级 + 短时高耗。返回 (决策列表, 速率)。"""
    decisions = list(policy.process(reading))
    room_code = reading.room.room_code if reading.room else ""
    rate = None
    if room_code and cfg["alert"].get("spike", {}).get("enabled", False):
        spike_cfg = cfg["alert"]["spike"]
        rate = hourly_rate(
            svc.store,
            room_code,
            window_minutes=int(spike_cfg.get("window_minutes", 60)),
            min_gap_minutes=float(spike_cfg.get("min_gap_minutes", 20)),
            max_gap_minutes=float(spike_cfg.get("max_gap_minutes", 90)),
        )
        spike = policy.check_spike(reading, rate)
        if spike is not None:
            decisions.append(spike)
    return decisions, rate


def runtime_for(
    svc: DezhiService, reading, days: int = 7
) -> tuple[float | None, float | None]:
    """按最近 days 天日均消费估算可用时长，返回 ``(天数, 小时数)``。"""
    room_code = reading.room.room_code if reading.room else ""
    if not room_code or reading.amount is None:
        return None, None
    burn = svc.store.daily_burn(room_code, days=days, now=reading.fetched_at)
    if not burn or burn <= 0:
        return None, None
    return summary_mod.estimate_runtime(reading.amount, burn)


def unify_runtime_caliber(
    context: dict | None,
    fallback: tuple[float | None, float | None],
) -> tuple[float | None, float | None]:
    """同一轮告警里统一「预计可用」口径（docs/14 §P1-3）。

    ``repeat_context()`` 的 ``days_left/hours_left`` 与同一封邮件的日均同源
    （都来自 ``window_usage``），而 ``runtime_for()`` 走 ``daily_burn`` 净额斜率
    （口径 A）。同一轮里两套口径会让读者反推出矛盾的可用时长 ——
    实测 126h 覆盖、真实 4.00 元/天、余额 20 元时，日均行 3.00 × 5.0 天 = 15.0 ≠ 20.0。

    优先用 ``context``（与日均同源）；``context`` 缺失或给不出数时保留旧口径，
    不得让邮件完全没有「预计可用」。
    """
    if context:
        days = context.get("days_left")
        hours = context.get("hours_left")
        if days is not None or hours is not None:
            return days, hours
    return fallback


def _token_age_hours(cached: dict[str, Any]) -> float | None:
    try:
        return max(0.0, (time.time() - float(cached.get("saved_at", 0))) / 3600.0)
    except (TypeError, ValueError):
        return None


# -------------------------------------------------------------------- commands
def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    print("== 配置 ==")
    print(f"base_url     : {cfg['gateway']['base_url']}")
    print(f"auth.mode    : {cfg['auth']['mode']}")
    print(f"room         : {cfg['room'].get('name') or '-'} / {cfg['room'].get('code') or '-'}"
          f" (id={cfg['room'].get('id') or '-'})")
    print(f"room_list    : {cfg['endpoints']['room_list']}")
    print(f"balance      : {cfg['endpoints']['balance'] or '(未定，走 candidates)'}")
    print(f"token_file   : {cfg['auth']['token_file']}")
    print()
    print("== 网关连通性 ==")
    print(dump(svc.client.ping()))
    print()
    print("== 本地 token ==")
    cached = svc.auth.store.load()
    if cached:
        print(f"token        : {redact(cached.get('token'))}")
        print(f"saved_at     : {cached.get('saved_at')}")
        age = _token_age_hours(cached)
        if age is not None:
            ttl = float(cfg["auth"].get("token_ttl_hours", 12))
            hint = "已超过本地 TTL，建议重新抓包" if age >= ttl else "正常"
            print(f"age          : {age:.1f}h（本地 TTL {ttl:.0f}h，{hint}）")
    else:
        print("(无缓存)")
    print()
    print("== 告警策略 ==")
    alert_cfg = cfg["alert"]
    spike = alert_cfg.get("spike", {})
    print(f"threshold    : {alert_cfg.get('threshold')} 元（预警，仅日志）")
    print(f"mail_threshold: {alert_cfg.get('mail_threshold')} 元（告警，发邮件）")
    print(f"quiet_hours  : {alert_cfg.get('quiet_hours') or '(不静默)'}")
    print(f"defer        : {alert_cfg.get('defer_in_quiet')}")
    print("rate_limit   : 已取消（日请求次数与邮件发送条数均不受任何上限约束）")
    print(f"spike        : {'on' if spike.get('enabled') else 'off'} "
          f"{spike.get('threshold')} 元/小时，窗口 {spike.get('window_minutes')} 分钟，"
          f"静默{'不生效' if spike.get('ignore_quiet_hours') else '生效'}")
    repeat = alert_cfg.get("repeat", {}) or {}
    print(f"repeat       : {'on' if repeat.get('enabled', True) else 'off'} "
          f"{float(repeat.get('threshold', 3.0)):.2f} 元 / 每次命中即发，"
          f"静默{'不生效' if repeat.get('ignore_quiet_hours', True) else '生效'}")
    try:
        lv = levels_mod.load_level_config(alert_cfg)
        print(f"levels       : {'on' if lv.enabled else 'off'} "
              f"1级≤{lv.threshold_of(1)} 2级≤{lv.threshold_of(2)} "
              f"3级≤{lv.threshold_of(3)} 4级≤{lv.threshold_of(4)} 元；"
              f"恢复线 {lv.recovery_threshold} 元；命中即发（无同级抑制）")
    except ConfigError as exc:
        print(f"levels       : 配置非法 - {exc}")
    watch_cfg = cfg.get("watch", {}) or {}
    _floor = int(float(watch_cfg.get("min_interval_seconds", 0) or 0))
    print(f"watch        : 正常 {watch_cfg.get('interval_minutes', 30)} 分钟，"
          f"低余额 {watch_cfg.get('low_interval_minutes', 30)} 分钟，"
          f"频率下限 {'无限制' if _floor <= 0 else str(_floor) + ' 秒'}")
    stats_cfg = cfg.get("stats", {}) or {}
    daily = stats_cfg.get("daily_summary", {}) or {}
    weekly = stats_cfg.get("weekly_summary", {}) or {}
    weekdays = "一二三四五六日"
    try:
        raw_weekday = int(weekly.get("weekday", 6))
        weekday = weekdays[raw_weekday] if 0 <= raw_weekday <= 6 else "-"
    except (TypeError, ValueError):
        weekday = "-"
    print(f"daily        : {'on' if daily.get('enabled') else 'off'} "
          f"{daily.get('at') or '-'}（到点后每次轮询都发）")
    print(f"weekly       : {'on' if weekly.get('enabled') else 'off'} "
          f"周{weekday} {weekly.get('at') or '-'}（到点后每次轮询都发）")
    rt = runtime_mod.settings(cfg)
    print(f"runtime      : mode={rt['mode']} recent={rt['recent_hours']:.0f}h "
          f"history={rt['history_days']:.0f}d k={rt['shrink_k']:.0f} "
          f"scale=[{rt['scale_min']},{rt['scale_max']}] max_rate={rt['max_rate']:.0f}元/h")
    print()
    print("== 通知通道 ==")
    notifier = svc.notifier
    ready, why = notifier.readiness()
    print(f"channels     : {', '.join(cfg['notify'].get('channels') or []) or '(空)'}")
    print(f"email        : {'就绪' if ready else '未就绪'}  {notifier.mask()}")
    if not ready:
        print(f"               原因：{why}")
    print()
    print("== 解析路径 ==")
    for p in cfg["parse"]["amount_paths"][:8]:
        print(f"  - {p}")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.username:
        cfg["auth"]["username"] = args.username
    if args.password:
        cfg["auth"]["password"] = args.password
    svc = DezhiService(cfg)
    token = svc.login()
    print(f"登录成功，token={redact(token)}")
    return 0


def cmd_rooms(args: argparse.Namespace) -> int:
    svc = DezhiService(load_config(args.config))
    rooms = svc.rooms()
    if not rooms:
        print("未取到房间。可能原因：端点路径不对 / 账号角色不是住户 / 返回结构变化。")
        return 2
    for room in rooms:
        print(dump(room.as_dict()))
    return 0


def cmd_balance(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.threshold is not None:
        cfg["alert"]["threshold"] = args.threshold
    if args.mail_threshold is not None:
        cfg["alert"]["mail_threshold"] = args.mail_threshold
    if args.repeat_threshold is not None:
        cfg["alert"].setdefault("repeat", {})["threshold"] = args.repeat_threshold
    svc = DezhiService(cfg)
    reading = svc.balance(room_code=args.room, room_id=args.room_id, room_type=args.room_type)
    out = reading.as_dict()
    out["raw_value"] = str(reading.raw_value)
    print(dump(out))

    policy = AlertPolicy(cfg, svc.store)
    decisions, rate = check_reading(svc, cfg, policy, reading)
    repeat_sent = any(d.kind == KIND_REPEAT and d.status == "sent" for d in decisions)
    context = (
        summary_mod.repeat_context(
            svc.store, reading, unit_price=reading.unit_price, cfg=cfg,
        )
        if repeat_sent else None
    )
    days_left, hours_left = unify_runtime_caliber(
        context, runtime_for(svc, reading),
    )
    emit_alerts(
        cfg, decisions,
        notifier=svc.notifier, reading=reading, rate=rate,
        days_left=days_left, hours_left=hours_left, context=context,
        store=svc.store,
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    reading = svc.balance(room_code=args.room)
    report = build_report(svc.client, cfg, svc.store, reading, days=args.days)
    if args.json:
        print(dump(report))
        return 0

    rate = report["hourly_rate"]
    rate_text = "-"
    if rate.get("rate"):
        rate_text = (f"{rate['rate']} 元/小时（{rate['gap_minutes']:.0f} 分钟，"
                     f"{rate['delta']} 元）")
    elif rate.get("status") not in (None, "ok"):
        status = str(rate["status"])
        hint = RATE_STATUS_HINTS.get(status, "")
        rate_text = f"-（{status}：{hint}）" if hint else f"-（{status}）"

    print(f"房间          {((report.get('room') or {}).get('name') or '-')}"
          f"（{((report.get('room') or {}).get('room_code') or '-')}）")
    print(f"当前余额      {report['balance']} 元")
    spend = report.get("today_spend")
    if spend is not None:
        print(f"今日已花费    {spend} 元"
              f"（{report['today_kwh']} kWh × {report['unit_price']} 元/kWh）")
    else:
        print("今日已花费    -（平台未返回今日用电量）")
    print(f"最近一小时    {rate_text}")
    burn = report.get("daily_burn")
    burn_text = f"{float(burn):.2f}" if burn is not None else "-"
    print(f"日均消耗      {burn_text} 元/天"
          f"（近 {report.get('window_days')} 天）")
    print(f"预计可用      {report.get('runtime_text') or '-'}")
    print()
    print(format_trend(report.get("trend") or []))
    return 0


def cmd_trend(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    room = args.room or cfg["room"].get("code") or ""
    print(dump(svc.trend(room, days=args.days)))
    return 0


def cmd_alerts(args: argparse.Namespace) -> int:
    svc = DezhiService(load_config(args.config))
    rows = svc.store.alerts(args.room, limit=args.limit, status=args.status, kind=args.kind)
    if not rows:
        print("(无告警记录)")
        return 0
    print(f"{'CREATED':20} {'KIND':18} {'STATUS':10} {'AMOUNT':8} REASON")
    print("-" * 88)
    for row in rows:
        print(
            f"{str(row.get('created_at') or '-'):20} {str(row.get('kind') or '-'):18} "
            f"{str(row.get('status') or '-'):10} {str(row.get('amount') or '-'):8} "
            f"{row.get('reason') or '-'}"
        )
    return 0


def cmd_maintenance(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    result = svc.store.purge(days=args.days)
    print(dump({"db": str(svc.store.path), "days": args.days, "deleted": result}))
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    notifier = EmailNotifier(cfg)
    ready, why = notifier.readiness()
    print(f"通道        : {notifier.mask()}")
    if not ready:
        print(f"未就绪      : {why}")
        return 2
    # 测试邮件是唯一显示完整收发地址的地方，方便确认新增收件人
    print(f"发件账号    : {notifier.username}")
    print(f"收件人      : {', '.join(notifier.recipients)}")

    if getattr(args, "chart", False):
        return _notify_test_chart(cfg, notifier)

    subject, body, html = render_self_test(
        sender=notifier.username,
        recipients=notifier.recipients,
    )
    try:
        notifier.send(subject, body, html)
    except NotifyError as exc:
        print(f"发送失败    : {exc}")
        return 1
    print("已发送      : 请检查收件箱（含垃圾邮件）")
    return 0


def _notify_test_chart(cfg: dict[str, Any], notifier: EmailNotifier) -> int:
    """用库里最后一条读数渲染一封 1 级预警示例，验证模板与图表（不查询网关）。"""
    svc = DezhiService(cfg)
    room_code = cfg["room"].get("code") or ""
    row = svc.store.last(room_code) if room_code else None
    if not row or row.get("amount") in (None, ""):
        print("无可用读数    : 先跑一次 balance，或用 --room 指定有数据的房间")
        return 2

    amount = to_decimal(row.get("amount"))
    room = Room(
        room_code=row.get("room_code") or room_code,
        name=row.get("room_name") or cfg["room"].get("name"),
        device_id=cfg["room"].get("device_id"),
    )
    price = to_decimal(cfg.get("stats", {}).get("unit_price"))
    reading = BalanceReading(
        amount=amount,
        room=room,
        fetched_at=parse_ts(row.get("fetched_at")) or datetime.now().astimezone(),
        unit_price=price,
    )
    spec = levels_mod.LEVEL_BY_NUMBER[1]
    decision = AlertDecision(
        status="sent", reason="notify_test", amount=amount,
        threshold=3.0, room_code=room.room_code or "",
        room_name=room.name or "", at=reading.fetched_at,
        kind=spec.kind, email=True, level=spec.level,
    )
    digest = build_digest(cfg, svc.store, reading, level=spec,
                          threshold=to_decimal(3.0), now=reading.fetched_at)
    balance_chart = _mail_balance_chart(cfg, svc.store, reading)
    subject, body, html, images = render_level_alert(
        reading, cfg, decision, digest, balance_chart=balance_chart,
    )
    print(f"图表        : {len(images) + int(balance_chart is not None)} 张"
          + (f"（失败：{digest.get('chart_error')}）" if digest.get("chart_error") else ""))
    try:
        notifier.send(subject, body, html, images=images)
    except NotifyError as exc:
        print(f"发送失败    : {exc}")
        return 1
    print("已发送      : 示例预警邮件（1 级），请检查排版与图表")
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    report = svc.summary(args.kind)
    if args.json:
        print(dump(report))
        return 0

    last_reading = reading_for_summary(cfg, svc)
    balance_chart = _mail_balance_chart(cfg, svc.store, last_reading)
    charts, chart_error = _summary_charts(cfg, svc.store, last_reading)
    if args.kind == "daily":
        subject, body, html = render_daily_summary(report, charts=charts, balance_chart=balance_chart)
    else:
        subject, body, html = render_weekly_summary(report, charts=charts, balance_chart=balance_chart)
    print(f"主题        : {subject}")
    print(body)
    if not args.send:
        print("\n（未发送；加 --send 才会投递邮件）")
        return 0

    notifier = svc.notifier
    ready, why = notifier.readiness()
    if not ready:
        print(f"未发送      : {why}")
        return 2
    chart_count = len(charts) + int(balance_chart is not None)
    if chart_count:
        print(f"图表        : {chart_count} 张")
    if chart_error:
        print(f"详细图表未生成 : {chart_error}")
    elif not chart_count:
        print("图表        : 历史数据不足，邮件不含趋势图")
    try:
        notifier.send(subject, body, html, images=[c.as_tuple() for c in charts])
    except NotifyError as exc:
        print(f"发送失败    : {exc}")
        return 1
    print("\n已发送      : 手动发送不写入自动调度去重键")
    return 0


def reading_for_summary(cfg: dict[str, Any], svc: DezhiService):
    """取库里最后一条读数构造 BalanceReading，供手动汇总生成图表。

    ``svc.summary()`` 内部已经查过一次余额，但返回值只有统计字典；
    图表需要「读数时刻 + 电价 + 房间」，这里按同一房间回读一次，失败返回 None
    （调用方拿不到读数时就不出图，邮件正文照发）。
    """
    room_code = cfg.get("room", {}).get("code") or ""
    row = svc.store.last(room_code) if room_code else None
    if not row:
        return None
    amount = to_decimal(row.get("amount"))
    room = Room(
        room_code=row.get("room_code") or room_code,
        name=row.get("room_name") or cfg.get("room", {}).get("name"),
        device_id=cfg.get("room", {}).get("device_id"),
    )
    return BalanceReading(
        amount=amount,
        room=room,
        fetched_at=parse_ts(row.get("fetched_at")) or datetime.now().astimezone(),
        unit_price=to_decimal(cfg.get("stats", {}).get("unit_price")),
    )


def cmd_probe(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    try:
        svc.ensure_token()
        print(f"token: {redact(svc.client.token)}\n")
    except DezhiError as exc:
        print(f"警告：无有效 token（{exc}），探测结果中 mapped 项不可信\n")

    targets = list(PRESETS)
    if args.file:
        extra = [
            (args.method, line.strip())
            for line in Path(args.file).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
        targets = extra + targets

    params = {}
    if args.room:
        params[cfg["params"]["room_code"]] = args.room

    results = probe_many(svc.client, targets, params=params or None)
    print()
    print(f"{'METHOD':6} {'VERDICT':14} {'CODE':6} PATH")
    print("-" * 90)
    for item in results:
        print(f"{item.method:6} {item.verdict:14} {str(item.code or '-'):6} {item.path}")
        if item.note:
            print(f"{'':6} {'':14} {'':6} └ {item.note}  {item.msg}")
    print()
    print("统计:", summarize(results))

    if args.json:
        Path(args.json).write_text(
            json.dumps([r.as_dict() for r in results], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"已写入 {args.json}")
    return 0


def _mail_balance_chart(cfg: dict[str, Any], store, reading):
    """从最近 24 小时的房间读数生成邮件小图，取数或绘图失败时跳过。"""
    if store is None or reading is None or reading.room is None or not reading.room.room_code:
        return None
    settings = ((cfg or {}).get("stats", {}) or {}).get("charts", {}) or {}
    if not settings.get("enabled", True):
        return None
    try:
        from dezhi.charts import build_compact_balance_chart
        from dezhi.stats import timezone_of

        end = reading.fetched_at
        tz = timezone_of(cfg)
        history = store.readings_between(reading.room.room_code, end - timedelta(hours=24), end)
        points = [(row["_ts"].astimezone(tz), row["amount"]) for row in history if row.get("_ts")]
        points.append((end.astimezone(tz).replace(microsecond=0), reading.amount))
        return build_compact_balance_chart(points)
    except Exception as exc:  # noqa: BLE001 - 图表是可选内容
        logging.warning("邮件余额小图未生成（%s）", type(exc).__name__)
        return None


def _summary_charts(cfg: dict[str, Any], store, reading, *, days: int = 7):
    """为日报 / 周报生成详细趋势 PNG；失败时继续发送汇总。"""
    room_code = reading.room.room_code if (reading and reading.room) else ""
    if not room_code:
        return [], None
    settings = ((cfg or {}).get("stats", {}) or {}).get("charts", {}) or {}
    if not settings.get("enabled", True):
        return [], None
    try:
        from dezhi.charts import build_charts
        from dezhi.stats import daily_series, timezone_of

        series = daily_series(
            store, room_code, days=days, now=reading.fetched_at,
            unit_price=reading.unit_price, tz=timezone_of(cfg),
        )
        if not series:
            return [], None
        charts = build_charts(
            series,
            width=float(settings.get("width", 5.5) or 5.5),
            height=float(settings.get("height", 2.2) or 2.2),
            dpi=int(settings.get("dpi", 110) or 110),
        )
        return charts, None
    except Exception as exc:  # noqa: BLE001 - 图表只是增强，不能拖垮汇总
        logging.warning("汇总详细图表未生成：%s", exc)
        return [], f"{type(exc).__name__}: {exc}"


def _maybe_summaries(svc: DezhiService, cfg: dict[str, Any], reading) -> None:
    """到点发送日报 / 周报，按天 / ISO 周去重。"""
    now = reading.fetched_at
    due = summary_mod.due_summaries(cfg, now, svc.store)
    if not due:
        return
    notifier = svc.notifier
    ready, why = notifier.readiness()
    if not ready:
        logging.warning("汇总未发送（%s）：%s", "/".join(due), why)
        return
    for kind in due:
        try:
            report = summary_mod.build_summary(
                kind, svc.store, reading, unit_price=reading.unit_price, now=now
            )
            balance_chart = _mail_balance_chart(cfg, svc.store, reading)
            charts, _chart_error = _summary_charts(cfg, svc.store, reading)
            if kind == "daily":
                subject, body, html = render_daily_summary(report, charts=charts, balance_chart=balance_chart)
            else:
                subject, body, html = render_weekly_summary(report, charts=charts, balance_chart=balance_chart)
            notifier.send(subject, body, html, images=[c.as_tuple() for c in charts])
            summary_mod.mark_sent(kind, svc.store, now)
            logging.info("汇总已发送 kind=%s at=%s charts=%d", kind, report.get("at"),
                         len(charts) + int(balance_chart is not None))
        except NotifyError as exc:
            logging.warning("%s 汇总发送失败：%s", kind, exc)


def _last_known_amount(store, room_code: str) -> float | None:
    """库里最后一条读数的余额；查询失败时用它决定下一轮轮询间隔。"""
    if not room_code:
        return None
    row = store.last(room_code)
    if not row:
        return None
    try:
        return float(row.get("amount"))
    except (TypeError, ValueError):
        return None


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.threshold is not None:
        cfg["alert"]["threshold"] = args.threshold
    if args.mail_threshold is not None:
        cfg["alert"]["mail_threshold"] = args.mail_threshold
    if args.webhook:
        cfg["alert"]["webhook"] = args.webhook
    if args.webhook_kind:
        cfg["alert"]["webhook_kind"] = args.webhook_kind
    if args.repeat_threshold is not None:
        cfg["alert"].setdefault("repeat", {})["threshold"] = args.repeat_threshold

    svc = DezhiService(cfg)
    policy = AlertPolicy(cfg, svc.store)
    notifier = svc.notifier
    watch_cfg = cfg.get("watch", {}) or {}
    normal = args.interval if args.interval is not None else int(
        float(watch_cfg.get("interval_minutes", 30) or 30) * 60
    )
    low = args.low_interval if args.low_interval is not None else int(
        float(watch_cfg.get("low_interval_minutes", 30) or 30) * 60
    )
    # 频率下限已取消：默认 0 = 不限制，日请求次数不受任何上限约束。
    # 需要自我保护时在配置里设 watch.min_interval_seconds（如 300 / 1800）即可恢复下限。
    floor = int(float(watch_cfg.get("min_interval_seconds", 0) or 0))
    floor = max(0, floor)
    normal = max(floor, int(normal))
    low = max(floor, int(low))
    low = min(low, normal)          # 正常间隔更短时，不退化成更慢
    repeat = cfg["alert"].get("repeat", {}) or {}
    repeat_threshold = float(repeat.get("threshold", 3.0))
    # 四级预警开启时，低余额档位以 1 级阈值为准，轮询加速才跟得上
    if policy.levels.enabled:
        repeat_threshold = float(policy.levels.threshold_of(1))
    room_code = args.room or cfg["room"].get("code") or ""
    print(
        f"开始监控 room={room_code or '-'} interval={normal}s low={low}s "
        f"floor={'none' if floor <= 0 else str(floor) + 's'} "
        f"warn={policy.threshold} mail={policy.mail_threshold} "
        f"spike={policy.spike_threshold}/h "
        + (
            f"levels=on(≤{policy.levels.threshold_of(1)}/"
            f"{policy.levels.threshold_of(2)}/{policy.levels.threshold_of(3)}/"
            f"{policy.levels.threshold_of(4)}) "
            if policy.levels.enabled else
            f"repeat={repeat_threshold:.2f}元/每次命中即发 "
        )
        + f"quiet={cfg['alert'].get('quiet_hours') or 'off'} db={svc.store.path}"
    )
    ready, why = notifier.readiness()
    print(f"邮件通道：{'就绪' if ready else '未就绪 - ' + why}  {notifier.mask()}")
    while True:
        reading = None
        try:
            reading = svc.balance(room_code=args.room)
            clear_auth_failure_flag(svc.store)
            print(f"[{reading.fetched_at:%H:%M:%S}] {reading.amount} {reading.unit} "
                  f"status={reading.status} via {reading.endpoint}")
            decisions, rate = check_reading(svc, cfg, policy, reading)
            repeat_sent = any(
                d.kind == KIND_REPEAT and d.status == "sent" for d in decisions
            )
            context = (
                summary_mod.repeat_context(
                    svc.store, reading, unit_price=reading.unit_price, cfg=cfg,
                )
                if repeat_sent else None
            )
            days_left, hours_left = unify_runtime_caliber(
                context, runtime_for(svc, reading),
            )
            emit_alerts(
                cfg, decisions, notifier=notifier, reading=reading, rate=rate,
                days_left=days_left, hours_left=hours_left, context=context,
                store=svc.store,
            )
            _maybe_summaries(svc, cfg, reading)
        except AuthError as exc:
            print(f"token 失效：{exc}")
            print(notify_auth_failure(svc, cfg, notifier, exc))
        except DezhiError as exc:
            print(f"查询失败：{exc}")
        except KeyboardInterrupt:
            print("停止")
            return 0

        interval = normal
        # 查询失败时 reading 为 None：沿用库里最后一条读数的余额判断快慢档，
        # 不能因为一次网络抖动就退化成 normal（30 分钟），那会把断档直接翻倍。
        amount = reading.amount if reading is not None else _last_known_amount(
            svc.store, room_code
        )
        if amount is not None and float(amount) <= repeat_threshold:
            interval = low
        now = reading.fetched_at if reading is not None else datetime.now().astimezone()
        wake = summary_mod.next_summary_wake(cfg, now)
        delay = float(interval)
        if wake is not None:
            delay = min(delay, max(1.0, (wake - now).total_seconds()))
        time.sleep(delay)


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dezhi", description="德智用电余额查询工具")
    p.add_argument("-c", "--config", default=None, help="配置文件路径，默认 ./config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="配置与连通性自检").set_defaults(func=cmd_doctor)

    sp = sub.add_parser("login", help="账号密码登录")
    sp.add_argument("--username")
    sp.add_argument("--password")
    sp.set_defaults(func=cmd_login)

    sub.add_parser("rooms", help="列出房间").set_defaults(func=cmd_rooms)

    sp = sub.add_parser("balance", help="查询余额（房间默认取配置）")
    sp.add_argument("--room", help="房间编码，缺省读配置 room.code")
    sp.add_argument("--room-id", dest="room_id", help="房间主键（若接口用 id）")
    sp.add_argument("--room-type", dest="room_type", help="房间类型，如 DORM（接口必填）")
    sp.add_argument("--threshold", type=float, default=None, help="临时覆盖预警阈值（元）")
    sp.add_argument("--mail-threshold", dest="mail_threshold", type=float, default=None,
                    help="临时覆盖邮件告警阈值（元）")
    sp.add_argument("--repeat-threshold", dest="repeat_threshold", type=float, default=None,
                    help="临时覆盖低余额高频提醒阈值（元）")
    sp.set_defaults(func=cmd_balance)

    sp = sub.add_parser("report", help="余额 + 今日花费 + 最近一小时 + 每日趋势")
    sp.add_argument("--room", help="房间编码，缺省读配置")
    sp.add_argument("--days", type=int, default=None, help="趋势展示天数，默认读配置")
    sp.add_argument("--json", action="store_true", help="输出原始 JSON")
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("trend", help="余额趋势与可用天数")
    sp.add_argument("--room", help="房间编码，缺省读配置")
    sp.add_argument("--days", type=int, default=7, help="日均消耗的统计窗口（天），默认 7")
    sp.set_defaults(func=cmd_trend)

    sp = sub.add_parser("alerts", help="查看告警记录")
    sp.add_argument("--room", help="只看某个房间")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--status", choices=["sent", "deferred", "cancelled"])
    sp.add_argument("--kind", choices=["balance_low", "balance_critical",
                                       "balance_repeat", "hourly_spike"])
    sp.set_defaults(func=cmd_alerts)

    sp = sub.add_parser("summary", help="生成或发送日报 / 周报")
    sp.add_argument("kind", choices=["daily", "weekly"])
    sp.add_argument("--json", action="store_true", help="输出原始 JSON")
    sp.add_argument("--send", action="store_true", help="实际发送邮件")
    sp.set_defaults(func=cmd_summary)

    sp = sub.add_parser("maintenance", help="清理历史数据（默认保留 90 天）")
    sp.add_argument("--days", type=int, default=90, help="保留天数，默认 90")
    sp.set_defaults(func=cmd_maintenance)

    sp = sub.add_parser("notify-test", help="发一封测试邮件验证 SMTP")
    sp.add_argument("--chart", action="store_true",
                    help="用库里最后一条读数渲染四级预警示例（含两张图表）")
    sp.set_defaults(func=cmd_notify_test)

    sp = sub.add_parser("probe", help="探测候选端点")
    sp.add_argument("--file", help="额外候选路径清单（每行一个）")
    sp.add_argument("--method", default="GET")
    sp.add_argument("--room", help="探测时携带的房间编码")
    sp.add_argument("--json", help="结果写入 JSON 文件")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("watch", help="常驻监控 + 阈值/高耗告警")
    sp.add_argument("--room", help="房间编码，缺省读配置")
    sp.add_argument("--interval", type=int, default=None,
                    help="正常轮询间隔（秒），缺省读 watch.interval_minutes；不设下限")
    sp.add_argument("--low-interval", dest="low_interval", type=int, default=None,
                    help="低余额轮询间隔（秒），缺省读 watch.low_interval_minutes；不设下限")
    sp.add_argument("--threshold", type=float, default=None, help="预警阈值（元）")
    sp.add_argument("--mail-threshold", dest="mail_threshold", type=float, default=None,
                    help="邮件告警阈值（元）")
    sp.add_argument("--repeat-threshold", dest="repeat_threshold", type=float, default=None,
                    help="低余额高频提醒阈值（元）")
    sp.add_argument("--webhook", help="告警推送地址（留空则只写本地日志/邮件）")
    sp.add_argument("--webhook-kind", dest="webhook_kind",
                    choices=["generic", "wecom", "dingtalk", "serverchan"])
    sp.set_defaults(func=cmd_watch)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    try:
        return int(args.func(args) or 0)
    except AuthError as exc:
        logging.error(
            "%s；token 已失效，请重新抓包（python recon/pc_capture.py --save-token）"
            "后更新 DEZHI_TOKEN",
            exc,
        )
        return 1
    except DezhiError as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
