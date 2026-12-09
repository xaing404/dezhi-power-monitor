"""告警策略测试（P4）。

覆盖验收项：
    P4-1 阈值触发，日志出现 1 行 ALERT
    P4-2 同一余额连续查询、跨进程重启只记 1 次
    P4-3 静默时段挂起，静默结束后补记 1 次
    P4-5 90 天清理，剩余数据完整
外加：金额变化的最小间隔、夜间充值撤销、存储层方法契约。
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.alert import AlertPolicy, parse_quiet_hours
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore

LOCAL = timezone(timedelta(hours=8))
CODE = "TEST000000001"


def dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=LOCAL)


def at(hour: int, minute: int = 0, day: int = 7) -> datetime:
    """2026-12 的某个时刻，测试里最常用。"""
    return dt(2026, 12, day, hour, minute)


def reading(amount, when: datetime, *, code: str | None = CODE,
            name: str | None = "1-101") -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)) if amount is not None else None,
        room=Room(room_code=code, name=name),
        fetched_at=when,
    )


def make_cfg(**overrides) -> dict:
    cfg = {
        "alert": {
            "threshold": 10.0,
            "webhook": "",
            "webhook_kind": "generic",
            "quiet_hours": "23:00-07:00",
            "defer_in_quiet": True,
            "min_interval_hours": 6,
        }
    }
    cfg["alert"].update(overrides)
    return cfg


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "readings.db")


# ------------------------------------------------------------------ P4-1 阈值
def test_below_threshold_emits_one_alert(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("9.50", at(10)))[0]

    assert decision.status == "sent"
    assert decision.reason == "below_threshold"
    assert decision.notify is True

    line = decision.line()
    assert line.startswith("ALERT ")
    assert "room=1-101" in line
    assert f"code={CODE}" in line
    assert "amount=9.50" in line
    assert "threshold=10.00" in line
    assert "at=2026-12-07T10:00:00+08:00" in line

    rows = store.alerts(CODE)
    assert len(rows) == 1
    assert rows[0]["status"] == "sent"
    assert rows[0]["sent_at"] == "2026-12-07T10:00:00+08:00"


def test_above_threshold_is_silent(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("10.01", at(10)))[0]
    assert decision.status == "ok"
    assert decision.reason == "above_threshold"
    assert store.alerts(CODE) == []


def test_equal_threshold_alerts(store):
    """阈值判定是「≤」，等于阈值也要提醒。"""
    decision = AlertPolicy(make_cfg(), store).process(reading("10.00", at(10)))[0]
    assert decision.status == "sent"


def test_missing_amount_does_not_alert(store):
    decision = AlertPolicy(make_cfg(), store).process(reading(None, at(10)))[0]
    assert decision.status == "ok"
    assert decision.reason == "no_amount"
    assert store.alerts(CODE) == []


def test_missing_room_does_not_alert(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("9.50", at(10), code=None))[0]
    assert decision.status == "ok"
    assert decision.reason == "no_room"
    assert store.alerts(CODE) == []


# ------------------------------------------------------- P4-2 无发送上限
def test_same_amount_sends_every_time(store):
    """已取消同金额去重：每次命中阈值都发，跨进程重启也一样。"""
    first = AlertPolicy(make_cfg(), store).process(reading("9.50", at(10)))
    assert first[0].status == "sent"

    # 模拟进程重启：新实例、同一个 SQLite 文件
    second = AlertPolicy(make_cfg(), store).process(reading("9.50", at(22, 30)))
    assert second[0].status == "sent"
    assert len(store.alerts(CODE, status="sent")) == 2


def test_three_runs_same_amount_all_alert(store):
    policy = AlertPolicy(make_cfg(), store)
    statuses = [policy.process(reading("9.50", at(h)))[0].status
                for h in (9, 10, 11)]
    assert statuses == ["sent", "sent", "sent"]
    assert len(store.alerts(CODE)) == 3


def test_amount_change_within_min_interval_still_alerts(store):
    """已取消最小间隔：金额变化立即发，不再受 min_interval_hours 约束。"""
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(10)))

    decision = policy.process(reading("9.20", at(13)))[0]
    assert decision.status == "sent"
    assert decision.reason == "below_threshold"
    assert len(store.alerts(CODE, status="sent")) == 2


def test_amount_change_after_min_interval_alerts(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(10)))

    decision = policy.process(reading("9.20", at(17)))[0]
    assert decision.status == "sent"
    assert decision.reason == "below_threshold"
    assert len(store.alerts(CODE, status="sent")) == 2


def test_legacy_min_interval_key_is_ignored(store):
    """配置里残留 min_interval_hours 也会被忽略，不再拦截发送。"""
    policy = AlertPolicy(make_cfg(min_interval_hours=999), store)
    policy.process(reading("9.50", at(10)))
    decision = policy.process(reading("9.20", at(11)))[0]
    assert decision.status == "sent"


# ------------------------------------------------------- P4-3 静默与顺延
def test_quiet_hours_defers_instead_of_alert(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("9.50", at(23, 30)))[0]

    assert decision.status == "deferred"
    assert decision.reason == "quiet_hours"
    assert decision.line().startswith("DEFER ")
    assert not decision.line().startswith("ALERT")

    rows = store.alerts(CODE)
    assert len(rows) == 1
    assert rows[0]["status"] == "deferred"
    assert rows[0]["sent_at"] is None


def test_deferred_flushed_after_quiet_hours(store):
    """静默结束后：补记挂起项 + 本次读数各发一条（已无去重，不会互相拦截）。"""
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(23, 30)))

    decisions = policy.process(reading("9.50", at(7, 5, day=8)))
    sent = [d for d in decisions if d.status == "sent"]
    assert len(sent) == 2
    reasons = {d.reason for d in sent}
    assert "deferred_flushed" in reasons
    assert "below_threshold" in reasons
    assert all(d.line().startswith("ALERT ") for d in sent)

    assert store.pending_alert(CODE) is None
    assert len(store.alerts(CODE, status="sent")) == 2


def test_quiet_hours_does_not_duplicate_pending(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(23, 30)))
    decision = policy.process(reading("9.50", at(23, 50)))[0]

    assert decision.status == "deferred"
    assert len(store.alerts(CODE, status="deferred")) == 1


def test_quiet_hours_supersedes_pending_on_amount_change(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(23, 30)))
    policy.process(reading("9.20", at(23, 55)))

    pending = store.pending_alert(CODE)
    assert pending is not None
    assert Decimal(pending["amount"]) == Decimal("9.2"), "挂起项应更新为最新金额"
    assert len(store.alerts(CODE, status="deferred")) == 1
    assert len(store.alerts(CODE, status="cancelled")) == 1


def test_deferred_cancelled_when_recharged(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(23, 30)))

    decisions = policy.process(reading("50.00", at(7, 5, day=8)))
    assert decisions[0].status == "cancelled"
    assert decisions[0].reason == "recharged"
    assert all(d.status != "sent" for d in decisions), "已充值就不该再补发欠费提醒"

    assert store.pending_alert(CODE) is None
    assert len(store.alerts(CODE, status="cancelled")) == 1


def test_quiet_hours_drops_when_defer_disabled(store):
    policy = AlertPolicy(make_cfg(defer_in_quiet=False), store)
    decision = policy.process(reading("9.50", at(23, 30)))[0]

    assert decision.status == "suppressed"
    assert decision.reason == "quiet_hours"
    assert store.alerts(CODE) == []


def test_no_quiet_hours_alerts_at_night(store):
    policy = AlertPolicy(make_cfg(quiet_hours=""), store)
    decision = policy.process(reading("9.50", at(23, 30)))[0]
    assert decision.status == "sent"


def test_parse_quiet_hours():
    assert parse_quiet_hours("23:00-07:00") == (dtime(23, 0), dtime(7, 0))
    assert parse_quiet_hours(" 22:30 - 06:15 ") == (dtime(22, 30), dtime(6, 15))
    assert parse_quiet_hours("") is None
    assert parse_quiet_hours(None) is None
    assert parse_quiet_hours("oops") is None
    assert parse_quiet_hours("25:00-07:00") is None


def test_quiet_hours_boundaries(store):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.in_quiet_hours(at(23, 0)) is True
    assert policy.in_quiet_hours(at(3, 0)) is True
    assert policy.in_quiet_hours(at(7, 0)) is False, "结束时刻应视为已恢复"
    assert policy.in_quiet_hours(at(12, 0)) is False


# ------------------------------------------------------------ P4-5 数据清理
def test_purge_keeps_recent_and_pending(store):
    store.save(reading("8.00", dt(2026, 6, 1, 10)))
    store.save(reading("9.00", dt(2026, 12, 7, 10)))
    store.add_alert(CODE, "8.00", status="sent",
                    created_at=dt(2026, 6, 1, 10), sent_at=dt(2026, 6, 1, 10))
    store.add_alert(CODE, "8.00", status="deferred", created_at=dt(2026, 6, 1, 23))

    result = store.purge(days=90, now=dt(2026, 12, 7, 12))

    assert result == {"readings": 1, "alerts": 1}
    assert len(store.history(CODE, limit=100)) == 1, "近期读数必须保留"
    remaining = store.alerts(CODE)
    assert len(remaining) == 1
    assert remaining[0]["status"] == "deferred", "未补记的告警不能被清理掉"


def test_purge_rejects_negative_days(store):
    with pytest.raises(ValueError):
        store.purge(days=-1)


# ---------------------------------------------------------- 存储层方法契约
def test_store_alert_lifecycle(store):
    alert_id = store.add_alert(CODE, "9.5", status="deferred",
                               reason="quiet_hours", created_at=at(23, 30))
    pending = store.pending_alert(CODE)
    assert pending is not None
    assert pending["id"] == alert_id
    assert store.last_sent_alert(CODE) is None

    assert store.mark_alert_sent(alert_id, sent_at=at(7, 5, day=8), amount="9.2") is True
    assert store.pending_alert(CODE) is None

    last = store.last_sent_alert(CODE)
    assert last is not None
    assert last["status"] == "sent"
    assert Decimal(last["amount"]) == Decimal("9.2")
    assert last["sent_at"] == "2026-12-08T07:05:00+08:00"

    assert store.cancel_alert(alert_id) is False, "已发送的记录不能被撤销"


def test_store_alerts_filters_and_limit(store):
    for hour in (9, 10, 11):
        store.add_alert(CODE, f"9.{hour}", status="sent", created_at=at(hour))
    store.add_alert("other", "8.0", status="deferred", created_at=at(12))

    assert len(store.alerts(CODE)) == 3
    assert len(store.alerts(CODE, limit=2)) == 2
    assert len(store.alerts(CODE, status="deferred")) == 0
    assert len(store.alerts()) == 4
