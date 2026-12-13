"""邮件视觉与信息一致性回归（2026-12-10 邮件全面优化）。

覆盖本次改动的关键契约：
    * 标题格式：品牌前缀只出现一次、带房间与关键数字；
    * 卡片数值与副标题拆分（手机 375px 下不再出现「26.3 小 / 时」这种断词）；
    * 高耗邮件有 / 无基线两种形态；
    * 重复提醒的「距上次提醒」状态变化与退化路径；
    * 日报「今日」与「最近 24 小时」两个口径、覆盖不足时的降级；
    * HTML 不出现 ISO 机器时间戳；
    * 纯文本包含 HTML 卡片里的全部关键数字；
    * 余额历史图在读数不足时返回 None（不画假图）。
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from xml.etree import ElementTree

import pytest

from dezhi import mailui as ui
from dezhi.alert import AlertDecision
from dezhi.charts import ChartImage, build_balance_chart, build_compact_balance_chart
from dezhi.digest import build_digest
from dezhi.levels import KIND_RECOVERED, LEVEL_BY_NUMBER
from dezhi.models import BalanceReading, Room
from dezhi.notify import (
    EmailNotifier,
    render_daily_summary,
    render_level_alert,
    render_repeat,
    render_spike,
    render_weekly_summary,
)
from dezhi.stats import HourlyRate
from dezhi.store import ReadingStore

LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 9, 22, 0, tzinfo=LOCAL)
CODE = "TEST000000001"
ROOM = "DEMO-ROOM"
DEVICE = "METER-01"
ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def reading(amount: str = "1.76", *, when: datetime = NOW) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(amount),
        room=Room(room_code=CODE, name=ROOM, device_id=DEVICE),
        fetched_at=when,
        today_kwh=Decimal("2.35"),
        unit_price=Decimal("0.55"),
    )


def usage(spend: str = "0.09", kwh: str = "0.16", *, samples: int = 3,
          hours: float = 1.08, sufficient: bool = True) -> dict:
    return {
        "spend": spend, "spend_text": spend, "kwh": kwh, "kwh_text": kwh,
        "samples": samples, "coverage_hours": hours, "window_hours": hours,
        "window_minutes": round(hours * 60.0, 1), "sufficient": sufficient,
        "max_gap_minutes": 30.0, "prev_gap_minutes": 30.0,
        "required_hours": round(hours * 0.75, 2),
    }


def decision(level: int = 1, amount: str = "1.76") -> AlertDecision:
    spec = LEVEL_BY_NUMBER[level]
    return AlertDecision(
        status="sent", reason=f"level_{level}", amount=Decimal(amount),
        threshold=3.0, room_code=CODE, room_name=ROOM, at=NOW,
        kind=spec.kind, email=True, level=level,
    )


def digest(amount: str = "1.76", **over) -> dict:
    current = Decimal(amount)
    previous = current + Decimal("0.60")
    base = {
        "level": LEVEL_BY_NUMBER[1],
        "threshold": Decimal("3.00"),
        "change": {
            "status": "ok", "previous": f"{previous:.2f}", "current": f"{current:.2f}",
            "delta": "-0.60", "previous_at": "2026-12-09T21:00:00+08:00",
            "recharged": False,
        },
        "today": {"kwh": "2.35", "spend": "1.41", "sufficient": True},
        "today_sufficient": True,
        "avg": {"value": "2.10", "value_text": "2.10", "kwh_text": "3.82",
                "valid_days": 6, "total_days": 7, "basis": "近 7 天日均"},
        "usage": usage(),
        "runtime": {"hours": 26.3, "days": 1.1, "text": "约 26.3 小时（1.1 天）",
                    "basis": "近 7 天日均（6 天有效数据）"},
        "stale": False, "stale_reason": "", "charts": [], "chart_error": None,
        "device_no": DEVICE, "unit_price": "0.5500", "window_minutes": 65.0,
        "updated_at": NOW, "room_code": CODE, "room_name": ROOM,
    }
    base.update(over)
    return base


def daily_report(**over) -> dict:
    base = {
        "kind": "daily",
        "room": {"name": ROOM, "room_code": CODE, "device_id": DEVICE},
        "at": NOW.isoformat(timespec="seconds"),
        "balance": "38.80", "balance_text": "38.80", "unit_price": "0.5500",
        "usage": usage("1.90", "3.45", samples=46, hours=24.0),
        "prev_usage": usage("2.60", "4.73", samples=44, hours=24.0),
        "today": usage("1.62", "2.95", samples=21, hours=22.0),
        "today_start": NOW.replace(hour=0, minute=0, second=0).isoformat(),
        "delta_prev": "-0.70", "delta_prev_text": "-0.70", "delta_prev_pct": -26.9,
        "avg7": "3.03", "avg7_text": "3.03", "avg7_kwh": "5.51", "avg7_kwh_text": "5.51",
        "days_left": 12.8, "hours_left": 307.3,
        "runtime_text": "307.3 小时（12.8 天）",
    }
    base.update(over)
    return base


def weekly_report(**over) -> dict:
    base = {
        "kind": "weekly",
        "room": {"name": ROOM, "room_code": CODE, "device_id": DEVICE},
        "at": NOW.isoformat(timespec="seconds"),
        "period": {"start": "2026-12-02", "end": "2026-12-09"},
        "balance": "38.80", "balance_text": "38.80", "unit_price": "0.5500",
        "usage": usage("18.10", "32.91", samples=312, hours=168.0),
        "prev_usage": usage("16.40", "29.82", samples=298, hours=168.0),
        "delta": "1.70", "delta_text": "+1.70", "delta_pct": 10.4,
        "daily_avg": "2.59", "daily_avg_text": "2.59",
        "daily_avg_kwh": "4.71", "daily_avg_kwh_text": "4.71",
        "days_left": 15.0, "hours_left": 360.0,
        "runtime_text": "360.0 小时（15.0 天）",
    }
    base.update(over)
    return base


# ------------------------------------------------------------------ 标题
def test_subjects_share_one_brand_prefix_and_carry_key_numbers():
    level_subject, _, _, _ = render_level_alert(reading(), {}, decision(1), digest())
    assert level_subject == f"【德智用电】{ROOM} 电费余额偏低提醒（余额 1.76 元）"

    repeat_subject, _, _ = render_repeat(
        reading("2.50"), {"alert": {"repeat": {"threshold": 3.0}}},
        usage=usage("0.30", "0.55"), days_left=1.7, hours_left=40.4,
    )
    assert repeat_subject == f"【德智用电】{ROOM} 低余额提醒（余额 2.50 元）"

    rate = HourlyRate(Decimal("4.50"), Decimal("4.50"), 60.0, "ok",
                      NOW - timedelta(hours=1), NOW)
    spike_subject, _, _ = render_spike(
        reading("6.30"), {"alert": {"spike": {"threshold": 4.0}}}, rate,
    )
    assert spike_subject == f"【德智用电】{ROOM} 短时异常高耗提醒（4.50 元/小时）"

    daily_subject, _, _ = render_daily_summary(daily_report())
    assert daily_subject == f"【德智用电】{ROOM} 每日用电报告（12-09）"

    weekly_subject, _, _ = render_weekly_summary(weekly_report())
    assert weekly_subject == f"【德智用电】{ROOM} 每周用电分析（12-02 ~ 12-09）"

    for subject in (level_subject, repeat_subject, spike_subject,
                    daily_subject, weekly_subject):
        assert subject.count("德智用电") == 1


# ------------------------------------------------------------------ 四级预警
def test_level_alert_has_no_iso_timestamp_and_splits_runtime_card():
    _, body, html, _ = render_level_alert(reading(), {}, decision(1), digest())
    assert not ISO_RE.search(html), "正文不应出现 2026-12-09T22:00 这种机器时间"
    assert "26.3&nbsp;小时" in html
    assert "1.1&nbsp;天</span> · 按日均消费推算" in html
    assert "26.3 小时" in body


def test_level_alert_change_card_has_no_parenthetical_in_value():
    _, body, html, _ = render_level_alert(reading(), {}, decision(1), digest())
    # 数值列只放「-0.60 元」，语义放副标题
    assert "-0.60&nbsp;元" in html
    assert "电费消耗" in html
    assert "（充值/增加）" not in html


def test_recovered_alert_uses_green_theme_and_positive_delta():
    recovered = AlertDecision(
        status="sent", reason="recharged", amount=Decimal("20.00"),
        threshold=3.0, room_code=CODE, room_name=ROOM, at=NOW,
        kind=KIND_RECOVERED, email=True, level=0,
    )
    subject, body, html, _ = render_level_alert(
        reading("20.00"), {}, recovered,
        digest("20.00", change={
            "status": "ok", "previous": "0.80", "current": "20.00",
            "delta": "19.20", "previous_at": "2026-12-09T20:00:00+08:00",
            "recharged": True,
        }),
    )
    assert "电费已充值" in subject
    assert ui.OK in html  # 恢复通知统一走绿色
    assert "+19.20&nbsp;元" in html
    assert "充值" in html
    assert "恢复阈值" in body and "恢复阈值" in html
    assert "预警等级：0 级" not in body


@pytest.mark.parametrize("amount", ["0.00", "-0.30"])
def test_exhausted_hero_explains_zero_in_all_reports(amount):
    runtime = {"hours": 0.0, "days": 0.0, "text": "0 小时（0 天，余额已耗尽）"}
    report = daily_report(balance=amount, balance_text=amount, hours_left=0.0,
                          days_left=0.0, runtime_text=runtime["text"])
    _, daily_body, daily_html = render_daily_summary(report)
    _, alert_body, alert_html, _ = render_level_alert(
        reading(amount), {}, decision(4, amount), digest(amount, runtime=runtime),
    )
    for body, html in [(daily_body, daily_html), (alert_body, alert_html)]:
        assert "余额已耗尽" in body and "余额已耗尽" in html
        assert "0&nbsp;小时" in html and "不足 1 天" not in html


def test_flat_balance_explains_unavailable_prediction_without_implying_consumption():
    reason = "暂无可用估算（有效区间内余额无下降）"
    info = digest(
        runtime={"hours": None, "days": None, "text": reason},
        change={"status": "ok", "previous": "1.76", "current": "1.76", "delta": "0.00"},
        usage={"spend_text": None},
    )
    _, body, html, _ = render_level_alert(reading(), {}, decision(), info)
    assert "余额持平" in html and "电费消耗" not in html
    assert "有效区间内余额无下降" in html and reason in body
    assert "数据不足 元" not in body


# ------------------------------------------------------------------ 短时高耗
def test_spike_without_baseline_says_comparison_unavailable():
    rate = HourlyRate(Decimal("4.50"), Decimal("4.50"), 60.0, "ok",
                      NOW - timedelta(hours=1), NOW)
    _, body, html = render_spike(
        reading("6.30"), {"alert": {"spike": {"threshold": 4.0}}}, rate,
    )
    assert "暂无法对比平时用电水平" in html
    assert "近 7 天平均" not in body


def test_spike_with_baseline_shows_multiple():
    rate = HourlyRate(Decimal("4.50"), Decimal("4.50"), 60.0, "ok",
                      NOW - timedelta(hours=1), NOW)
    _, body, html = render_spike(
        reading("6.30"), {"alert": {"spike": {"threshold": 4.0}}}, rate,
        baseline={"avg_daily": Decimal("1.92"), "days": 7},
    )
    assert "0.08&nbsp;元/小时" in html      # 1.92 / 24
    assert "56.2 倍" in html
    assert "近 7 天平均" in body
    assert "相当于平时" in body


# ------------------------------------------------------------------ 重复提醒
def test_repeat_shows_change_since_last_alert():
    _, body, html = render_repeat(
        reading("2.50"), {"alert": {"repeat": {"threshold": 3.0}}},
        usage=usage("0.30", "0.55"),
        days_left=1.7, hours_left=40.4,
        last_alert={"amount": "2.80", "at": NOW - timedelta(minutes=30),
                    "minutes": 30.0},
    )
    assert "较上次提醒" in html
    assert "-0.30&nbsp;元" in html
    assert "30 分钟前" in html
    assert "距上次提醒 30 分钟" in html
    assert "-0.30 元" in body


def test_repeat_window_spend_does_not_imply_previous_amount():
    _, body, html = render_repeat(
        reading("2.50"), {"alert": {"repeat": {"threshold": 3.0}}},
        usage=usage("0.30", "0.55"),
        days_left=1.7, hours_left=40.4,
    )
    assert "较上一条读数" in html
    assert "-0.30&nbsp;元" not in html and "暂无数据" in html
    assert "较上一条读数" in body and "暂无数据" in body


def test_repeat_without_any_change_data_still_renders_card():
    _, body, html = render_repeat(
        reading("2.50"), {"alert": {"repeat": {"threshold": 3.0}}},
        usage={"samples": 1, "spend_text": None, "window_minutes": 60.0},
        days_left=None, hours_left=None,
    )
    assert "较上一条读数" in html
    assert "暂无数据" in html
    assert "数据不足" in body


# ------------------------------------------------------------------ 日报
def test_daily_hero_uses_today_when_sufficient():
    _, body, html = render_daily_summary(daily_report())
    assert "今日累计电费" in html
    assert "00:00 至本次统计时间" in html
    assert "今日累计用电：2.95 kWh" in body


def test_daily_hero_falls_back_to_24h_when_today_insufficient():
    report = daily_report(today=usage("1.62", "2.95", samples=1, hours=0.5,
                                      sufficient=False))
    _, body, html = render_daily_summary(report)
    assert "最近 24 小时电费" in html
    assert "今日数据覆盖不足" in html
    assert "最近 24 小时：1.90 元 / 3.45 kWh" in body


def test_daily_change_row_keeps_amount_and_percentage_intact():
    _, body, html = render_daily_summary(daily_report())
    assert f"color:{ui.STAT_VALUE_COLORS['ok']}" in html
    assert "2.95&nbsp;kWh</span>" in html
    assert re.search(r'-0\.70&nbsp;元</span> <span[^>]+><span[^>]+>-26\.9%</span>', html)
    assert "-0.70 元（-26.9%）" in body


def test_weekly_narrative_states_fact_without_judging():
    chart = ChartImage(cid="chart_usage", filename="usage.png", data=b"png")
    _, body, html = render_weekly_summary(weekly_report(), charts=[chart])
    assert "近 7 天累计电费" in html
    assert "前 7 天电费" in html
    assert "具体原因" not in html
    assert "近 24 小时余额" not in html
    assert re.search(r'\+1\.70&nbsp;元</span> <span[^>]+><span[^>]+>\+10\.4%</span>', html)
    assert "+1.70 元（+10.4%）" in body


def test_weekly_handles_missing_previous_period():
    report = weekly_report(prev_usage=usage(None, None, samples=0, sufficient=False),
                           delta=None, delta_text=None, delta_pct=None)
    _, body, html = render_weekly_summary(report)
    assert "环比" not in body
    assert "暂不比较" not in html and "环比" not in html


# ------------------------------------------------------------------ 组件
def test_metric_rows_accept_tone_without_breaking_three_tuple():
    plain = ui.metric_rows([("标签", "值", "说明")])
    tinted = ui.metric_rows([("标签", "值", "说明", "alert")])
    assert ui.INK in plain
    assert ui.STAT_VALUE_COLORS["alert"] in tinted
    assert "值" in tinted


def test_wide_hero_keeps_long_values_and_moves_estimate_to_a_new_row():
    block = ui.hero(
        label="当前电费余额", value="123456789.00", unit="元",
        secondary=("预计剩余可用", "123456.7 小时", "按日均消费推算"),
    )
    assert "123456789.00" in block and "123456.7&nbsp;小时" in block
    assert "</td></tr><tr><td" in block
    assert "white-space:nowrap" not in block and "overflow:hidden" not in block


def test_summary_keeps_long_room_and_meter_information_in_reading_order():
    room = "示例宿舍楼" * 12 + "<A&B>"
    _, body, html = render_weekly_summary(weekly_report(
        room={"name": room, "room_code": CODE, "device_id": DEVICE},
    ))
    assert room in body and "&lt;A&amp;B&gt;" in html
    assert html.index("每周用电分析") < html.index("&lt;A&amp;B&gt;") < html.index("当前电费余额")
    assert html.index("当前电费余额") < html.index(DEVICE)
    assert CODE in html and "overflow-wrap:anywhere" in html
    assert "近 7 天读数" not in body and "有效覆盖" in body


def test_command_block_escapes_and_keeps_indentation():
    block = ui.command_block(["docker run \\", "  -e TOKEN=\"<新>\""])
    assert "&lt;新&gt;" in block
    assert "&nbsp;&nbsp;-e TOKEN" in block
    assert block.count("<br>") == 1


# ------------------------------------------------------------------ 图表
def test_daily_small_balance_chart_uses_the_room_window_and_has_scale(tmp_path):
    from cli import _mail_balance_chart

    store = ReadingStore(tmp_path / "mini-chart.db")
    store.save(BalanceReading(amount=Decimal("99.00"), room=reading().room,
                              fetched_at=NOW - timedelta(hours=25)))
    assert _mail_balance_chart({}, store, reading("15.32")) is None

    for hours, amount in [(24, "18.79"), (12, "17.50"), (0, "15.32")]:
        store.save(BalanceReading(amount=Decimal(amount), room=reading().room,
                                  fetched_at=NOW - timedelta(hours=hours)))
    chart = _mail_balance_chart({}, store, reading("15.32"))
    assert chart is not None
    assert chart.points[0] == (NOW - timedelta(hours=24), Decimal("18.79"))
    assert chart.points[-1] == (NOW, Decimal("15.32"))
    assert chart.ticks == (Decimal("19"), Decimal("17"), Decimal("15"))

    report = daily_report(balance_text="15.32")
    _, text, html = render_daily_summary(report, balance_chart=chart)
    assert html.index("当前电费余额") < html.index("近 24 小时余额") < html.index("今日用电</div>")
    assert all(f">{tick}</td>" in html for tick in chart.ticks)
    assert f'bgcolor="{ui.BRAND}"' in html and "<img" not in html
    assert "昨 22:00" in html and "今 22:00" in html
    assert "18.79 → 15.32 元" in text
    assert _mail_balance_chart({"stats": {"charts": {"enabled": False}}}, store, reading("15.32")) is None


@pytest.mark.parametrize(("level", "amount"), [(1, "1.76"), (2, "0.85"), (3, "0.20"),
                                              (4, "0.00"), (0, "20.00")])
def test_level_balance_plot_needs_no_image_part(level, amount):
    chart = build_compact_balance_chart([
        (NOW - timedelta(hours=24), "4.27"),
        (NOW - timedelta(hours=1), "0.80"),
        (NOW, amount),
    ])
    alert = decision(level or 1, amount)
    if level == 0:
        alert = replace(alert, level=0, kind=KIND_RECOVERED, reason="recharged")
    subject, body, html, images = render_level_alert(
        reading(amount), {}, alert, digest(amount), balance_chart=chart,
    )
    msg = EmailNotifier({}).build_message(subject, body, html, images)
    assert [part.get_content_type() for part in msg.walk()] == [
        "multipart/alternative", "text/plain", "text/html",
    ]
    assert "<img" not in html and "cid:" not in html
    assert html.index("近 24 小时余额") < html.index("余额变化</div>")
    assert f'bgcolor="{ui.BRAND}"' in html
    assert f"4.27 → {amount} 元" in body


def test_balance_plot_keeps_steep_recharge_in_the_last_column():
    chart = build_compact_balance_chart([
        (NOW - timedelta(hours=24), "10.00"),
        (NOW - timedelta(minutes=1), "1.00"),
        (NOW, "20.00"),
    ])
    assert chart is not None
    plot = ElementTree.fromstring(ui._balance_plot(chart))
    rows = [[cell.get("bgcolor") for cell in row for _ in range(int(cell.get("colspan", 1)))]
            for row in plot]
    assert all(len(row) == 32 for row in rows)
    assert [i for i, row in enumerate(rows) if row[0] == ui.BRAND] == [10]
    assert [i for i, row in enumerate(rows) if row[-1] == ui.BRAND] == list(range(3, 17))


def test_balance_chart_needs_at_least_three_points():
    two = [(NOW - timedelta(hours=2), Decimal("10.00")),
           (NOW, Decimal("9.50"))]
    assert build_balance_chart(two) is None

    three = two + [(NOW - timedelta(hours=1), Decimal("9.80"))]
    chart = build_balance_chart(three)
    assert chart is not None and chart.cid == "chart_balance"


def test_digest_adds_balance_chart_when_history_is_enough(tmp_path):
    store = ReadingStore(tmp_path / "digest.db")
    for hours in range(8):
        store.save(BalanceReading(
            amount=Decimal(str(20 - hours * 0.1)),
            room=Room(room_code=CODE, name=ROOM, device_id=DEVICE),
            fetched_at=NOW - timedelta(hours=7 - hours),
        ))
    result = build_digest(
        {"alert": {"levels": {"stale_after_minutes": 180}}}, store,
        reading("19.30"), level=LEVEL_BY_NUMBER[1], threshold=Decimal("3.00"),
        now=NOW,
    )
    cids = [img.cid for img in result["charts"]]
    assert "chart_usage" in cids and "chart_cost" in cids
    assert "chart_balance" in cids


def test_subject_line_does_not_double_prefix_when_tagged():
    """实发验收给标题加 [测试] 前缀时，不能变成 [德智用电] [测试] 【德智用电】…"""
    notifier = EmailNotifier({"notify": {"email": {
        "enabled": True, "smtp_host": "smtp.qq.com", "smtp_port": 465,
        "username": "sender@qq.com", "auth_code": "x",
        "recipients": ["me@qq.com"], "subject_prefix": "[德智用电]",
    }}})
    tagged = "[测试] 【德智用电】DEMO-ROOM 电费余额偏低提醒（余额 1.76 元）"
    assert notifier.subject_line(tagged) == tagged
    assert notifier.subject_line("邮件通道自检") == "[德智用电] 邮件通道自检"


def test_inline_images_use_inline_disposition():
    """CID 图片必须是 inline：带 filename 时 add_related 默认会退化成 attachment。"""
    notifier = EmailNotifier({"notify": {"email": {
        "enabled": True, "smtp_host": "smtp.qq.com", "smtp_port": 465,
        "username": "sender@qq.com", "auth_code": "x",
        "recipients": ["me@qq.com"], "subject_prefix": "[德智用电]",
    }}})
    message = notifier.build_message(
        "s", "b", '<img src="cid:chart_usage">',
        [("chart_usage", b"\x89PNG\r\n\x1a\n" + b"0" * 8)],
    )
    images = [p for p in message.walk() if p.get_content_type() == "image/png"]
    assert len(images) == 1
    assert images[0].get("Content-Disposition").startswith("inline")
    assert images[0].get("Content-ID") == "<chart_usage>"
