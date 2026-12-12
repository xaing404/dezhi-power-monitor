"""四级预警邮件模板与 CID 内嵌：排版字段、纯文本兜底、MIME 结构。"""

from __future__ import annotations

import smtplib
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.alert import AlertDecision
from dezhi.charts import ChartImage
from dezhi.levels import KIND_RECOVERED, LEVEL_BY_NUMBER
from dezhi.models import BalanceReading, Room
from dezhi.notify import EmailNotifier, render_level_alert

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 9, 14, 48, 28, tzinfo=LOCAL)
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def reading(amount: str = "1.76") -> BalanceReading:
    return BalanceReading(
        amount=Decimal(amount),
        room=Room(room_code=CODE, name="1-101", device_id="METER-1"),
        fetched_at=NOW,
        unit_price=Decimal("0.55"),
    )


def decision(level: int = 1) -> AlertDecision:
    spec = LEVEL_BY_NUMBER[level]
    return AlertDecision(
        status="sent", reason=f"level_{level}", amount=Decimal("1.76"),
        threshold=3.0, room_code=CODE, room_name="1-101", at=NOW,
        kind=spec.kind, email=True, level=level,
    )


def digest(**over) -> dict:
    base = {
        "level": LEVEL_BY_NUMBER[1],
        "threshold": Decimal("3.00"),
        "change": {
            "status": "ok", "previous": "2.36", "current": "1.76", "delta": "-0.60",
            "previous_at": "2026-12-09T13:00:00+08:00", "recharged": False,
        },
        "today": {"kwh": "2.35", "spend": "1.41", "sufficient": True},
        "today_sufficient": True,
        "avg": {
            "value": "2.10", "value_text": "2.10", "kwh_text": "3.82",
            "valid_days": 5, "total_days": 7, "basis": "近 7 天日均（5 天有效数据）",
        },
        "usage": {"spend_text": "0.09", "kwh_text": "0.16", "samples": 3},
        "runtime": {"hours": 26.3, "days": 1.1, "text": "约 26.3 小时（1.1 天）",
                    "basis": "近 7 天日均（5 天有效数据）"},
        "stale": False,
        "stale_reason": "",
        "charts": [],
        "chart_error": None,
        "device_no": "METER-1",
        "unit_price": "0.55",
        "window_minutes": 65.0,
        "updated_at": NOW,
        "room_code": CODE,
        "room_name": "1-101",
    }
    base.update(over)
    return base


# --------------------------------------------------------------- 排版内容
def test_html_contains_all_sections():
    subject, body, html, images = render_level_alert(reading(), {}, decision(1), digest())
    assert "电费余额偏低提醒" in subject
    assert "1.76" in subject

    for text in ("当前电费余额", "当前预警阈值", "预计剩余可用",
                 "余额变化", "今日用电情况", "消费分析", "低余额提醒"):
        assert text in html, text
    assert "2.36" in html and "-0.60&nbsp;元" in html
    assert "2.35&nbsp;kWh" in html and "1.41&nbsp;元" in html
    assert "近 7 天平均日消费" in html
    assert "实际可用时间会随用电量变化" in html
    assert images == []


def test_text_body_is_usable_without_html():
    _, body, _, _ = render_level_alert(reading(), {}, decision(1), digest())
    assert "当前余额：1.76 元" in body
    assert "上一次余额：2.36 元" in body
    assert "本次余额变化：-0.60 元" in body
    assert "今日累计用电：2.35 kWh" in body
    assert "近 7 天平均日消费：2.10 元" in body
    assert "本邮件由德智用电余额监控自动发送" in body


def test_level_colors_follow_severity():
    _, _, html1, _ = render_level_alert(reading(), {}, decision(1), digest())
    _, _, html4, _ = render_level_alert(reading(), {}, decision(4), digest())
    assert "#d97706" in html1      # 1 级琥珀
    assert "#991b1b" in html4      # 4 级深红
    assert "余额耗尽" in html4


def test_missing_history_is_explicit():
    data = digest(change={"status": "no_history", "previous": None, "current": "1.76",
                          "delta": None, "previous_at": None, "recharged": False},
                  avg={"value": None, "value_text": None, "kwh_text": None,
                       "valid_days": 0, "total_days": 7, "basis": "-"})
    _, body, html, _ = render_level_alert(reading(), {}, decision(1), data)
    assert "暂无历史数据" in body
    assert "暂无历史数据" in html
    assert "数据不足" in body


def test_recharge_change_is_labelled():
    data = digest(change={"status": "ok", "previous": "0.80", "current": "10.00",
                          "delta": "9.20", "previous_at": None, "recharged": True})
    _, body, _, _ = render_level_alert(reading("10.00"), {}, decision(1), data)
    assert "+9.20 元（充值/增加）" in body


def test_stale_data_is_flagged():
    data = digest(stale=True, stale_reason="上一条读数在 6.0 小时前（阈值 3.0 小时），数据已过期",
                  runtime={"hours": None, "days": None, "text": "暂不预测（数据已过期，见下方说明）",
                           "basis": "上一条读数在 6.0 小时前"})
    _, body, html, _ = render_level_alert(reading(), {}, decision(1), data)
    assert "数据已过期" in body
    assert "数据提示" in html
    assert "本次不提供可用时长预测" in html


def test_chart_failure_falls_back_to_text():
    data = digest(charts=[], chart_error="ImportError: matplotlib missing")
    _, body, html, images = render_level_alert(reading(), {}, decision(1), data)
    assert images == []
    assert "图表未生成" in body
    assert "本次图表未能生成" in html
    assert "以上文字数据仍然有效" in html


def test_no_local_path_leaks():
    charts = [
        ChartImage("chart_usage", "usage.png", PNG),
        ChartImage("chart_cost", "cost.png", PNG),
    ]
    _, _, html, images = render_level_alert(reading(), {}, decision(2), digest(charts=charts))
    assert "cid:chart_usage" in html and "cid:chart_cost" in html
    for forbidden in ("D:\\", "C:\\", "/app/", "/tmp/", "file://"):
        assert forbidden not in html
    assert len(images) == 2


def test_recovery_mail_uses_green_theme():
    rec = AlertDecision(
        status="sent", reason="recharged", amount=Decimal("10.00"),
        threshold=5.0, room_code=CODE, room_name="1-101", at=NOW,
        kind=KIND_RECOVERED, email=True, level=0,
    )
    subject, body, html, _ = render_level_alert(reading("10.00"), {}, rec, digest())
    assert "电费已充值" in subject
    assert "#059669" in html
    assert "余额已回到安全范围" in body


def test_html_is_utf8_and_mobile_friendly():
    _, _, html, _ = render_level_alert(reading(), {}, decision(1), digest())
    assert html.startswith("<!DOCTYPE html>")
    assert 'charset="utf-8"' in html
    assert "max-width:600px" in html
    assert "<script" not in html.lower()
    assert "display:flex" not in html.lower()


# --------------------------------------------------------------- CID 结构
class CaptureServer:
    instances: list["CaptureServer"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.message = None
        CaptureServer.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def login(self, username, auth_code):
        self.logged_in = (username, auth_code)

    def starttls(self, context=None):
        pass

    def send_message(self, message):
        self.message = message


@pytest.fixture(autouse=True)
def reset_servers():
    CaptureServer.instances.clear()
    yield
    CaptureServer.instances.clear()


def notifier() -> EmailNotifier:
    return EmailNotifier({"notify": {"email": {
        "enabled": True, "username": "sender@qq.com", "auth_code": "x",
        "recipients": ["me@qq.com"], "max_retries": 0,
    }}})


def test_images_are_embedded_as_cid(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", CaptureServer)
    charts = [
        ChartImage("chart_usage", "usage.png", PNG),
        ChartImage("chart_cost", "cost.png", PNG),
    ]
    _, _, html, images = render_level_alert(reading(), {}, decision(1), digest(charts=charts))
    notifier().send("主题", "正文", html, images=images)

    message = CaptureServer.instances[-1].message
    parts = list(message.walk())
    types = [part.get_content_type() for part in parts]
    assert "multipart/related" in types
    assert types.count("image/png") == 2

    cids = {
        part.get("Content-ID") for part in parts if part.get_content_type() == "image/png"
    }
    assert cids == {"<chart_usage>", "<chart_cost>"}

    html_part = next(p for p in parts if p.get_content_type() == "text/html")
    payload = html_part.get_payload(decode=True).decode("utf-8")
    assert "cid:chart_usage" in payload


def test_send_without_images_stays_alternative(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", CaptureServer)
    notifier().send("主题", "正文", "<p>hi</p>")
    message = CaptureServer.instances[-1].message
    assert message.get_content_type() == "multipart/alternative"
    assert "multipart/related" not in [p.get_content_type() for p in message.walk()]


def test_retry_stops_on_auth_failure(monkeypatch):
    attempts = {"n": 0}

    class AuthFail(CaptureServer):
        def login(self, username, auth_code):
            attempts["n"] += 1
            raise smtplib.SMTPAuthenticationError(535, b"bad auth")

    monkeypatch.setattr(smtplib, "SMTP_SSL", AuthFail)
    n = EmailNotifier({"notify": {"email": {
        "enabled": True, "username": "a@qq.com", "auth_code": "x",
        "recipients": ["b@qq.com"], "max_retries": 3, "retry_delay_seconds": 0,
    }}})
    from dezhi.errors import NotifyError

    with pytest.raises(NotifyError):
        n.send("s", "b")
    assert attempts["n"] == 1, "认证失败不应重试"
