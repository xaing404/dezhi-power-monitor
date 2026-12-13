from datetime import datetime, timedelta, timezone
from decimal import Decimal

from dezhi.models import BalanceReading, Room
from dezhi.notify import render_weekly_summary
from dezhi.store import ReadingStore
from dezhi.summary import build_weekly_summary

END = datetime(2026, 12, 13, 22, tzinfo=timezone(timedelta(hours=8)))


def sample(tmp_path, hours, *, recharge=False, missing=(), balance="5"):
    store = ReadingStore(tmp_path / "review.db")
    for i in range(hours, -1, -1):
        if i in missing:
            continue
        amount = Decimal(balance) + Decimal("0.10") * (min(i, 168) + 2 * max(i - 168, 0))
        if recharge and i >= 3:
            amount -= 4
        reading = BalanceReading(room=Room(room_code="demo"), amount=amount,
                                 fetched_at=END - timedelta(hours=i))
        store.save(reading)
    return build_weekly_summary(store, reading, now=END)


def test_weekly_pairs_and_shortfall(tmp_path):
    report = sample(tmp_path, 336)
    assert "review" in report
    data = report["review"]
    assert data["daily"] == ["2.40"] * 7
    assert data["prior"] == ["4.80"] * 7
    assert data["slots"] == ["4.20"] * 4
    assert data["weekday"] == data["weekend"] == "2.40"
    assert data["budget"] == "16.80" and data["shortfall"] == "11.80"
    assert data["heat"] == [["0.10"] * 24 for _ in range(7)]
    _, body, html = render_weekly_summary(report)
    for text in (body, html.replace("&nbsp;", " ")):
        assert text.index("近 7 天累计电费") < text.index("当前电费余额")
        assert "11.80" in text and "近 7 天读数" not in text


def test_partial_week_does_not_fake_totals_or_zero(tmp_path):
    report = sample(tmp_path, 96, recharge=True, missing=(12, 13, 14))
    _, body, html = render_weekly_summary(report)
    for text in (body, html.replace("&nbsp;", " ")):
        assert text.count("126 小时") == 1
        assert "数据不足" not in text and "环比" not in text
        assert "资金缺口" not in text and "每日消费" in text
    data = report["review"]
    assert data["daily"][:3] == [None] * 3
    assert data["heat"][-1][-3] is None
    assert data["heat"][-1][-13] is None
    assert data["budget"] is None


def test_week_charts_are_inline_and_optional(tmp_path):
    import cli
    report = sample(tmp_path, 168, balance="30")
    assert hasattr(cli, "_weekly_charts")
    charts, error = cli._weekly_charts({}, report)
    assert not error and [c.cid for c in charts] == ["week_days", "week_heat"]
    _, body, html = render_weekly_summary(report, charts=charts)
    assert all(c.data.startswith(b"\x89PNG") and "cid:" + c.cid in html for c in charts)
    assert "环比" not in body and "0.00 元" in body
    assert cli._weekly_charts({"stats": {"charts": {"enabled": False}}}, report) == ([], None)



def test_zero_cost_is_observed_and_no_future_leak(tmp_path):
    store = ReadingStore(tmp_path / "zero.db")
    for i in range(-1, 169):
        row = BalanceReading(room=Room(room_code="demo"), amount=Decimal(10 if i >= 0 else 1),
                             fetched_at=END - timedelta(hours=i))
        store.save(row)
    report = build_weekly_summary(store, row, now=END)
    assert report["review"]["budget"] == "0.00"
    assert report["review"]["heat"][-1][-1] == "0.00"
    assert report["review"]["slots"] == ["0.00"] * 4
