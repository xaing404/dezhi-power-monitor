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
    python cli.py watch --interval 3600  # 常驻监控（余额 + 短时高耗）
    python cli.py maintenance --days 90  # 清理 90 天前的读数与告警
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from dezhi import AlertDecision, AlertPolicy, DezhiService, EmailNotifier, load_config
from dezhi import summary as summary_mod
from dezhi.alert import KIND_REPEAT, KIND_SPIKE
from dezhi.client import dump, redact
from dezhi.errors import AuthError, DezhiError, NotifyError
from dezhi.notify import (
    render_alert,
    render_auth_failure,
    render_daily_summary,
    render_repeat,
    render_report,
    render_spike,
    render_weekly_summary,
)
from dezhi.probe import PRESETS, probe_many, summarize
from dezhi.stats import build_report, format_trend, hourly_rate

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


def deliver_email(
    cfg: dict[str, Any],
    decision: AlertDecision,
    notifier: EmailNotifier,
    reading,
    rate=None,
    days_left: float | None = None,
    hours_left: float | None = None,
    context: dict[str, Any] | None = None,
) -> None:
    """按决策发邮件；未配置或发送失败只记日志，不打断主流程。"""
    if not decision.email:
        return
    ready, why = notifier.readiness()
    if not ready:
        logging.warning("邮件未发送：%s", why)
        return
    try:
        if decision.kind == KIND_SPIKE and rate is not None:
            subject, body, html = render_spike(reading, cfg, rate)
        elif decision.kind == KIND_REPEAT:
            subject, body, html = render_repeat(reading, cfg, **(context or {}))
        else:
            subject, body, html = render_alert(
                reading, cfg, level="critical", rate=rate,
                days_left=days_left, hours_left=hours_left,
            )
        notifier.send(subject, body, html)
    except NotifyError as exc:
        logging.error("邮件发送失败：%s", exc)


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
                "告警已记录 id=%s kind=%s code=%s amount=%s reason=%s",
                decision.alert_id, decision.kind, decision.room_code,
                decision.amount, decision.reason,
            )
            push(cfg, decision.message())
            if reading is not None:
                deliver_email(cfg, decision, notifier, reading, rate=rate,
                              days_left=days_left, hours_left=hours_left,
                              context=context)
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
    """Token 失效提醒：邮件 + webhook，按 alert.auth_failure 配置去重。

    返回可直接打印的一行中文状态，便于 watch 日志排查。
    """
    conf = cfg["alert"].get("auth_failure") or {}
    if not conf.get("enabled", True):
        return "Token 失效提醒已关闭（alert.auth_failure.enabled=false）"

    now = now or datetime.now().astimezone()
    interval = max(0.0, float(conf.get("min_interval_hours", 6) or 0))
    last_raw = svc.store.meta_get(AUTH_FAILURE_KEY)
    try:
        last_at = float(last_raw) if last_raw else None
    except (TypeError, ValueError):
        last_at = None
    if last_at is not None and interval > 0:
        elapsed = (now.timestamp() - last_at) / 3600.0
        if elapsed < interval:
            return f"Token 失效提醒已发送过，约 {interval - elapsed:.1f} 小时后再次提醒"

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
    print(f"min_interval : {alert_cfg.get('min_interval_hours')}h")
    print(f"spike        : {'on' if spike.get('enabled') else 'off'} "
          f"{spike.get('threshold')} 元/小时，窗口 {spike.get('window_minutes')} 分钟，"
          f"静默{'不生效' if spike.get('ignore_quiet_hours') else '生效'}")
    repeat = alert_cfg.get("repeat", {}) or {}
    print(f"repeat       : {'on' if repeat.get('enabled', True) else 'off'} "
          f"{float(repeat.get('threshold', 3.0)):.2f} 元 / "
          f"{float(repeat.get('interval_minutes', 30) or 30):.0f} 分钟，"
          f"静默{'不生效' if repeat.get('ignore_quiet_hours', True) else '生效'}")
    watch_cfg = cfg.get("watch", {}) or {}
    print(f"watch        : 正常 {watch_cfg.get('interval_minutes', 60)} 分钟，"
          f"低余额 {watch_cfg.get('low_interval_minutes', 30)} 分钟")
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
          f"{daily.get('at') or '-'}（按天去重）")
    print(f"weekly       : {'on' if weekly.get('enabled') else 'off'} "
          f"周{weekday} {weekly.get('at') or '-'}（按 ISO 周去重）")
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
        summary_mod.repeat_context(svc.store, reading, unit_price=reading.unit_price)
        if repeat_sent else None
    )
    days_left, hours_left = runtime_for(svc, reading)
    emit_alerts(
        cfg, decisions,
        notifier=svc.notifier, reading=reading, rate=rate,
        days_left=days_left, hours_left=hours_left, context=context,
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
    subject = "邮件通道自检"
    body = (
        "这是一封测试邮件，收到即说明 SMTP 配置正确。\n\n"
        f"发件账号：{notifier.username}\n"
        f"收件人：{', '.join(notifier.recipients)}\n"
        f"时间：{datetime.now().astimezone():%Y-%m-%d %H:%M:%S}\n"
    )
    try:
        notifier.send(subject, body)
    except NotifyError as exc:
        print(f"发送失败    : {exc}")
        return 1
    print("已发送      : 请检查收件箱（含垃圾邮件）")
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    report = svc.summary(args.kind)
    if args.json:
        print(dump(report))
        return 0

    if args.kind == "daily":
        subject, body, html = render_daily_summary(report)
    else:
        subject, body, html = render_weekly_summary(report)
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
    try:
        notifier.send(subject, body, html)
    except NotifyError as exc:
        print(f"发送失败    : {exc}")
        return 1
    print("\n已发送      : 手动发送不写入自动调度去重键")
    return 0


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
            if kind == "daily":
                subject, body, html = render_daily_summary(report)
            else:
                subject, body, html = render_weekly_summary(report)
            notifier.send(subject, body, html)
            summary_mod.mark_sent(kind, svc.store, now)
            logging.info("汇总已发送 kind=%s at=%s", kind, report.get("at"))
        except NotifyError as exc:
            logging.warning("%s 汇总发送失败：%s", kind, exc)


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
        float(watch_cfg.get("interval_minutes", 60) or 60) * 60
    )
    normal = max(300, int(normal))  # 硬下限 5 分钟，避免高频打第三方接口
    low = args.low_interval if args.low_interval is not None else int(
        float(watch_cfg.get("low_interval_minutes", 30) or 30) * 60
    )
    low = max(1800, int(low))       # 低余额 30 分钟下限
    low = min(low, normal)          # 正常间隔更短时，不退化成更慢
    repeat = cfg["alert"].get("repeat", {}) or {}
    repeat_threshold = float(repeat.get("threshold", 3.0))
    room_code = args.room or cfg["room"].get("code") or ""
    print(
        f"开始监控 room={room_code or '-'} interval={normal}s low={low}s "
        f"warn={policy.threshold} mail={policy.mail_threshold} "
        f"spike={policy.spike_threshold}/h repeat={repeat_threshold:.2f}元/"
        f"{float(repeat.get('interval_minutes', 30) or 30):.0f}m "
        f"quiet={cfg['alert'].get('quiet_hours') or 'off'} db={svc.store.path}"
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
                    svc.store, reading, unit_price=reading.unit_price
                )
                if repeat_sent else None
            )
            days_left, hours_left = runtime_for(svc, reading)
            emit_alerts(
                cfg, decisions, notifier=notifier, reading=reading, rate=rate,
                days_left=days_left, hours_left=hours_left, context=context,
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
        if (reading is not None and reading.amount is not None
                and float(reading.amount) <= repeat_threshold):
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

    sub.add_parser("notify-test", help="发一封测试邮件验证 SMTP").set_defaults(
        func=cmd_notify_test
    )

    sp = sub.add_parser("probe", help="探测候选端点")
    sp.add_argument("--file", help="额外候选路径清单（每行一个）")
    sp.add_argument("--method", default="GET")
    sp.add_argument("--room", help="探测时携带的房间编码")
    sp.add_argument("--json", help="结果写入 JSON 文件")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("watch", help="常驻监控 + 阈值/高耗告警")
    sp.add_argument("--room", help="房间编码，缺省读配置")
    sp.add_argument("--interval", type=int, default=None,
                    help="正常轮询间隔（秒），缺省读 watch.interval_minutes")
    sp.add_argument("--low-interval", dest="low_interval", type=int, default=None,
                    help="低余额轮询间隔（秒），下限 1800，缺省读 watch.low_interval_minutes")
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
