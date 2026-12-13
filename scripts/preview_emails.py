"""生成全部邮件类型的脱敏 HTML 预览，供视觉与兼容性检查。

用法（在仓库根目录）::

    python scripts/preview_emails.py                 # 输出到 dist/preview/
    python scripts/preview_emails.py --out some/dir

产物：
    ``*.html``  每类邮件一份（CID 图已按文件名落盘，浏览器直接打开就能看）；
    ``*.png``   图表原始 PNG，便于单独检查字体与配色；
    ``index.html`` 预览索引页；
    ``text/``   每类邮件的纯文本正文，用于核对与 HTML 的信息是否一致。

全部使用**脱敏假数据**，不读本机 config.yaml / .env，不发任何邮件。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dezhi.alert import AlertDecision  # noqa: E402
from dezhi.charts import build_balance_chart, build_charts, build_compact_balance_chart  # noqa: E402
from dezhi.errors import AuthError  # noqa: E402
from dezhi.levels import KIND_RECOVERED, LEVEL_BY_NUMBER, LevelConfig  # noqa: E402
from dezhi.models import BalanceReading, Room  # noqa: E402
from dezhi.notify import (  # noqa: E402
    render_alert,
    render_auth_failure,
    render_daily_summary,
    render_level_alert,
    render_repeat,
    render_self_test,
    render_spike,
    render_weekly_summary,
)
from dezhi.stats import HourlyRate  # noqa: E402
from dezhi.summary import estimate_runtime, format_runtime  # noqa: E402

LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 9, 22, 0, tzinfo=LOCAL)
CODE = "DEMO000000001"
ROOM = "DEMO-ROOM"
DEVICE = "METER-DEMO-01"
PRICE = Decimal("0.5500")
LEVELS = LevelConfig()


def reading(amount: str, *, when: datetime = NOW, today_kwh: str = "3.86") -> BalanceReading:
    return BalanceReading(
        amount=Decimal(amount),
        unit="CNY",
        room=Room(room_code=CODE, name=ROOM, device_id=DEVICE),
        fetched_at=when,
        today_kwh=Decimal(today_kwh),
        unit_price=PRICE,
    )


def usage(spend: str, kwh: str, *, samples: int = 30, hours: float = 24.0,
          sufficient: bool = True) -> dict:
    return {
        "spend_text": spend, "kwh_text": kwh, "samples": samples,
        "coverage_hours": hours, "window_hours": hours,
        "window_minutes": round(hours * 60.0, 1), "sufficient": sufficient,
    }


def fake_balance_points(end: str = "38.80"):
    """近 7 天余额曲线（脱敏演示数据，含一次充值回升）。

    终点必须等于这封邮件里的当前余额：给 0.20 元的「即将断电」邮件配一条
    收在 38.80 的曲线，预览自己就自相矛盾，视觉验收会被假数据带偏。
    """
    stamps = []
    amounts = []
    amount = 30.0
    for hour in range(0, 7 * 24, 3):
        moment = NOW - timedelta(days=7) + timedelta(hours=hour)
        amount -= 0.11 if 8 <= moment.hour <= 23 else 0.02
        if moment.day == 6 and moment.hour == 9:
            amount += 22.0
        stamps.append(moment)
        amounts.append(amount)
    target = Decimal(end)
    drift = amounts[-1] - float(target)
    points = [
        (moment, Decimal(f"{value - drift * index / max(len(amounts) - 1, 1):.2f}"))
        for index, (moment, value) in enumerate(zip(stamps, amounts))
    ]
    points.append((NOW, target))
    return points


def fake_series():
    """近 7 天日序列（脱敏演示数据，含一天断档）。"""
    from datetime import date

    from dezhi.stats import DayUsage

    days = []
    spends = ["3.20", "2.85", "4.10", None, "3.45", "2.60", "1.90"]
    for offset, spend in enumerate(spends):
        day = date(2026, 12, 3) + timedelta(days=offset)
        if spend is None:
            days.append(DayUsage(day, None, None, 2, 3.0, False, day == NOW.date(),
                                 False, 400.0))
            continue
        value = Decimal(spend)
        kwh = (value / PRICE).quantize(Decimal("0.01"))
        days.append(DayUsage(day, value, kwh, 46, 23.5, True, day == NOW.date(),
                             True, 35.0))
    return days


def level_decision(level: int, amount: str) -> AlertDecision:
    spec = LEVEL_BY_NUMBER[level]
    return AlertDecision(
        status="sent", reason=f"level_{level}", amount=Decimal(amount),
        threshold=float(LEVELS.threshold_of(level)), room_code=CODE, room_name=ROOM, at=NOW,
        kind=spec.kind, email=True, level=level,
    )


def digest(level: int = 1, *, amount: str = "1.76", **over) -> dict:
    """按当前余额推导上一次余额，保证预览数据自洽。

    旧版把 ``change.current`` 写死成 1.76，2/3/4 级邮件的余额是 0.85/0.20/0.00，
    于是「本次余额变化」与正文余额对不上——预览自己就违反了一致性，
    检查脚本会把这种假数据当成模板缺陷报出来。
    """
    current = Decimal(amount)
    previous = current + Decimal("0.09")
    average = Decimal("2.10")
    days, hours = estimate_runtime(current, average)
    base = {
        "level": LEVEL_BY_NUMBER[level],
        "threshold": LEVELS.threshold_of(level),
        "change": {
            "status": "ok", "previous": f"{previous:.2f}", "current": f"{current:.2f}",
            "delta": f"{(current - previous):.2f}",
            "previous_at": "2026-12-09T21:00:00+08:00", "recharged": False,
        },
        "today": {"kwh": "2.35", "spend": f"{Decimal('2.35') * PRICE:.2f}", "sufficient": True},
        "today_sufficient": True,
        "avg": {
            "value": str(average), "value_text": str(average), "kwh_text": f"{average / PRICE:.2f}",
            "valid_days": 6, "total_days": 7, "basis": "近 7 天日均（6 天有效数据）",
        },
        "usage": {"spend_text": "0.09", "kwh_text": "0.16", "samples": 3},
        "runtime": {"hours": hours, "days": days, "text": format_runtime(current, days, hours),
                    "basis": "近 7 天日均（6 天有效数据）"},
        "stale": False,
        "stale_reason": "",
        "charts": [],
        "chart_error": None,
        "device_no": DEVICE,
        "unit_price": "0.5500",
        "window_minutes": 65.0,
        "updated_at": NOW,
        "room_code": CODE,
        "room_name": ROOM,
    }
    base.update(over)
    return base


def daily_report() -> dict:
    return {
        "kind": "daily",
        "room": {"name": ROOM, "room_code": CODE, "device_id": DEVICE},
        "at": NOW.isoformat(timespec="seconds"),
        "balance": "38.80", "balance_text": "38.80", "unit_price": "0.5500",
        "usage": usage("1.90", "3.45", samples=46),
        "prev_usage": usage("2.60", "4.73", samples=44),
        "today": usage("1.62", "2.95", samples=21, hours=22.0),
        "today_start": NOW.replace(hour=0, minute=0, second=0).isoformat(),
        "delta_prev": "-0.70", "delta_prev_text": "-0.70", "delta_prev_pct": -26.9,
        "avg7": "3.03", "avg7_text": "3.03", "avg7_kwh": "5.51", "avg7_kwh_text": "5.51",
        "delta_avg7": "-1.13", "delta_avg7_text": "-1.13", "delta_avg7_pct": -37.3,
        "days_left": 12.8, "hours_left": 307.3,
        "runtime_text": "307.3 小时（12.8 天）",
    }


def weekly_report(hours=336) -> dict:
    from tempfile import TemporaryDirectory
    from dezhi.store import ReadingStore
    from dezhi.summary import build_weekly_summary

    with TemporaryDirectory() as folder:
        store = ReadingStore(Path(folder) / "demo.db")
        amount = Decimal("8.31")
        for i in range(hours + 1):
            when = NOW - timedelta(hours=i)
            store.save(reading(str(amount), when=when))
            cents = [6, 3, 9, 19][when.hour // 6] + (i * 7 % 11)
            amount += Decimal(cents + (5 if when.weekday() >= 5 else 0) + (2 if i >= 168 else 0)) / 100
        return build_weekly_summary(store, reading("8.31"), now=NOW)


def write(out: Path, name: str, subject: str, body: str, html: str, images) -> None:
    """落盘三份：原始 HTML（兼容性检查用）、浏览器预览版、纯文本。"""
    (out / f"{name}.html").write_text(html, encoding="utf-8")
    (out / "text").mkdir(exist_ok=True)
    (out / "text" / f"{name}.txt").write_text(
        f"主题：{subject}\n\n{body}\n", encoding="utf-8",
    )
    browser = html
    image_dir = out / "images" / name
    for cid, data in images or []:
        image_dir.mkdir(parents=True, exist_ok=True)
        (image_dir / f"{cid}.png").write_bytes(data)
        # 每封邮件独立存图，同一 CID 可以对应不同余额曲线。
        # 原始 .html 保持 cid: 不动，兼容性检查要校验的正是真实发送形态。
        browser = browser.replace(f'src="cid:{cid}"', f'src="images/{name}/{cid}.png"')
    (out / f"{name}.preview.html").write_text(browser, encoding="utf-8")
    print(f"  {name:22} | {subject}")


def build_cases() -> list[dict]:
    """同一批脱敏样本用于 HTML、MIME 和实发验收。"""
    charts = build_charts(fake_series())

    def alert_charts(end: str):
        balance = build_balance_chart(fake_balance_points(end))
        return [*charts, *([balance] if balance else [])]

    def mini_chart(end: str, *, drop: str = "3.47", recharged: bool = False):
        offsets = [Decimal(value) for value in ("1", ".94", ".86", ".69", ".64", ".42", ".24", ".14", "0")]
        start = NOW - timedelta(hours=24)
        anchor = Decimal("0.80" if recharged else end)
        points = [(start + timedelta(hours=3 * i), anchor + Decimal(drop) * offset)
                  for i, offset in enumerate(offsets)]
        if recharged:
            points[-1] = NOW, Decimal(end)
        return build_compact_balance_chart(points)

    cases: list[dict] = []

    def add(name: str, kind: str, result, images=None) -> None:
        if len(result) == 4:
            subject, body, html, inline_images = result
        else:
            subject, body, html = result
            inline_images = None
        # 日报 / 周报的 render_* 只返回 HTML（cid 引用），图片由调用方另传给
        # send(images=...)。漏传就会得到「HTML 有 cid、MIME 没图片」的破图邮件。
        payload = inline_images if inline_images is not None else (images or [])
        cases.append({
            "name": name, "kind": kind, "subject": subject,
            "body": body, "html": html, "images": list(payload),
        })

    levels = [
        ("01-level1-low", "四级预警 1 级（低余额）", "1.76"),
        ("02-level2-urgent", "四级预警 2 级（紧急）", "0.85"),
        ("03-level3-blackout", "四级预警 3 级（即将断电）", "0.20"),
        ("04-level4-exhausted", "四级预警 4 级（余额耗尽）", "0.00"),
    ]
    for level, (name, kind, amount) in enumerate(levels, start=1):
        add(name, kind, render_level_alert(
            reading(amount), {}, level_decision(level, amount),
            digest(level, amount=amount, charts=alert_charts(amount)), balance_chart=mini_chart(amount),
        ))
    recovered = AlertDecision(
        status="sent", reason="recharged", amount=Decimal("20.00"),
        threshold=float(LEVELS.recovery_threshold), room_code=CODE, room_name=ROOM, at=NOW,
        kind=KIND_RECOVERED, email=True, level=0,
    )
    add("05-recovered", "充值恢复通知", render_level_alert(
        reading("20.00"), {}, recovered,
        digest(1, amount="20.00", threshold=LEVELS.recovery_threshold, charts=alert_charts("20.00"), change={
            "status": "ok", "previous": "0.80", "current": "20.00",
            "delta": "19.20", "previous_at": "2026-12-09T20:00:00+08:00",
            "recharged": True,
        }), balance_chart=mini_chart("20.00", recharged=True),
    ))
    rate = HourlyRate(Decimal("0.50"), Decimal("0.50"), 60.0, "ok",
                      NOW - timedelta(hours=1), NOW)
    add("06-legacy-critical", "旧两级兜底告警", render_alert(
        reading("4.20"), {"alert": {"threshold": 10.0, "mail_threshold": 5.0}},
        level="critical", rate=rate, days_left=3.2, hours_left=76.8,
        balance_chart=mini_chart("4.20"),
    ))
    add("07-repeat", "低余额重复提醒", render_repeat(
        reading("2.50"), {"alert": {"repeat": {"threshold": 3.0}}},
        usage=usage("0.30", "0.55", samples=3, hours=1.08),
        days_left=1.7, hours_left=40.4,
        last_alert={"amount": "2.80", "at": NOW - timedelta(minutes=30),
                    "minutes": 30.0}, balance_chart=mini_chart("2.50"),
    ))
    spike_rate = HourlyRate(Decimal("4.50"), Decimal("4.50"), 60.0, "ok",
                            NOW - timedelta(hours=1), NOW)
    add("08-spike", "短时异常高耗", render_spike(
        reading("6.30"), {"alert": {"spike": {"threshold": 4.0}}}, spike_rate,
        baseline={"avg_daily": Decimal("1.92"), "days": 7},
        balance_chart=mini_chart("6.30", drop="5.80"),
    ))
    balance = mini_chart("38.80", drop="1.90")
    chart_tuples = [chart.as_tuple() for chart in charts]
    add("09-daily", "每日用电报告",
        render_daily_summary(daily_report(), charts=charts, balance_chart=balance), images=chart_tuples)
    from dezhi.charts import build_weekly_charts
    for name, hours in (("10-weekly", 336), ("10-weekly-partial", 103)):
        report = weekly_report(hours)
        weekly = build_weekly_charts(report["review"])
        add(name, "每周用电分析", render_weekly_summary(report, charts=weekly),
            images=[c.as_tuple() for c in weekly])
    add("11-auth-failure", "Token 失效提醒", render_auth_failure(
        AuthError(103, "请先登录", path="api/applet/user/bill/overview"),
        {"room": {"name": ROOM, "code": CODE, "device_id": DEVICE},
         "gateway": {"base_url": "https://example.invalid"}},
        when=NOW,
    ))
    add("12-self-test", "邮件通道自检", render_self_test(
        sender="demo-sender@qq.com", recipients=["demo-recipient@qq.com"], when=NOW,
    ))
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description="生成邮件预览")
    parser.add_argument("--out", default="dist/preview", help="输出目录")
    args = parser.parse_args()

    out = (ROOT / args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    print(f"输出目录：{out}")

    for case in build_cases():
        write(out, case["name"], case["subject"], case["body"], case["html"], case["images"])

    # 索引页
    names = sorted(
        p.stem for p in out.glob("*.html")
        if p.stem != "index" and not p.stem.endswith(".preview")
    )
    index = (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>邮件预览索引</title></head>"
        '<body style="font-family:-apple-system,Segoe UI,Microsoft YaHei,sans-serif;'
        'background:#f3f4f6;margin:0;padding:32px;">'
        '<div style="max-width:720px;margin:0 auto;background:#fff;border-radius:12px;'
        'padding:24px 28px;border:1px solid #e5e7eb;">'
        '<h1 style="margin:0 0 6px;font-size:20px;color:#111827;">德智用电 · 邮件预览</h1>'
        '<p style="margin:0 0 18px;color:#6b7280;font-size:13px;">'
        f"共 {len(names)} 类邮件，全部使用脱敏演示数据。</p>"
        + "".join(
            f'<div style="padding:10px 0;border-bottom:1px solid #eef0f3;">'
            f'<a href="{n}.preview.html" style="color:#2563eb;text-decoration:none;'
            f'font-size:14px;">{n}</a></div>'
            for n in names
        )
        + "</div></body></html>"
    )
    (out / "index.html").write_text(index, encoding="utf-8")
    print(f"\n共生成 {len(names)} 类邮件预览，索引页：{out / 'index.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
