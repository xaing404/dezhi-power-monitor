"""邮件通知测试（v1.1.0 AC-2 / AC-10）。

SMTP 全部用假服务器替换，不产生真实网络请求：
    * 465 走 SMTPS（SMTP_SSL）
    * 587 走 STARTTLS（SMTP + starttls）
    * 授权码错误单独提示「授权码 ≠ 登录密码」
    * 缺收件人时拒绝发送
    * 中文主题 / 正文按 UTF-8 编码，QQ 邮箱可正常显示
"""

from __future__ import annotations

import smtplib
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.errors import NotifyError
from dezhi.models import BalanceReading, Room
from dezhi.notify import EmailNotifier, _mask_email, render_alert, render_spike
from dezhi.stats import HourlyRate

LOCAL = timezone(timedelta(hours=8))
AT = datetime(2026, 12, 8, 10, 0, tzinfo=LOCAL)


def email_cfg(**overrides) -> dict:
    section = {
        "enabled": True,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "use_ssl": True,
        "username": "sender@qq.com",
        "auth_code": "abcd1234",
        "sender": "",
        "recipients": ["me@qq.com"],
        "subject_prefix": "[德智用电]",
        "timeout": 3,
    }
    section.update(overrides)
    return {"notify": {"email": section}}


def reading(amount="7.53") -> BalanceReading:
    return BalanceReading(
        amount=Decimal(amount),
        room=Room(room_code="TEST000000001", name="1-101"),
        fetched_at=AT,
        today_kwh=Decimal("3.86"),
        unit_price=Decimal("0.55"),
    )


class FakeServer:
    """同时冒充 SMTP 与 SMTP_SSL，记录调用顺序。"""

    instances: list["FakeServer"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.logged_in: tuple[str, str] | None = None
        self.message = None
        self.starttls_called = False
        FakeServer.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def login(self, username: str, auth_code: str) -> None:
        self.logged_in = (username, auth_code)

    def starttls(self, context=None) -> None:
        self.starttls_called = True
        self.context = context

    def send_message(self, message) -> None:
        self.message = message


class AuthFailServer(FakeServer):
    def login(self, username: str, auth_code: str) -> None:
        raise smtplib.SMTPAuthenticationError(535, b"authentication failed")


class ConnectFailServer(FakeServer):
    def __init__(self, host, port, timeout=None, context=None):
        raise OSError("connection refused")


@pytest.fixture(autouse=True)
def reset_fake_servers():
    FakeServer.instances.clear()
    yield
    FakeServer.instances.clear()


# ------------------------------------------------------------------ 就绪度
def test_readiness_not_enabled():
    ready, why = EmailNotifier(email_cfg(enabled=False)).readiness()
    assert ready is False
    assert "enabled" in why


def test_readiness_missing_credentials():
    ready, why = EmailNotifier(email_cfg(username="", auth_code="")).readiness()
    assert ready is False
    assert "DEZHI_SMTP_USER" in why

    ready, why = EmailNotifier(email_cfg(auth_code="")).readiness()
    assert ready is False
    assert "DEZHI_SMTP_AUTH_CODE" in why


def test_readiness_missing_recipients():
    ready, why = EmailNotifier(email_cfg(recipients=[])).readiness()
    assert ready is False
    assert "DEZHI_MAIL_TO" in why


def test_readiness_ok_and_mask_hides_auth_code():
    notifier = EmailNotifier(email_cfg())
    assert notifier.readiness() == (True, "ok")
    mask = notifier.mask()
    assert "sender@qq.com" not in mask, "日志里不能出现完整发件地址"
    assert "me@qq.com" not in mask, "日志里不能出现完整收件地址"
    assert "send***@qq.com" in mask
    assert "m***@qq.com" in mask
    assert "abcd1234" not in mask, "授权码不能出现在日志脱敏文本里"

    assert _mask_email("12345678@qq.com") == "1234***@qq.com"
    assert _mask_email("a@qq.com") == "a***@qq.com"
    assert _mask_email("not-an-email") == "no***"
    assert _mask_email("") == "<未配置>"


# ------------------------------------------------------------- 465 / 587
def test_send_465_uses_smtp_ssl(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeServer)

    notifier = EmailNotifier(email_cfg())
    notifier.send("余额告警", "当前余额 7.53 元", "<p>当前余额 7.53 元</p>")

    assert len(FakeServer.instances) == 1
    server = FakeServer.instances[0]
    assert (server.host, server.port) == ("smtp.qq.com", 465)
    assert server.starttls_called is False, "465 不应再走 STARTTLS"
    assert server.logged_in == ("sender@qq.com", "abcd1234")
    assert server.message is not None
    assert server.message["To"] == "me@qq.com"
    assert str(server.message["Subject"]).startswith("[德智用电] 余额告警")


def test_send_587_uses_starttls(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeServer)

    notifier = EmailNotifier(email_cfg(smtp_port=587, use_ssl=False))
    notifier.send("余额告警", "当前余额 7.53 元")

    server = FakeServer.instances[0]
    assert (server.host, server.port) == ("smtp.qq.com", 587)
    assert server.starttls_called is True, "587 必须先 STARTTLS 再登录"
    assert server.context is not None
    assert server.logged_in == ("sender@qq.com", "abcd1234")


def test_send_auth_error_mentions_auth_code(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", AuthFailServer)

    with pytest.raises(NotifyError) as excinfo:
        EmailNotifier(email_cfg()).send("测试", "正文")

    message = str(excinfo.value)
    assert "授权码" in message
    assert "smtp.qq.com:465" in message


def test_send_transport_error_wrapped(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", ConnectFailServer)

    with pytest.raises(NotifyError) as excinfo:
        EmailNotifier(email_cfg()).send("测试", "正文")

    assert "SMTP 发送失败" in str(excinfo.value)
    assert "OSError" in str(excinfo.value)


def test_send_refuses_when_not_ready(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeServer)

    with pytest.raises(NotifyError) as excinfo:
        EmailNotifier(email_cfg(enabled=False)).send("测试", "正文")

    assert "邮件未配置" in str(excinfo.value)
    assert FakeServer.instances == [], "未就绪时不应建立 SMTP 连接"


# --------------------------------------------------------------- 中文编码
def test_chinese_subject_and_body_roundtrip(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeServer)

    subject = "1-101 余额不足 5.00 元"
    body = "当前余额：7.53 元\n请及时充值，避免停电。"
    html = "<p>当前余额：<b>7.53</b> 元</p>"
    EmailNotifier(email_cfg()).send(subject, body, html)

    message = FakeServer.instances[0].message
    assert subject in str(message["Subject"]), "中文主题应可解码"
    plain = message.get_body(preferencelist=("plain",)).get_content()
    assert "请及时充值" in plain
    html_body = message.get_body(preferencelist=("html",)).get_content()
    assert "7.53" in html_body


# ------------------------------------------------------------------- 渲染
def test_render_alert_contains_balance_metrics():
    cfg = {
        "alert": {"threshold": 10.0, "mail_threshold": 5.0},
    }
    rate = HourlyRate(Decimal("0.50"), Decimal("0.50"), 60.0, "ok", AT, AT)
    subject, body, html = render_alert(
        reading(), cfg, level="critical", rate=rate, days_left=3.2, hours_left=76.8
    )

    assert "1-101" in subject
    # 标题只放「哪个房间 + 多少钱」：阈值属于正文，塞进标题只会让收件箱更难扫
    assert "余额 7.53 元" in subject
    assert "今日已花费" in body
    assert "最近一小时" in body
    assert "76.8 小时（3.2 天）" in body
    assert "<html" not in html and "<table" in html


def test_render_spike_contains_rate_and_window():
    cfg = {"alert": {"spike": {"threshold": 4.0}}}
    rate = HourlyRate(
        Decimal("4.50"), Decimal("4.50"), 60.0, "ok",
        AT - timedelta(hours=1), AT,
    )
    subject, body, _ = render_spike(reading(), cfg, rate)

    assert "短时异常高耗" in subject
    assert "4.50 元/小时" in subject
    assert "窗口花费" in body
    assert "4.50 元" in body
    assert "近 7 天平均" not in body  # 未给基线时不编造「平时水平」


# ------------------------------------------------------------------ docs/14 P1-3
def test_repeat_email_single_caliber(tmp_path):
    """P1-3：同一封邮件里两个数字对不上。

    真实日均 4.00 元/天、余额 20 元、126h 覆盖：
    修复前：邮件的「近 7 天日均」走 ÷固定7（3.00），而 5 元告警邮件的「预计可用」
            走 daily_burn（口径 A）→ 同一轮两套口径，读者反推 20÷3.00×24=160 小时
            与邮件显示的 120 小时差 40 小时。
    修复后：日均按实际覆盖天数（4.00），且同一轮告警邮件的「预计可用」与
            repeat_context 同源；日均 × 预计可用天数 == 余额（误差 ≤ 10%）。
    """
    from cli import unify_runtime_caliber
    from dezhi import summary as summary_mod
    from dezhi.notify import render_repeat
    from dezhi.store import ReadingStore

    code = "CALIBER00001"
    now = datetime(2026, 12, 8, 22, 0, tzinfo=LOCAL)
    store = ReadingStore(tmp_path / "caliber.db")

    def _save(amount, when):
        store.save(BalanceReading(
            amount=Decimal(str(amount)),
            unit="CNY",
            room=Room(room_code=code, name="1-101"),
            fetched_at=when,
        ))

    # 126h 覆盖、spend = 21.00 → 真实日均 4.00 元/天
    for step in range(43):
        _save(Decimal("41.00") - Decimal("0.50") * step, now - timedelta(hours=126 - 3 * step))

    reading = BalanceReading(
        amount=Decimal("20.00"),
        unit="CNY",
        room=Room(room_code=code, name="1-101"),
        fetched_at=now,
    )
    cfg = {"stats": {"timezone": "Asia/Shanghai", "runtime": {"mode": "shadow"}},
           "alert": {"repeat": {"threshold": 3.0, "interval_minutes": 30}}}
    context = summary_mod.repeat_context(store, reading, now=now, cfg=cfg)

    avg7 = float(context["avg7"]["avg7"])
    assert avg7 == pytest.approx(4.00, abs=0.05)          # 修复前 3.00
    assert context["days_left"] is not None
    # 邮件自洽：日均 × 天数 == 余额（误差 ≤ 10%）
    assert avg7 * context["days_left"] == pytest.approx(20.0, rel=0.10)

    # 同一轮告警邮件必须与 repeat_context 同源，不能再走 daily_burn（口径 A）
    fallback = (4.0, 96.0)
    assert unify_runtime_caliber(context, fallback) == (
        context["days_left"], context["hours_left"],
    )
    # context 给不出数时保留旧口径，不得让邮件完全没有「预计可用」
    assert unify_runtime_caliber(None, fallback) == fallback
    assert unify_runtime_caliber({"days_left": None, "hours_left": None}, fallback) == fallback

    _subject, body, _html = render_repeat(reading, cfg, **context)
    assert f"{context['hours_left']:.1f} 小时" in body
