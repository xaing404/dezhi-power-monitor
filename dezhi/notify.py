"""通知渠道：本期落地 QQ 邮箱（SMTP），保留 webhook 扩展位。

设计取舍：
    * 只用标准库（smtplib + email），不引入新依赖；
    * 465 走 SMTPS；587 需显式配置 use_ssl=False 走 STARTTLS（QQ 邮箱两者都支持）；
    * 认证失败单独报错，提示「授权码 ≠ 登录密码」——这是最常见的坑；
    * 邮件内容同时给纯文本与简单 HTML，QQ 邮箱两个版本都能正常显示。
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import Any

from .errors import NotifyError
from .summary import format_runtime

log = logging.getLogger("dezhi.notify")


def _mask_email(address: str) -> str:
    """日志脱敏：只保留本地部分前 4 位，如 12345678@qq.com -> 1234***@qq.com。"""
    text = (address or "").strip()
    if not text:
        return "<未配置>"
    if "@" not in text:
        return f"{text[:2]}***" if len(text) > 2 else "***"
    local, domain = text.rsplit("@", 1)
    if not local:
        masked = "***"
    elif len(local) <= 2:
        masked = f"{local[:1]}***"
    else:
        masked = f"{local[:4]}***"
    return f"{masked}@{domain}"


class EmailNotifier:
    def __init__(self, cfg: dict[str, Any]):
        section = (cfg or {}).get("notify", {}).get("email", {})
        self.cfg = section
        self.enabled = bool(section.get("enabled", False))
        self.host = str(section.get("smtp_host") or "smtp.qq.com")
        self.port = int(section.get("smtp_port") or 465)
        self.use_ssl = bool(section.get("use_ssl", True))
        self.username = str(section.get("username") or "").strip()
        self.auth_code = str(section.get("auth_code") or "").strip()
        self.sender = str(section.get("sender") or self.username).strip()
        self.recipients = [x for x in (section.get("recipients") or []) if x]
        self.prefix = str(section.get("subject_prefix") or "")
        self.timeout = float(section.get("timeout") or 15)

    # ------------------------------------------------------------------ 校验
    def readiness(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "notify.email.enabled = false"
        if not self.username:
            return False, "缺少发件账号（DEZHI_SMTP_USER）"
        if not self.auth_code:
            return False, "缺少授权码（DEZHI_SMTP_AUTH_CODE，不是登录密码）"
        if not self.recipients:
            return False, "缺少收件人（DEZHI_MAIL_TO）"
        return True, "ok"

    def mask(self) -> str:
        """日志里用的脱敏描述：不打印授权码，也不打印完整邮箱地址。"""
        to = ", ".join(_mask_email(x) for x in self.recipients) or "<未配置>"
        sender = _mask_email(self.username) if self.username else "<未配置>"
        return f"{sender} -> {to} via {self.host}:{self.port}"

    # ------------------------------------------------------------------ 发送
    def send(self, subject: str, body: str, html: str | None = None) -> None:
        ok, why = self.readiness()
        if not ok:
            raise NotifyError(f"邮件未配置：{why}")

        message = EmailMessage()
        message["Subject"] = f"{self.prefix} {subject}".strip()
        message["From"] = formataddr(("德智用电", self.sender))
        message["To"] = ", ".join(self.recipients)
        message["Date"] = formatdate(localtime=True)
        message.set_content(body, charset="utf-8")
        if html:
            message.add_alternative(html, subtype="html", charset="utf-8")

        context = ssl.create_default_context()
        try:
            if self.use_ssl:
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    self.host, self.port, timeout=self.timeout, context=context
                )
            else:
                server = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
                server.starttls(context=context)
            with server:
                server.login(self.username, self.auth_code)
                server.send_message(message)
        except smtplib.SMTPAuthenticationError as exc:
            raise NotifyError(
                f"SMTP 认证失败（{self.host}:{self.port}）：QQ 邮箱要用「授权码」而不是登录密码；{exc}"
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise NotifyError(
                f"SMTP 发送失败（{self.host}:{self.port}）：{type(exc).__name__}: {exc}"
            ) from exc
        log.info("邮件已发送 %s", self.mask())


# ---------------------------------------------------------------------- 渲染
def _html(title: str, rows: list[tuple[str, str]], footer: str = "") -> str:
    body = "".join(
        f'<tr><td style="padding:6px 12px;color:#666">{k}</td>'
        f'<td style="padding:6px 12px;font-weight:600">{v}</td></tr>'
        for k, v in rows
    )
    return (
        '<div style="font-family:-apple-system,Segoe UI,Microsoft YaHei,sans-serif;'
        'max-width:520px;margin:0 auto">'
        f'<h2 style="font-size:18px;margin:0 0 12px">{title}</h2>'
        f'<table style="border-collapse:collapse;width:100%;background:#fafafa;'
        f'border:1px solid #eee;border-radius:6px">{body}</table>'
        f'<p style="color:#999;font-size:12px;margin-top:12px">{footer}</p></div>'
    )


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "-"
    return f"{value}{suffix}"


def render_alert(
    reading,
    cfg: dict[str, Any],
    *,
    level: str,
    rate=None,
    days_left: float | None = None,
    hours_left: float | None = None,
) -> tuple[str, str, str]:
    """余额告警邮件。level: warn（10 元线，仅日志时也用得上）/ critical（5 元线）。"""
    threshold = float(
        cfg["alert"].get("mail_threshold" if level == "critical" else "threshold", 0)
    )
    room_name = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    amount = f"{reading.amount:.2f}" if reading.amount is not None else "-"
    title = f"{room_name} 余额不足 {threshold:.2f} 元"
    subject = f"{title}（当前 {amount} 元）"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("当前余额", f"{amount} 元"),
        ("告警阈值", f"{threshold:.2f} 元"),
    ]
    if reading.today_spend is not None:
        rows.append((
            "今日已花费",
            f"{reading.today_spend} 元（{reading.today_kwh} kWh × {reading.unit_price} 元/kWh）",
        ))
    if rate is not None and getattr(rate, "rate", None) is not None:
        rows.append(("最近一小时", f"{rate.rate} 元/小时"))
    if days_left is not None or hours_left is not None:
        rows.append(("预计可用", format_runtime(reading.amount, days_left, hours_left)))
    rows.append(("时间", reading.fetched_at.strftime("%Y-%m-%d %H:%M:%S")))

    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += "\n\n请及时充值，避免停电。"
    return subject, body, _html(title, rows, "由德智用电余额监控自动发送")


def render_spike(reading, cfg: dict[str, Any], rate) -> tuple[str, str, str]:
    """短时高耗告警邮件。"""
    spike = cfg["alert"].get("spike", {})
    threshold = float(spike.get("threshold", 4.0))
    room_name = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    title = f"{room_name} 短时用电异常"
    subject = f"{title}：最近 {rate.gap_minutes:.0f} 分钟约 {rate.rate} 元/小时"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("当前余额", f"{reading.amount:.2f} 元" if reading.amount is not None else "-"),
        ("最近一小时", f"{rate.rate} 元/小时"),
        ("告警阈值", f"{threshold:.2f} 元/小时"),
        ("窗口花费", f"{rate.delta} 元 / {rate.gap_minutes:.0f} 分钟"),
    ]
    if rate.prev_at:
        rows.append(("对比区间", f"{rate.prev_at:%H:%M} → {rate.at:%H:%M}"))
    rows.append(("时间", reading.fetched_at.strftime("%Y-%m-%d %H:%M:%S")))

    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += "\n\n短时间内用电明显偏高，请检查是否有大功率电器长时间运行。"
    return subject, body, _html(title, rows, "由德智用电余额监控自动发送")


def render_auth_failure(
    exc: Any,
    cfg: dict[str, Any],
    *,
    when: datetime | None = None,
) -> tuple[str, str, str]:
    """Token 失效通知：登录态 103 时监控已无法查询，需要人工重新抓包。"""
    room = (cfg or {}).get("room", {}) or {}
    gateway = (cfg or {}).get("gateway", {}) or {}
    room_name = room.get("name") or "房间"
    code = room.get("code") or "-"
    stamp = (when or datetime.now().astimezone()).strftime("%Y-%m-%d %H:%M:%S")
    title = "Token 已失效，余额监控暂停"
    subject = f"{title}（{room_name}）"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("网关", gateway.get("base_url") or "-"),
        ("错误", str(exc)),
        ("发生时间", stamp),
    ]
    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += (
        "\n\n处理步骤：\n"
        "1. 电脑版微信打开小程序，首页下拉刷新，重新抓包：\n"
        "   python recon/pc_capture.py --save-token\n"
        "2. Docker 部署时用新 token 重建容器：\n"
        "   docker rm -f dezhi-electricity\n"
        "   docker run -d --name dezhi-electricity --restart unless-stopped \\\n"
        "     -e TZ=Asia/Shanghai -e DEZHI_TOKEN=\"<新 token>\" \\\n"
        "     -v dezhi-state:/app/.state <镜像>\n"
        "3. token 更新后监控自动恢复，无需修改其他配置。\n"
        "\n在恢复之前，余额告警、日报、周报都不会触发。"
    )
    return subject, body, _html(title, rows, "由德智用电余额监控自动发送")


def _usage_text(usage: dict[str, Any] | None) -> str:
    if not usage or usage.get("spend_text") is None:
        coverage = float((usage or {}).get("coverage_hours") or 0)
        return f"数据不足（实际覆盖 {coverage:.1f} 小时）"
    text = f"{usage['spend_text']} 元"
    if usage.get("kwh_text") is not None:
        text += f" / {usage['kwh_text']} kWh"
    if not usage.get("sufficient"):
        text += f"（数据不足，实际覆盖 {float(usage.get('coverage_hours') or 0):.1f} 小时）"
    return text


def _delta_text(delta_text: Any, pct: Any) -> str:
    if delta_text is None:
        return "数据不足，暂不比较"
    if pct is None:
        return f"{delta_text} 元"
    return f"{delta_text} 元（{float(pct):+.1f}%）"


def render_repeat(
    reading,
    cfg: dict[str, Any],
    *,
    usage: dict[str, Any] | None = None,
    avg7: dict[str, Any] | None = None,
    days_left: float | None = None,
    hours_left: float | None = None,
) -> tuple[str, str, str]:
    """低余额高频提醒邮件（≤3 元，每 30 分钟）。"""
    repeat = cfg.get("alert", {}).get("repeat", {}) or {}
    threshold = float(repeat.get("threshold", 3.0))
    interval = float(repeat.get("interval_minutes", 30) or 30)
    room_name = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    amount = f"{reading.amount:.2f}" if reading.amount is not None else "-"
    title = f"{room_name} 余额 {amount} 元（低于 {threshold:.2f} 元）"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("当前余额", f"{amount} 元"),
        ("触发阈值", f"{threshold:.2f} 元"),
        ("最近 60 分钟", _usage_text(usage)),
    ]
    if avg7 and avg7.get("avg7_text") is not None:
        text = f"{avg7['avg7_text']} 元/天"
        if avg7.get("avg7_kwh_text") is not None:
            text += f"（{avg7['avg7_kwh_text']} kWh/天）"
        rows.append(("近 7 天日均", text))
    if days_left is not None or hours_left is not None:
        rows.append(("预计可用", format_runtime(reading.amount, days_left, hours_left)))
    rows.append(("提醒频率", f"每 {interval:.0f} 分钟"))
    rows.append(("时间", reading.fetched_at.strftime("%Y-%m-%d %H:%M:%S")))

    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += "\n\n余额已低于阈值，请尽快充值，避免停电。"
    return title, body, _html(title, rows, "由德智用电余额监控自动发送")


def render_daily_summary(report: dict[str, Any]) -> tuple[str, str, str]:
    """每日 22:00 汇总。"""
    room = report.get("room") or {}
    title = f"{room.get('name') or '房间'} 用电日报（最近 24 小时）"
    rows: list[tuple[str, str]] = [
        ("房间", f"{room.get('name') or '房间'}（{room.get('room_code') or '-'}）"),
        ("当前余额", f"{report.get('balance_text') or '-'} 元"),
        ("最近 24 小时", _usage_text(report.get("usage"))),
        ("前 24 小时", _usage_text(report.get("prev_usage"))),
        ("较前 24 小时", _delta_text(report.get("delta_prev_text"),
                                      report.get("delta_prev_pct"))),
        ("预计可用", report.get("runtime_text") or "-"),
        ("统计时间", report.get("at") or "-"),
    ]
    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += "\n\n统计口径：本地读数相邻下降额累加，充值区间会被低估；覆盖不足时标注数据不足。"
    return title, body, _html(title, rows, "由德智用电余额监控自动发送")


def render_weekly_summary(report: dict[str, Any]) -> tuple[str, str, str]:
    """每周日 22:00 用电周报。"""
    room = report.get("room") or {}
    period = report.get("period") or {}
    title = (
        f"{room.get('name') or '房间'} 用电周报"
        f"（{period.get('start') or '-'} ~ {period.get('end') or '-'}）"
    )
    rows: list[tuple[str, str]] = [
        ("房间", f"{room.get('name') or '房间'}（{room.get('room_code') or '-'}）"),
        ("统计区间", f"{period.get('start') or '-'} ~ {period.get('end') or '-'}"),
        ("最近 7 天", _usage_text(report.get("usage"))),
        ("前 7 天", _usage_text(report.get("prev_usage"))),
        ("环比", _delta_text(report.get("delta_text"), report.get("delta_pct"))),
        ("每日平均", _daily_avg_text(report, "daily_avg")),
        ("当前余额", f"{report.get('balance_text') or '-'} 元"),
        ("预计可用", report.get("runtime_text") or "-"),
        ("统计时间", report.get("at") or "-"),
    ]
    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += "\n\n统计口径：滚动 7 天 vs 前 7 天，数据来自本地读数。"
    return title, body, _html(title, rows, "由德智用电余额监控自动发送")


def _daily_avg_text(report: dict[str, Any], key: str) -> str:
    amount = report.get(f"{key}_text")
    if amount is None:
        return "-"
    text = f"{amount} 元/天"
    kwh = report.get(f"{key}_kwh_text")
    if kwh is not None:
        text += f"（{kwh} kWh/天）"
    return text


def render_report(report: dict[str, Any], trend_text: str) -> tuple[str, str, str]:
    room = report.get("room") or {}
    title = f"{room.get('name') or '房间'} 用电日报"
    burn = report.get("daily_burn")
    burn_text = f"{float(burn):.2f} 元/天" if burn not in (None, "") else "-"
    rows: list[tuple[str, str]] = [
        ("当前余额", _fmt(report.get("balance"), " 元")),
        ("今日已花费", _fmt(report.get("today_spend"), " 元")),
        ("最近一小时", _fmt((report.get("hourly_rate") or {}).get("rate"), " 元/小时")),
        ("日均消耗", burn_text),
        ("预计可用", report.get("runtime_text") or "-"),
        ("统计时间", _fmt(report.get("at"))),
    ]
    body = "\n".join(f"{k}：{v}" for k, v in rows)
    body += "\n\n近 " + str(report.get("window_days", 7)) + " 天趋势：\n" + trend_text
    return title, body, _html(title, rows, "由德智用电余额监控自动发送")
