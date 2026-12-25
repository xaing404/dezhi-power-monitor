"""邮件预计可用到：时间来自同一条余额、同一个未舍入预测，不触发 SMTP。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import cli
from dezhi import summary
from dezhi.alert import AlertDecision, AlertPolicy
from dezhi.digest import build_digest
from dezhi.levels import LEVEL_BY_NUMBER
from dezhi.notify import (
    EmailNotifier, render_alert, render_daily_summary, render_level_alert, render_repeat,
    render_weekly_summary,
)
from dezhi.runtime import RuntimeEstimate

CST = timezone(timedelta(hours=8))
AT = datetime(2026, 12, 16, 14, 30, tzinfo=CST)


def seed(ledger, sample, amount="1.95", *, at=AT, intervals=24, spend="0.10"):
    for age in range(intervals, -1, -1):
        reading = sample(Decimal(amount) + age * Decimal(spend), at=at - timedelta(hours=age))
        ledger.save(reading)
    return reading


def decision(reading):
    return AlertDecision(status="sent", reason="level_1", amount=reading.amount,
                         threshold=3.0, room_code="sample", room_name="测试",
                         at=reading.fetched_at, kind=LEVEL_BY_NUMBER[1].kind,
                         email=True, level=1)


def assert_until(parts, expected):
    body, html = parts[1:3]
    assert f"预计可用到：约 {expected}" in body
    assert "预计可用到" in html and expected in html


def test_watch_alert_mime_both_alternatives(ledger, sample, review_cfg):
    reading = seed(ledger, sample)
    notifier = EmailNotifier(review_cfg)
    notifier.send = Mock()
    cli.deliver_email(review_cfg, decision(reading), notifier, reading, store=ledger)
    notifier.send.assert_called_once()
    subject, body, html = notifier.send.call_args.args
    assert "19.5 小时" in body and "19.5&nbsp;小时" in html
    assert_until((subject, body, html), "12-17 10:00")
    assert html.index("19.5&nbsp;小时") < html.index("预计可用到") < html.index("余额变化")
    message = notifier.build_message(subject, body, html)
    for fmt in ("plain", "html"):
        assert "12-17 10:00" in message.get_body(preferencelist=(fmt,)).get_content()


def test_same_sample_and_raw_rate_for_all_mail_paths(ledger, sample, review_cfg):
    # 1.99 / 0.12 = 16h35m，先显示成 16.6 再相加会多一分钟，按发信时间还会再偏 8 分钟。
    reading = seed(ledger, sample, amount="1.99", spend="0.12", at=AT.astimezone(timezone.utc))
    now = AT + timedelta(minutes=8)
    context = summary.repeat_context(ledger, reading, now=now, cfg=review_cfg)
    digest = build_digest(review_cfg, ledger, reading, now=now)
    templates = [
        render_level_alert(reading, review_cfg, decision(reading), digest),
        render_daily_summary(summary.build_daily_summary(ledger, reading, now=now, cfg=review_cfg)),
        render_weekly_summary(summary.build_weekly_summary(ledger, reading, now=now, cfg=review_cfg)),
        render_repeat(reading, review_cfg, **context),
        render_alert(reading, review_cfg, level="critical", days_left=context["days_left"],
                     hours_left=context["hours_left"], runtime_basis=context["runtime_basis"],
                     runtime_until=context["runtime_until"]),
    ]
    assert "数据更新时间：2026-12-16 14:30:00" in templates[0][1]
    assert "时间：2026-12-16 14:30:00" in templates[-1][1]
    for template in templates:
        assert "16.6 小时" in template[1]
        assert_until(template, "12-17 07:05")


def test_recharge_keeps_rate_not_old_balance_time(ledger, sample, review_cfg):
    seed(ledger, sample, at=AT - timedelta(hours=1))
    reading = sample("2.5", at=AT)
    ledger.save(reading)
    digest = build_digest(review_cfg, ledger, reading)
    assert digest["runtime_basis"]["reason"] == "BALANCE_RISE"
    assert_until(render_level_alert(reading, review_cfg, decision(reading), digest), "12-17 15:30")


@pytest.mark.parametrize("amount,intervals,spend,delay", [
    ("0", 24, "0.10", 0), ("-1", 24, "0.10", 0), ("1.95", 2, "0.10", 0),
    ("1.95", 24, "0", 0), ("1.95", 24, "0.10", 200), ("100", 24, "0.10", 0),
    ("0.01", 24, "0.10", 10),
])
def test_no_fake_deadline(ledger, sample, review_cfg, amount, intervals, spend, delay):
    reading = seed(ledger, sample, amount, intervals=intervals, spend=spend)
    now = AT + timedelta(minutes=delay)
    digest = build_digest(review_cfg, ledger, reading, now=now)
    parts = render_level_alert(reading, review_cfg, decision(reading), digest)
    assert "预计可用：" in parts[1]
    assert all("预计可用到" not in part for part in parts[1:3])


@pytest.mark.parametrize("mode,intervals,confidence,truncated,expected", [
    ("on", 24, "high", False, "12-16 15:47"),
    ("shadow", 24, "high", False, "12-17 10:00"),
    ("shadow", 2, "medium", False, "12-16 15:47"),
    ("on", 24, "low", False, None),
    ("on", 24, "high", True, None),
])
def test_legacy_repeat_uses_selected_model(ledger, sample, review_cfg, monkeypatch,
                                           mode, intervals, confidence, truncated, expected):
    reading = seed(ledger, sample, intervals=intervals)
    review_cfg["stats"]["runtime"] = {"mode": mode}
    estimate = RuntimeEstimate(hours_p50=1.276, confidence=confidence, truncated=truncated)
    calculate = Mock(return_value=estimate)
    monkeypatch.setattr(summary, "estimate_time_to_empty", calculate)
    context = summary.repeat_context(ledger, reading, now=AT + timedelta(minutes=8), cfg=review_cfg)
    assert calculate.call_args.args[3] == reading.fetched_at
    parts = render_repeat(reading, review_cfg, **context)
    if expected:
        assert_until(parts, expected)
    else:
        assert all("预计可用到" not in part for part in parts[1:])


def test_year_boundary_and_minutes(ledger, sample, review_cfg):
    at = datetime(2026, 12, 31, 23, 59, 35, tzinfo=CST)
    reading = seed(ledger, sample, "0.01", at=at)
    digest = build_digest(review_cfg, ledger, reading)
    assert_until(render_level_alert(reading, review_cfg, decision(reading), digest), "2027-01-01 00:06")


def test_legacy_critical_real_watch_decision(ledger, sample, review_cfg, monkeypatch):
    reading = seed(ledger, sample, "4.92")
    review_cfg["alert"]["levels"]["enabled"] = False
    review_cfg["alert"]["spike"]["enabled"] = False
    svc = SimpleNamespace(store=ledger, cfg=review_cfg)
    notifier = EmailNotifier(review_cfg)
    notifier.send = Mock(return_value=None)
    monkeypatch.setattr(cli, "push", lambda *a: cli.Delivery("skipped"))
    cli.process_saved_reading(svc, review_cfg, AlertPolicy(review_cfg, ledger), reading, notifier)
    notifier.send.assert_called_once()
    assert_until(notifier.send.call_args.args, "12-18 15:42")


@pytest.mark.parametrize("confidence,minutes", [
    ("high", float("inf")), ("medium", float("nan")), ("high", -1),
    ("high", 43201), ("low", 60),
])
def test_bad_optimized_results_have_no_clock(ledger, sample, minutes, confidence):
    reading = seed(ledger, sample)
    current = summary.runtime_forecast(ledger, "sample", reading.amount, AT)
    est = RuntimeEstimate(hours_p50=minutes / 60, confidence=confidence)
    assert current.mail_until(AT, estimate=est) is None


def test_timezone_uses_absolute_elapsed_time_through_dst(ledger, sample):
    reading = seed(ledger, sample, "0.20")
    current = summary.runtime_forecast(ledger, "sample", reading.amount, AT)
    before = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)  # 纽约 01:30，跳过 02:00
    assert current.mail_until(before, cfg={"stats": {"timezone": "America/New_York"}}) == "03-08 04:30"
    assert current.mail_until(AT, now=AT - timedelta(minutes=2)) is None
