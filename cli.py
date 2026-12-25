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
    python cli.py watch                  # 常驻监控（余额 + 短时高耗）
    python cli.py poll-stats             # 只读查看最近 24 小时主查与补查统计
    python cli.py maintenance --days 90  # 清理 90 天前的读数与告警
"""

from __future__ import annotations

import argparse
from functools import cache
import hashlib
import json
import logging
import sqlite3
import random
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import requests

from dezhi import AlertDecision, AlertPolicy, DezhiService, EmailNotifier, load_config, to_decimal
from dezhi import levels as levels_mod
from dezhi import groups as groups_mod
from dezhi import summary as summary_mod
from dezhi.alert import KIND_CRITICAL, KIND_REPEAT, KIND_SPIKE
from dezhi.client import dump, redact
from dezhi.consumption import hourly_meter, POLL_MINUTE, RETRY_MINUTE
from dezhi.digest import build_digest
from dezhi.errors import DeliveryUnknown, AuthError, ConfigError, DezhiError, NotifyError
from dezhi.models import BalanceReading, Room, row_amount, money_text, currency_amount
from dezhi.notify import (
    Delivery,
    render_alert,
    render_auth_failure,
    render_daily_summary,
    render_morning_summary,
    render_level_alert,
    render_repeat,
    render_self_test,
    render_spike,
    render_weekly_summary,
)
from dezhi import runtime as runtime_mod
from dezhi.probe import PRESETS, probe_many, summarize
from dezhi.polling import format_poll_stats, poll_stats, record_poll
from dezhi.stats import format_trend, hourly_rate
from dezhi.store import ReadingStore, parse_ts

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"

RATE_STATUS_HINTS = {
    "too_close": "间隔过短，稍后再测",
    "stale": "间隔过长，巡检断档",
    "recharge": "余额未下降（充值或抄表延迟）",
    "unchanged": "本周期尚未观察到扣费",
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
def push(cfg: dict[str, Any], text: str) -> Delivery:
    """可选的 webhook 推送（企业微信 / 钉钉 / Server酱 / 通用）。"""
    url = cfg["alert"].get("webhook") or ""
    if not url or cfg.get("notify", {}).get("channels") in ([], ["log"]):
        return Delivery("skipped")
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
        resp = requests.post(url, json=payload, timeout=10, allow_redirects=False)
        if not 200 <= resp.status_code < 300:
            logging.warning("Webhook 未受理 HTTP %d", resp.status_code)
            return Delivery("failed", f"HTTP {resp.status_code}")
        if kind in ("wecom", "dingtalk", "serverchan"):
            body = resp.json()
            key = "code" if kind == "serverchan" else "errcode"
            if not isinstance(body, dict) or str(body.get(key)) != "0":
                logging.warning("Webhook 业务拒绝或回执无效")
                return Delivery("failed", "business")
        return Delivery("accepted")
    except (requests.RequestException, ValueError) as exc:
        logging.warning("Webhook 无有效回执 %s", type(exc).__name__)
        return Delivery("unknown", type(exc).__name__)


def _receipt(result) -> Delivery:
    # 保持旧通知器成功时返回 None 的约定。
    # 旧版注入的发送器以正常返回 None 表示已受理。
    if result is None:
        return Delivery("accepted")
    return result if isinstance(result, Delivery) else Delivery("unknown")


def _level_email_content(cfg: dict[str, Any], decision: AlertDecision, reading, store):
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
    except Exception as exc:
        logging.error("预警增强内容生成失败，保留原决策 %s", type(exc).__name__)
        subject = decision.message()
        body = f"{subject}\n阈值 {decision.threshold:.2f} 元\n采样时间 {reading.fetched_at.isoformat()}"
        return subject, body, None, None
    return subject, body, html, images


def _submit_level_copy(notifier, content) -> Delivery:
    subject, body, html, images = content
    if html is None:
        return _receipt(notifier.send(subject, body, None))
    return _receipt(notifier.send(subject, body, html, images=images))


def _send_balance_level_email(cfg, decision, notifier: EmailNotifier, reading, store) -> Delivery:
    """余额提醒：管理员路径的回执照旧，普通成员按档逐人去重、单独发送。"""
    admins, members = notifier.registry.balance_alert_recipients()

    @cache
    def content():
        return _level_email_content(cfg, decision, reading, store)

    def deliver(target) -> Delivery:
        try:
            return _submit_level_copy(target, content())
        except DeliveryUnknown:
            logging.error("余额预警邮件受理结果未知，不重试本次投递")
            return Delivery("unknown")
        except NotifyError as exc:
            logging.error("余额预警邮件未受理：%s", type(exc).__name__)
            return Delivery("failed", type(exc).__name__)
        except Exception as exc:
            logging.error("余额预警邮件受理结果未知，不重试本次投递：%s", type(exc).__name__)
            return Delivery("unknown", type(exc).__name__)

    # 保留正常发件顺序和管理员的 To；成员的地址绝不放入管理员邮件。
    admin = notifier if notifier.recipients == admins else notifier.for_recipients(admins)
    ready, why = admin.readiness()
    result = Delivery("unavailable")
    if ready:
        result = deliver(admin)
    elif admins or not members:
        logging.warning("邮件未发送：%s", why)

    room_code, event_id = decision.room_code, decision.alert_id
    if not room_code or not event_id:
        return result
    if decision.level == 3:
        begin, finish = store.begin_blackout_member, store.finish_blackout_member
    else:
        begin, finish = store.begin_balance_member, store.finish_balance_member
    for address in members:
        target = notifier.for_recipients([address], private=True)
        if not target.readiness()[0]:
            continue
        recipient_key = hashlib.sha256(address.encode("utf-8")).hexdigest()
        try:
            if begin(room_code, recipient_key, event_id):
                receipt = deliver(target)
                finish(room_code, recipient_key, event_id, receipt.state)
        except sqlite3.Error as exc:
            # 占位失败不发；结算失败留作未知，不让下一轮重发给该成员。
            logging.error("普通成员余额提醒投递记录不可用：%s", type(exc).__name__)
    return result


def _spike_baseline(store, reading, cfg=None, *, through=None) -> dict[str, Any] | None:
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
        previous = store.previous(room_code, reading.fetched_at)
        end = through or (parse_ts(previous["fetched_at"]) if previous else None)
        if end is None:
            return None
        usage = summary_mod.runtime_window(store, room_code, 7, end, cfg=cfg)
        burn = summary_mod.runtime_daily_average(usage)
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
        previous = store.last_accepted(room_code, KIND_REPEAT)
        rows = [previous] if previous else []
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
) -> Delivery:
    """按策略决定是否发信，并返回受理证据。"""
    if not decision.email or not getattr(notifier, "enabled", True):
        return Delivery("skipped")
    if (decision.level in levels_mod.LEVEL_BY_NUMBER
            and decision.kind == levels_mod.kind_for(decision.level)
            and store is not None and isinstance(notifier, EmailNotifier)):
        return _send_balance_level_email(cfg, decision, notifier, reading, store)
    if decision.kind == levels_mod.KIND_RECOVERED and isinstance(notifier, EmailNotifier):
        admins, members = notifier.registry.balance_alert_recipients()
        if members:
            notifier = notifier.for_recipients([*admins, *members], blind=True)
    ready, why = notifier.readiness()
    if not ready:
        logging.warning("邮件未发送：%s", why)
        return Delivery("unavailable")
    try:
        if decision.level is not None or decision.kind == levels_mod.KIND_RECOVERED:
            if store is None:
                raise RuntimeError("缺少 store，无法生成统计与图表")
            return _submit_level_copy(notifier, _level_email_content(cfg, decision, reading, store))
        balance_chart = _mail_balance_chart(cfg, store, reading)
        if decision.kind == KIND_SPIKE and rate is not None:
            subject, body, html = render_spike(
                reading, cfg, rate,
                baseline=_spike_baseline(store, reading, cfg, through=getattr(rate, "prev_at", None)),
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
                runtime_basis=(context or {}).get("runtime_basis"),
                runtime_until=(context or {}).get("runtime_until"),
            )
        return _receipt(notifier.send(subject, body, html))
    except DeliveryUnknown:
        logging.error("邮件受理结果未知，暂停此事件的自动重试")
        return Delivery("unknown")
    except NotifyError as exc:
        logging.error("邮件未受理 %s", type(exc).__name__)
        return Delivery("failed", type(exc).__name__)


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
) -> dict:
    """把策略决策落到本地日志，并按需发邮件 / webhook。

    输出约定：需要人看见的行以 ``ALERT`` / ``DEFER`` 开头，字段固定；
    被去重或静默丢弃的只在 DEBUG 日志里留痕，避免刷屏。
    """
    notifier = notifier or EmailNotifier(cfg)
    receipts = {}
    for decision in decisions:
        if decision.status == "sent":
            print("\n⚠ " + decision.message())
            print(decision.line())
            logging.info(
                "告警已记录 id=%s kind=%s level=%s code=%s amount=%s reason=%s",
                decision.alert_id, decision.kind, decision.level, decision.room_code,
                decision.amount, decision.reason,
            )
            for channel in ("webhook", "email"):
                event_id = decision.alert_id
                if store and event_id and not store.begin_delivery(event_id, channel):
                    continue
                try:
                    if channel == "webhook":
                        result = push(cfg, decision.message())
                    elif reading is not None:
                        result = deliver_email(cfg, decision, notifier, reading, rate=rate,
                                               days_left=days_left, hours_left=hours_left,
                                               context=context, store=store)
                    else:
                        result = Delivery("skipped")
                except Exception as exc:
                    logging.error("通知结果未知 channel=%s error=%s", channel, type(exc).__name__)
                    result = Delivery("unknown", type(exc).__name__)
                receipts[(event_id, channel)] = result
                if store and event_id:
                    store.finish_delivery(event_id, channel, result)
        elif decision.status == "deferred":
            print(decision.line())
        elif decision.status == "cancelled":
            print(
                f"静默期告警已撤销（余额已恢复）：code={decision.room_code or '-'} "
                f"amount={decision.amount}"
            )
        else:
            logging.debug("%s", decision.line())
    return receipts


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
    email_label = "邮件"
    if ready:
        subject, body, html = render_auth_failure(exc, cfg, when=now)
        try:
            receipt = _receipt(notifier.send(subject, body, html))
            email_sent = receipt.state in ("accepted", "partial")
            if receipt.state == "partial":
                email_label = "邮件部分受理"
                logging.warning("失效提醒仅部分受理")
            elif not email_sent:
                why = "邮件无成功回执"
        except NotifyError as send_exc:
            logging.error("Token 失效提醒邮件发送失败：%s", type(send_exc).__name__)
            why = "邮件无成功回执"
    else:
        logging.warning("Token 失效提醒邮件未发送：%s", why)

    result = push(cfg, "【德智用电】Token 已失效，余额监控暂停。请更新 DEZHI_TOKEN。")
    webhook = result.state == "accepted"
    svc.store.meta_set("alert:auth_failure:last_attempt", int(now.timestamp()), now=now)
    if not webhook and result.state != "skipped":
        why += "，Webhook 无成功回执"
    if email_sent or webhook:
        svc.store.meta_set(AUTH_FAILURE_KEY, int(now.timestamp()), now=now)
        channels = " + ".join(
            name for name, ok in ((email_label, email_sent), ("webhook", webhook)) if ok
        )
        return f"已发送 Token 失效提醒（{channels}），请更新 token"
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
            now=reading.fetched_at,
            hourly_meter=hourly_meter(cfg),
            window_minutes=int(spike_cfg.get("window_minutes", 60)),
            min_gap_minutes=float(spike_cfg.get("min_gap_minutes", 20)),
            max_gap_minutes=float(spike_cfg.get("max_gap_minutes", 90)),
        )
        spike = policy.check_spike(reading, rate)
        if spike is not None:
            decisions.append(spike)
    return decisions, rate


def _forecast_for(svc: DezhiService, reading, days: int = 7) -> summary_mod.RuntimeForecast:
    room_code = reading.room.room_code if reading.room else ""
    amount = currency_amount(reading.amount, reading.unit, reading.status)
    return summary_mod.runtime_forecast(svc.store, room_code, amount, reading.fetched_at,
                                        cfg=svc.cfg, days=days)


def runtime_for(
    svc: DezhiService, reading, days: int = 7
) -> tuple[float | None, float | None]:
    """按最近 days 天日均消费估算可用时长，返回 ``(天数, 小时数)``。"""
    return _forecast_for(svc, reading, days).time_left


def unify_runtime_caliber(
    context: dict | None,
    fallback: tuple[float | None, float | None],
) -> tuple[float | None, float | None]:
    """优先使用与重复提醒同源的预计可用时长。"""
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
            hint = "已超过本地 TTL，建议更新 token" if age >= ttl else "正常"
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
    print("rate_limit   : 已取消（无全局日上限；四级预警的 1–2 级重复间隔见下方）")
    print(f"spike        : {'on' if spike.get('enabled') else 'off'} "
          f"{spike.get('threshold')} 元/小时，窗口 {spike.get('window_minutes')} 分钟，"
          f"静默{'不生效' if spike.get('ignore_quiet_hours') else '生效'}")
    repeat = alert_cfg.get("repeat", {}) or {}
    print(f"repeat       : {'on' if repeat.get('enabled', True) else 'off'} "
          f"{float(repeat.get('threshold', 3.0)):.2f} 元 / 同余额不重复发邮件，"
          f"静默{'不生效' if repeat.get('ignore_quiet_hours', True) else '生效'}")
    try:
        lv = levels_mod.load_level_config(alert_cfg)
        print("有效余额模式  : " + ("四级预警，停用普通和高频余额策略" if lv.enabled else "传统余额策略"))
        print(f"levels       : {'on' if lv.enabled else 'off'} "
              f"1级≤{lv.threshold_of(1)} 2级≤{lv.threshold_of(2)} "
              f"3级≤{lv.threshold_of(3)} 4级≤{lv.threshold_of(4)} 元；"
              f"恢复线 {lv.recovery_threshold} 元；重复间隔 1 级 {lv.low_repeat_interval_minutes:g} 分钟，"
              f"2 级 {lv.urgent_repeat_interval_minutes:g} 分钟，3–4 级不设间隔，余额不变不重复发邮件")
    except ConfigError as exc:
        print(f"levels       : 配置非法 - {exc}")
    watch_cfg = cfg.get("watch", {}) or {}
    _floor = int(float(watch_cfg.get("min_interval_seconds", 0) or 0))
    schedule = (f"全档每小时第 {POLL_MINUTE} 分钟，持平时第 {RETRY_MINUTE} 分钟补查一次"
                if hourly_meter(cfg) else
                f"正常 {watch_cfg.get('interval_minutes', 30)} 分钟，"
                f"低余额 {watch_cfg.get('low_interval_minutes', 30)} 分钟，"
                f"紧急档 {watch_cfg.get('urgent_interval_minutes', 20)} 分钟，"
                f"低于断电线 {watch_cfg.get('blackout_interval_minutes', 10)} 分钟")
    print(f"watch        : {schedule}，"
          f"频率下限 {'无限制' if _floor <= 0 else str(_floor) + ' 秒'}")
    stats_cfg = cfg.get("stats", {}) or {}
    morning = stats_cfg.get("morning_summary", {}) or {}
    daily = stats_cfg.get("daily_summary", {}) or {}
    weekly = stats_cfg.get("weekly_summary", {}) or {}
    weekdays = "一二三四五六日"
    try:
        raw_weekday = int(weekly.get("weekday", 6))
        weekday = weekdays[raw_weekday] if 0 <= raw_weekday <= 6 else "-"
    except (TypeError, ValueError):
        weekday = "-"
    print(f"业务时区      : {stats_cfg.get('timezone', 'Asia/Shanghai')}，下次汇总 {summary_mod.next_summary_wake(cfg, datetime.now().astimezone())}")
    if spike.get("enabled") and float(watch_cfg.get("interval_minutes", 30)) < float(spike.get("min_gap_minutes", 20)):
        print("高耗提示      : 计划采样间隔短于高耗判定最小间隔，相邻读数可能无法判定")
    print(f"morning      : {'on' if morning.get('enabled') else 'off'} "
          f"{morning.get('at') or '-'}（前夜 22:00 起，午前补发）")
    print(f"daily        : {'on' if daily.get('enabled') else 'off'} "
          f"{daily.get('at') or '-'}（按自然日去重）")
    print(f"weekly       : {'on' if weekly.get('enabled') else 'off'} "
          f"周{weekday} {weekly.get('at') or '-'}（按 ISO 周去重）")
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
    mail_groups = groups_mod.load_registry(cfg).summary()
    print(f"mail_groups  : 管理员 {len(mail_groups['groups'][groups_mod.GROUP_ADMIN])} 人 / "
          f"普通成员 {len(mail_groups['groups'][groups_mod.GROUP_MEMBER])} 人"
          f"（成员常规订阅：{'、'.join(mail_groups['events'][groups_mod.GROUP_MEMBER]) or '无'}；"
          "四级余额提醒同一轮每档一次）")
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


def process_saved_reading(svc, cfg, policy, reading, notifier):
    """balance 和 watch 共用的已入库读数处理。恢复事件只补未获受理的渠道。"""
    decisions, rate = check_reading(svc, cfg, policy, reading)
    code = reading.room.room_code if reading.room else None
    if code and reading.amount is not None and not any(d.kind == levels_mod.KIND_RECOVERED for d in decisions):
        levels = policy.levels
        valid = (levels.enabled and levels.recovery_enabled and reading.amount >= levels.recovery_threshold
                 and levels.hit(reading.amount) is None)
        event_id = svc.store.recovery_event(
            code, reading.fetched_at, valid=valid,
            retry=levels.ignore_quiet_hours or not policy.in_quiet_hours(reading.fetched_at),
        )
        if event_id:
            decisions.append(AlertDecision(
                "sent", "recovery_retry", amount=reading.amount, level=0, kind=levels_mod.KIND_RECOVERED,
                room_code=code, room_name=reading.room.name or "", at=reading.fetched_at,
                threshold=float(levels.recovery_threshold), alert_id=event_id, email=True,
            ))
    context = None
    fallback = None, None
    try:
        if any(d.kind == KIND_REPEAT and d.notify for d in decisions):
            context = summary_mod.repeat_context(svc.store, reading, unit_price=reading.unit_price, cfg=cfg)
        if any(d.kind == KIND_CRITICAL and d.email for d in decisions):
            forecast = _forecast_for(svc, reading)
            fallback = forecast.time_left
            if context is None:
                context = {"runtime_basis": forecast.as_dict(),
                           "runtime_until": forecast.mail_until(reading.fetched_at, cfg=cfg)}
    except (ArithmeticError, ValueError, sqlite3.Error) as exc:
        logging.warning("告警统计不可用，保留基础提醒 %s", type(exc).__name__)
    days, hours = unify_runtime_caliber(context, fallback)
    receipts = emit_alerts(cfg, decisions, notifier=notifier, reading=reading, rate=rate,
                           days_left=days, hours_left=hours, context=context, store=svc.store)
    return decisions, receipts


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
    process_saved_reading(svc, cfg, policy, reading, svc.notifier)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    report = svc.report(room_code=args.room, days=args.days)
    if args.json:
        print(dump(report))
        return 0

    rate = report["hourly_rate"]
    rate_text = "-"
    if rate.get("rate"):
        basis = "一个扣费周期，采样间隔 " if rate.get("hourly_meter") else ""
        rate_text = (f"{rate['rate']} 元/小时（{basis}{rate['gap_minutes']:.0f} 分钟，"
                     f"{rate['delta']} 元）")
    elif rate.get("status") not in (None, "ok"):
        status = str(rate["status"])
        hint = RATE_STATUS_HINTS.get(status, "")
        rate_text = f"-（{status}：{hint}）" if hint else f"-（{status}）"

    print(f"房间          {((report.get('room') or {}).get('name') or '-')}"
          f"（{((report.get('room') or {}).get('room_code') or '-')}）")
    print(f"当前余额      {money_text(report['balance'])} 元")
    spend = report.get("today_spend")
    if spend is not None:
        print(f"今日已花费    {spend} 元"
              f"（{report['today_kwh']} kWh × {report['unit_price']} 元/kWh）")
    else:
        reason = "平台未返回今日用电量" if report.get("today_kwh") is None else "电价不可用"
        print(f"今日已花费    -（{reason}）")
    print(f"最近一小时    {rate_text}")
    burn = report.get("daily_burn")
    burn_text = money_text(burn) if burn is not None else "-"
    basis = report.get("runtime_basis") or {}
    window_hours = basis.get("window_hours")
    window_text = f"（近 {window_hours} 小时）" if window_hours else ""
    print(f"估算日均消耗  {burn_text} 元/天{window_text}")
    print(f"预计可用      {report.get('runtime_text') or '-'}")
    if basis.get("recharge_hint"):
        print(f"充值参考      {basis['recharge_hint']}")
    if basis.get("note"):
        print(f"估算依据      {basis['note']}")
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
    print(f"{'CREATED':20} {'KIND':18} {'STATUS':10} {'AMOUNT':8} REASON CHANNELS")
    print("-" * 88)
    for row in rows:
        print(
            f"{str(row.get('created_at') or '-'):20} {str(row.get('kind') or '-'):18} "
            f"{str(row.get('status') or '-'):10} {str(row.get('amount') or '-'):8} "
            f"{row.get('reason') or '-'} {svc.store.delivery_states(row['id'])}"
        )
    return 0


def cmd_maintenance(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    result = svc.store.purge(days=args.days)
    print(dump({"db": str(svc.store.path), "days": args.days, "deleted": result}))
    return 0


def _submit_manual(notifier, subject, body, html, **kwargs):
    receipt = _receipt(notifier.send(subject, body, html, **kwargs))
    if receipt.state != "accepted":
        raise NotifyError(f"未获全部收件人受理（{receipt.state}）")


def cmd_notify_test(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    # 通道自检发给全部分组，避免「只配了成员组时无法验证 SMTP」。
    notifier = EmailNotifier(cfg, category=None)
    ready, why = notifier.readiness()
    print(f"通道        : {notifier.mask()}")
    if not ready:
        print(f"未就绪      : {why}")
        return 2
    # 测试邮件是唯一显示完整收发地址的地方，方便确认新增收件人
    print(f"发件账号    : {notifier.username}")
    print(f"收件人      : {', '.join(notifier.recipients)}")
    groups = notifier.registry.summary()["groups"]
    print(f"分组        : 管理员 {len(groups[groups_mod.GROUP_ADMIN])} 人 / "
          f"普通成员 {len(groups[groups_mod.GROUP_MEMBER])} 人")

    if getattr(args, "chart", False):
        return _notify_test_chart(cfg, notifier)

    subject, body, html = render_self_test(
        sender=notifier.username,
        recipients=notifier.recipients,
    )
    try:
        _submit_manual(notifier, subject, body, html)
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
        _submit_manual(notifier, subject, body, html, images=images)
    except NotifyError as exc:
        print(f"发送失败    : {exc}")
        return 1
    print("已发送      : 示例预警邮件（1 级），请检查排版与图表")
    return 0


def cmd_mail_groups(args: argparse.Namespace) -> int:
    """查看 / 分配邮件收件人分组：普通成员收晚报，按档去重收余额预警。"""
    cfg = load_config(args.config)
    section = cfg.get("notify", {}).get("email", {})
    if not isinstance(section.get("groups"), dict) or not section.get("groups"):
        print("未配置 notify.email.groups；请先在 config.yaml 声明 admin / member 两组"
              "（模板见 config.example.yaml）")
        print("提示：未配置分组时 recipients 全部视为管理员，行为与旧版本一致。")
        return 2

    registry = groups_mod.load_registry(cfg)
    if args.action == "list":
        data = registry.summary()
        if args.json:
            print(dump(data))
            return 0
        print(f"分组文件    : {data['file'] or '(未配置)'}")
        for group in groups_mod.GROUPS:
            scopes = data["events"][group]
            events = "全部" if groups_mod.ALL_EVENTS in scopes else ("、".join(scopes) or "无")
            members = ", ".join(data["groups"][group]) or "(空)"
            print(f"{group:7}（{groups_mod.GROUP_LABELS[group]}） 事件={events}")
            print(f"        地址={members}")
        return 0

    address = groups_mod.normalize(args.address)
    if not address:
        print("用法: python cli.py mail-groups assign <邮箱> admin|member")
        print("      python cli.py mail-groups remove <邮箱>")
        return 2

    if args.action == "assign":
        if not args.group:
            print("用法: python cli.py mail-groups assign <邮箱> admin|member")
            return 2
        try:
            previous = registry.assign(address, args.group)
        except ConfigError as exc:
            print(f"分配失败    : {exc}")
            return 2
        path = registry.save()
        label = groups_mod.GROUP_LABELS[args.group]
        moved = f"，原分组 {previous}" if previous and previous != args.group else ""
        print(f"已分配      : {address} -> {args.group}（{label}）{moved}")
        print(f"已保存      : {path}")
        return 0

    if registry.unassign(address):
        path = registry.save()
        print(f"已取消分配  : {address}（回到配置里的默认分组）")
        print(f"已保存      : {path}")
    else:
        print(f"无显式分配  : {address}（当前按配置分组）")
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    svc = DezhiService(cfg)
    last_reading = svc.balance()
    report = summary_mod.build_summary(args.kind, svc.store, last_reading, cfg=cfg)
    if args.json:
        print(dump(report))
        return 0

    if args.kind == "morning":
        balance_chart, charts, chart_error = None, [], None
        subject, body, html = render_morning_summary(report)
    elif args.kind == "daily":
        balance_chart = _mail_balance_chart(cfg, svc.store, last_reading)
        charts, chart_error = _summary_charts(cfg, svc.store, last_reading)
        subject, body, html = render_daily_summary(report, charts=charts, balance_chart=balance_chart)
    else:
        balance_chart = None
        charts, chart_error = _weekly_charts(cfg, report)
        subject, body, html = render_weekly_summary(report, charts=charts)
    print(f"主题        : {subject}")
    print(body)
    if not args.send:
        print("\n（未发送；加 --send 才会投递邮件）")
        return 0

    notifier = svc.notifier_for(args.kind)
    ready, why = notifier.readiness()
    if not ready:
        print(f"未发送      : {why}")
        return 2
    chart_count = len(charts) + int(balance_chart is not None)
    if chart_count:
        print(f"图表        : {chart_count} 张")
    if chart_error:
        print(f"详细图表未生成 : {chart_error}")
    elif not chart_count and args.kind != "morning":
        print("图表        : 历史数据不足，邮件不含趋势图")
    try:
        _submit_manual(notifier, subject, body, html, images=[c.as_tuple() for c in charts])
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
        points = [(row["_ts"].astimezone(tz), row_amount(row)) for row in history if row.get("_ts")]
        points.append((end.astimezone(tz).replace(microsecond=0), reading.amount))
        return build_compact_balance_chart(points, max_gap_minutes=summary_mod.runtime_max_gap_minutes(cfg))
    except Exception as exc:  # noqa: BLE001 - 图表是可选内容
        logging.warning("邮件余额小图未生成（%s）", type(exc).__name__)
        return None


def _weekly_charts(cfg, report):
    settings = ((cfg or {}).get("stats") or {}).get("charts") or {}
    if not settings.get("enabled", True):
        return [], None
    try:
        from dezhi.charts import build_weekly_charts
        return build_weekly_charts(report.get("review") or {}), None
    except Exception as exc:
        logging.warning("周报图表未生成：%s", type(exc).__name__)
        return [], type(exc).__name__


def _summary_charts(cfg: dict[str, Any], store, reading, *, days: int = 7):
    """为日报生成详细趋势 PNG；失败时继续发送汇总。"""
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
    """到点认领构建任务，只有确认未提交或未受理时才允许重试。"""
    now = summary_mod.business_time(cfg, reading.fetched_at)
    due = summary_mod.due_summaries(cfg, now, svc.store)
    if not due:
        return
    for kind in due:
        # 按类别取收件人：晨报/日报/周报各按分组规则投递，互不牵连。
        notifier = svc.notifier_for(kind)
        ready, why = notifier.readiness()
        if not ready:
            logging.warning("汇总未发送（%s）：%s", kind, why)
            continue
        ticket = svc.store.start_summary(*summary_mod._dedup_value(kind, now), now)
        if ticket is None:
            logging.info("汇总本周期已有占位，跳过 kind=%s at=%s", kind, now.isoformat())
            continue
        try:
            report = summary_mod.build_summary(
                kind, svc.store, reading, unit_price=reading.unit_price, now=now, cfg=cfg,
            )
            if kind == "morning":
                charts = []
                subject, body, html = render_morning_summary(report)
            elif kind == "daily":
                balance_chart = _mail_balance_chart(cfg, svc.store, reading)
                charts, _chart_error = _summary_charts(cfg, svc.store, reading)
                subject, body, html = render_daily_summary(report, charts=charts, balance_chart=balance_chart)
            else:
                charts, _chart_error = _weekly_charts(cfg, report)
                subject, body, html = render_weekly_summary(report, charts=charts)
            images = [c.as_tuple() for c in charts]
        except Exception as exc:
            svc.store.advance_summary(ticket, "build_failed", now, type(exc).__name__)
            logging.warning("%s 汇总构建失败，下轮重试 %s", kind, type(exc).__name__)
            continue
        if not svc.store.advance_summary(ticket, "submitting", now):
            continue  # 构建耗时过长，租约已被其他进程接管
        try:
            if isinstance(notifier, EmailNotifier):
                notifier.message_id = ticket[2]
            receipt = _receipt(notifier.send(subject, body, html, images=images))
        except DeliveryUnknown:
            receipt = Delivery("unknown")
        except NotifyError as exc:
            receipt = Delivery("failed", type(exc).__name__)
        except Exception as exc:
            receipt = Delivery("unknown", type(exc).__name__)
        finally:
            if isinstance(notifier, EmailNotifier):
                notifier.message_id = None
        svc.store.advance_summary(ticket, receipt.state, now, receipt.result)
        level = logging.INFO if receipt.state == "accepted" else logging.WARNING
        logging.log(level, "%s 汇总投递状态 %s message_id=%s", kind, receipt.state, ticket[2])


def _last_known_amount(store, room_code: str) -> Decimal | None:
    """库里最后一条读数的余额；查询失败时用它决定下一轮轮询间隔。"""
    if not room_code:
        return None
    try:
        row = store.last(room_code)
        return row_amount(row) if row else None
    except sqlite3.Error:
        return None


def _health_notice(cfg, notifier, text):
    logging.warning("%s", text)
    result = push(cfg, text)
    accepted = result.state == "accepted"
    if notifier.readiness()[0]:
        try:
            receipt = _receipt(notifier.send("【德智用电】采集状态变化", text, None))
            accepted |= receipt.state in ("accepted", "partial")
        except NotifyError:
            logging.error("采集状态邮件未确认")
    return accepted


def cmd_health(args):
    """外部监督进程可独立调用，既不访问网关也不初始化数据库。"""
    cfg = load_config(args.config)
    try:
        store = ReadingStore(cfg["storage"]["sqlite"], readonly=True)
        last = parse_ts(store.meta_get("watch:last_success"))
        period = float(store.meta_get("watch:interval_seconds") or 1800)
        report = store.meta_get("watch:failure") or ""
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"采集健康检查失败 {type(exc).__name__}")
        return 1
    age = (datetime.now().astimezone() - last).total_seconds() if last else None
    print(f"上次采集 {last or '未知'} 连续失败 {report or '0'}")
    return int(age is None or not 0 <= age <= max(60, 2 * period) or bool(report))


def cmd_poll_stats(args):
    cfg = load_config(args.config)
    now = parse_ts(args.at) if args.at else datetime.now().astimezone()
    if now is None:
        raise ConfigError("请提供 ISO 格式的统计截止时间")
    try:
        store = ReadingStore(cfg["storage"]["sqlite"], readonly=True)
        stats = poll_stats(store, cfg["room"]["code"], summary_mod.business_time(cfg, now))
    except (OSError, sqlite3.Error) as exc:
        print(f"查询采集统计失败 {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(stats, ensure_ascii=False) if args.json else format_poll_stats(stats))
    return 0


def _sleep_seconds(cfg, started, elapsed, interval, floor, *, fixed=False, recheck=False):
    wake = summary_mod.next_summary_wake(cfg, started)
    remaining = interval - elapsed
    if hourly_meter(cfg) and not fixed:
        local = summary_mod.business_time(cfg, started)
        target = local.replace(minute=POLL_MINUTE, second=0, microsecond=0)
        if target <= local:
            target += timedelta(hours=1)
        if recheck and POLL_MINUTE <= local.minute < RETRY_MINUTE:
            target = local.replace(minute=RETRY_MINUTE, second=0, microsecond=0)
        remaining = min(remaining, (target - local).total_seconds() - elapsed)
    if wake:
        remaining = min(remaining, (wake - started).total_seconds() - elapsed)
    return max(0.0, remaining, floor - elapsed)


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

    startup_failures = 0
    startup_notified = False
    while True:
        try:
            svc = DezhiService(cfg)
            break
        except (sqlite3.Error, OSError) as exc:
            startup_failures += 1
            name = getattr(exc, "sqlite_errorname", type(exc).__name__)
            logging.error("采集存储暂不可用 %s", name)
            if startup_failures >= 2 and not startup_notified:
                startup_notified = _health_notice(cfg, EmailNotifier(cfg), f"采集初始化连续失败，错误 {name}")
            time.sleep(30)
    policy = AlertPolicy(cfg, svc.store)
    notifier = svc.notifier
    watch_cfg = cfg.get("watch", {}) or {}
    aligned = hourly_meter(cfg) and args.interval is None
    normal = args.interval if args.interval is not None else int(
        float(watch_cfg.get("interval_minutes", 30) or 30) * 60
    )
    if aligned:
        normal = 3600
    # 频率下限已取消：默认 0 = 不限制，日请求次数不受任何上限约束。
    # 需要自我保护时在配置里设 watch.min_interval_seconds（如 300 / 1800）即可恢复下限。
    floor = int(float(watch_cfg.get("min_interval_seconds", 0) or 0))
    floor = max(0, floor)
    normal = max(floor, int(normal))
    repeat = cfg["alert"].get("repeat", {}) or {}
    levels = policy.levels
    low_threshold = levels.threshold_of(1) if levels.enabled else Decimal(str(repeat.get("threshold", 3.0)))
    # 小时表的所有余额档使用同一周期，旧配置残留的加速间隔也不再生效。
    low = urgent = blackout = normal
    if not hourly_meter(cfg):
        low = args.low_interval if args.low_interval is not None else int(
            float(watch_cfg.get("low_interval_minutes", 30) or 30) * 60
        )
        low = max(floor, min(low, normal))
        urgent = blackout = low
        if levels.enabled:
            urgent = max(floor, min(low, int(float(watch_cfg.get("urgent_interval_minutes", 20)) * 60)))
            blackout = max(floor, min(urgent, int(float(watch_cfg.get("blackout_interval_minutes", 10)) * 60)))
    room_code = args.room or cfg["room"].get("code") or ""
    print(
        f"开始监控 room={room_code or '-'} interval={normal}s low={low}s "
        f"floor={'none' if floor <= 0 else str(floor) + 's'} "
        f"warn={policy.threshold} mail={policy.mail_threshold} "
        f"spike={policy.spike_threshold}/h "
        + (
            f"levels=on(≤{levels.threshold_of(1)}/{levels.threshold_of(2)}/"
            f"{levels.threshold_of(3)}/{levels.threshold_of(4)}) "
            f"urgent={urgent}s blackout={blackout}s "
            f"low_repeat={levels.low_repeat_interval_minutes:g}min "
            f"urgent_repeat={levels.urgent_repeat_interval_minutes:g}min "
            if levels.enabled else
            f"repeat={low_threshold:.2f}元/同余额不重复发邮件 "
        )
        + f"quiet={cfg['alert'].get('quiet_hours') or 'off'} db={svc.store.path}"
    )
    ready, why = notifier.readiness()
    print(f"邮件通道：{'就绪' if ready else '未就绪 - ' + why}  {notifier.mask()}")
    failed = startup_failures
    notified = startup_notified
    cached_amount = _last_known_amount(svc.store, room_code) if aligned else None
    while True:
        reading = None
        previous_amount = cached_amount
        started = datetime.now().astimezone()
        tick = time.monotonic()
        error = None
        try:
            reading = svc.balance(room_code=args.room)
            cached_amount = reading.amount
            print(f"[{reading.fetched_at:%H:%M:%S}] {money_text(reading.amount)} {reading.unit} "
                  f"status={reading.status} via {reading.endpoint}")
            process_saved_reading(svc, cfg, policy, reading, notifier)
            clear_auth_failure_flag(svc.store)
            _maybe_summaries(svc, cfg, reading)
        except AuthError as exc:
            error = "AuthError"
            print("token 失效")
            try:
                print(notify_auth_failure(svc, cfg, notifier, exc))
            except sqlite3.Error:
                logging.warning("无法记录鉴权提醒状态")
        except sqlite3.Error as exc:
            error = getattr(exc, "sqlite_errorname", type(exc).__name__)
            logging.error("数据库故障 %s，%s，本轮不重放", error,
                          "读数已保存，后续处理未完成" if reading else "未确认读数持久化")
        except (DezhiError, ArithmeticError) as exc:
            error = type(exc).__name__
            logging.warning("查询或处理失败 %s", error)
        except KeyboardInterrupt:
            print("停止")
            return 0

        if error:
            failed += 1
            if error != "AuthError" and not notified and (failed >= 2 or error in {"SQLITE_FULL", "SQLITE_CORRUPT", "SQLITE_NOTADB"}):
                notified = _health_notice(cfg, notifier, f"监控连续失败 {failed} 轮，最近错误 {error}，请核对最后采样时间")
        else:
            if notified:
                _health_notice(cfg, notifier, "电费监控已恢复采集")
            failed, notified = 0, False
        if cached_amount is None and not (error or "").startswith("SQLITE_"):
            cached_amount = _last_known_amount(svc.store, room_code)
        interval = normal
        if not hourly_meter(cfg) and cached_amount is not None and cached_amount <= low_threshold:
            interval = low
            if levels.enabled and cached_amount < levels.threshold_of(3):
                interval = blackout
            elif levels.enabled and cached_amount <= levels.threshold_of(2):
                interval = urgent
        if not (error or "").startswith("SQLITE_"):
            try:
                if reading:
                    svc.store.meta_set("watch:last_success", reading.fetched_at.isoformat())
                svc.store.meta_set("watch:interval_seconds", interval)
                svc.store.meta_set("watch:hourly_meter", int(hourly_meter(cfg)))
                svc.store.meta_set("watch:failure", f"{failed} {error}" if error else None)
            except sqlite3.Error:
                logging.warning("无法更新采集健康状态")
        recheck = reading is not None and previous_amount is not None and reading.amount == previous_amount
        if aligned:
            local = summary_mod.business_time(cfg, started)
            try:
                event, recheck = record_poll(svc.store, room_code, local, previous_amount,
                                             reading.amount if reading else None)
                stats = poll_stats(svc.store, room_code, local)
                print(f"采集统计 {local:%Y-%m-%d %H:%M:%S} {event} | {format_poll_stats(stats)}")
            except sqlite3.Error as exc:
                # 统计故障不重放业务请求，保留本轮金额比较和原调度。
                logging.warning("无法记录采集统计 %s", type(exc).__name__)
        delay = _sleep_seconds(cfg, started, time.monotonic() - tick, interval, floor,
                               fixed=args.interval is not None, recheck=recheck)
        if error in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
            delay += random.uniform(0.1, 0.5)
        if aligned:
            target = summary_mod.business_time(cfg, started + timedelta(seconds=time.monotonic() - tick + delay))
            print(f"下次采集 {target:%Y-%m-%d %H:%M:%S}（每小时 :{POLL_MINUTE} 对齐）")
        time.sleep(delay)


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
    sp.add_argument("--kind", choices=["balance_low", KIND_CRITICAL, KIND_REPEAT, KIND_SPIKE,
                                       levels_mod.KIND_RECOVERED, *(s.kind for s in levels_mod.LEVEL_SPECS)])
    sp.set_defaults(func=cmd_alerts)

    sp = sub.add_parser("summary", help="生成或发送晨报 / 日报 / 周报")
    sp.add_argument("kind", choices=["morning", "daily", "weekly"])
    output = sp.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="输出原始 JSON")
    output.add_argument("--send", action="store_true", help="实际发送邮件")
    sp.set_defaults(func=cmd_summary)

    sp = sub.add_parser("mail-groups", help="查看或分配邮件收件人分组")
    sp.add_argument("action", choices=["list", "assign", "remove"])
    sp.add_argument("address", nargs="?", help="邮箱地址（assign / remove 必填）")
    sp.add_argument("group", nargs="?", choices=list(groups_mod.GROUPS),
                    help="目标分组（assign 必填）")
    sp.add_argument("--json", action="store_true", help="list 输出 JSON")
    sp.set_defaults(func=cmd_mail_groups)

    sp = sub.add_parser("health", help="只读检查采集心跳与最近故障")
    sp.set_defaults(func=cmd_health)

    sp = sub.add_parser("poll-stats", help="只读查看小时表最近 24 小时主查与补查统计")
    sp.add_argument("--at", help="统计截止时间，ISO 格式，缺省为现在")
    sp.add_argument("--json", action="store_true", help="输出统计和每小时查询结果")
    sp.set_defaults(func=cmd_poll_stats)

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
                    help="指定固定间隔（秒）覆盖整点对齐调度；缺省按 watch 配置")
    sp.add_argument("--low-interval", dest="low_interval", type=int, default=None,
                    help="仅非小时表使用的低余额轮询间隔（秒），缺省读 watch.low_interval_minutes")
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
            "%s；token 已失效，请获取新 token 后更新 DEZHI_TOKEN",
            exc,
        )
        return 1
    except DezhiError as exc:
        logging.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
