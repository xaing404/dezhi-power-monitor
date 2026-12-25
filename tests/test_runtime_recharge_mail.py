"""同一预测用于纯文本和 HTML。只渲染虚拟房间，不调用投递逻辑。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
import re

import pytest

from dezhi import summary
from dezhi.alert import AlertDecision
from dezhi.digest import build_digest
from dezhi.notify import (
    render_alert, render_daily_summary, render_level_alert, render_repeat, render_weekly_summary,
)


AT = datetime(2026, 12, 25, 10, 45, tzinfo=timezone(timedelta(hours=8)))


def seed(ledger, sample, amount, hours, *, rate="0.10"):
    for h in range(hours, -1, -1):
        reading = sample(Decimal(amount) + Decimal(h) * Decimal(rate), at=AT - timedelta(hours=h))
        ledger.save(reading)
    return reading


@pytest.fixture
def hourly(review_cfg):
    review_cfg["watch"].update(hourly_meter=True, interval_minutes=60)
    review_cfg["stats"]["runtime"] = {"mode": "off"}
    return review_cfg


def render(ledger, cfg, reading, now, *, level=1):
    digest = build_digest(cfg, ledger, reading, now=now)
    decision = AlertDecision(status="sent", reason=f"level_{level}", level=level, amount=reading.amount,
                             threshold={1: 3, 2: 1, 3: 0.30}[level], room_code="sample", room_name="测试", at=AT)
    ctx = summary.repeat_context(ledger, reading, now=now, cfg=cfg)
    return {
        "level": render_level_alert(reading, cfg, decision, digest),
        "daily": render_daily_summary(summary.build_daily_summary(ledger, reading, now=now, cfg=cfg)),
        "weekly": render_weekly_summary(summary.build_weekly_summary(ledger, reading, now=now, cfg=cfg)),
        "repeat": render_repeat(reading, cfg, **ctx),
        "legacy": render_alert(reading, cfg, level="critical", days_left=ctx["days_left"],
                               hours_left=ctx["hours_left"], runtime_basis=ctx["runtime_basis"],
                               runtime_until=ctx["runtime_until"]),
    }


def visible(parts):
    return parts[1], unescape(re.sub("<[^>]+>", "", parts[2])).replace("\xa0", " ")


@pytest.mark.parametrize("hours", [24, 168])
def test_level_hero_describes_actual_forecast_basis(ledger, sample, hourly, hours):
    reading = seed(ledger, sample, "2", hours)
    basis = summary.runtime_forecast(ledger, "sample", reading.amount, AT, cfg=hourly).note
    assert basis
    for text in visible(render(ledger, hourly, reading, AT)["level"]):
        assert basis in text
        assert "按日均消费推算" not in text


def test_nonhourly_level_keeps_daily_basis_without_recharge_hint(ledger, sample, review_cfg):
    reading = seed(ledger, sample, "2", 168)
    review_cfg["stats"]["runtime"] = {"mode": "off"}
    body, html = visible(render(ledger, review_cfg, reading, AT)["level"])
    basis = body.split("估算依据：", 1)[1].splitlines()[0]
    assert basis in html
    assert "充值参考" not in body and "充值参考" not in html


def test_every_template_separates_recharge_advice_from_projected_cutoff(ledger, sample, hourly):
    # 10:38:59 起算，20 小时后用尽，显示为 06:39。
    # 充值参考提前 1 小时，05:38:59 与主预测一样四舍五入到分钟。
    reading = seed(ledger, sample, "2", 168)
    for name, parts in render(ledger, hourly, reading, AT).items():
        for text in visible(parts):
            assert "12-26 06:39" in text, name
            assert text.count("充值参考") == 1, name
            assert "12-26 05:39" in text, name


@pytest.mark.parametrize("level,amount,rate,deadline", [
    (1, "2.00", "2.00", "11:39"),
    (2, "0.50", "0.50", "11:39"),
    (3, "0.20", "0.10", "12:39"),
])
def test_immediate_advice_preserves_valid_projection(ledger, sample, hourly, level, amount, rate, deadline):
    reading = seed(ledger, sample, amount, 24, rate=rate)
    for name, parts in render(ledger, hourly, reading, AT, level=level).items():
        for text in visible(parts):
            assert "建议尽快充值" in text and f"12-25 {deadline}" in text, name


def test_hourly_expired_positive_balance_waits_for_update(ledger, sample, hourly):
    reading = seed(ledger, sample, "0.05", 24)
    now = AT + timedelta(minutes=30)
    for name, parts in render(ledger, hourly, reading, now, level=3).items():
        for text in visible(parts):
            assert "等待新读数" in text, name
            assert "余额已耗尽" not in text and "0.4 小时" not in text, name
            assert "预计可用到" not in text, name


@pytest.mark.parametrize("amount,delay", [("4", 0), ("0", 0), ("2", 125)])
def test_no_recharge_deadline_when_inapplicable(ledger, sample, hourly, amount, delay):
    reading = seed(ledger, sample, amount, 24)
    for name, parts in render(ledger, hourly, reading, AT + timedelta(minutes=delay)).items():
        for text in visible(parts):
            assert "充值参考" not in text, name
