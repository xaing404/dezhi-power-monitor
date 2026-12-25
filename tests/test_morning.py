from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import cli
from dezhi import notify, summary
from dezhi.config import DEFAULTS
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore

END = datetime(2026, 12, 14, 9, 30, tzinfo=timezone(timedelta(hours=8)))


def point(at, amount, price="0.50"):
    return BalanceReading(room=Room(room_code="TEST", name="示例"), amount=Decimal(amount),
                          fetched_at=at, unit_price=Decimal(price) if price else None)


def test_schedule_and_single_delivery(tmp_path):
    store = ReadingStore(tmp_path / "test.db")
    before = (END - timedelta(seconds=1)).astimezone(timezone.utc)
    assert summary.next_summary_wake(DEFAULTS, before) == END
    assert not summary.due_summaries(DEFAULTS, before, store)
    assert summary.due_summaries(DEFAULTS, END, store) == ["morning"]
    assert not summary.due_summaries(DEFAULTS, END.replace(hour=12), store)
    assert not summary.due_summaries({"stats": {"morning_summary": {"enabled": False}}}, END, store)
    sent = []
    notifier = SimpleNamespace(readiness=lambda: (True, ""), send=lambda *args, **kw: sent.append(args))
    svc = SimpleNamespace(store=store, notifier=notifier,
                          notifier_for=lambda kind: notifier)
    for delay in (15, 30):
        cli._maybe_summaries(svc, DEFAULTS, point(END + timedelta(minutes=delay), "12"))
    assert len(sent) == 1 and "晨报" in sent[0][0]
    assert summary.due_summaries(DEFAULTS, END.replace(hour=22), store) == ["daily"]
    assert summary.due_summaries(DEFAULTS, END + timedelta(days=1), store) == ["morning"]


def test_delayed_report_clips_at_half_hour(tmp_path):
    store = ReadingStore(tmp_path / "test.db")
    for day, rate in [(1, "0.05"), (0, "0.10")]:
        for i in range(25):
            last = point(END - timedelta(days=day, minutes=(23-i)*30), 30 - i*Decimal(rate))
            store.save(last)
    report = summary.build_summary("morning", store, last, cfg=DEFAULTS)
    assert report["usage"]["coverage_seconds"] == 41400
    assert report["usage"]["kwh_text"] == "4.60"
    assert report["delta_prev_text"] == "+1.15"
    assert len(report["segments"]) == 3
    for text in notify.render_morning_summary(report)[1:]:
        for value in ("22:00", "09:30", "4.60", "2.30", "+1.15", "27.60"):
            assert value in text


def test_sparse_and_missing_price(tmp_path):
    store = ReadingStore(tmp_path / "test.db")
    for i in range(24):
        last = point(END - timedelta(minutes=(23-i)*30), 30 - i*Decimal("0.10"), None)
        store.save(last)
        if i == 1:
            sparse = summary.build_summary("morning", store, point(END, "29"), cfg=DEFAULTS)
            for text in notify.render_morning_summary(sparse)[1:]:
                assert "数据不足" in text and "0.10 元" not in text
    report = summary.build_summary("morning", store, last, cfg=DEFAULTS)
    for text in notify.render_morning_summary(report)[1:]:
        assert "电价缺失" in text and "2.30" in text
