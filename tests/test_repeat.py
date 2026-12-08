"""低余额高频提醒测试（3 元档）。

策略：余额 ≤3 元时接管余额判定，每 30 分钟发一封，不受金额变化与静默期约束；
余额回升到 3 元以上后恢复原两级；接管期间作废原两级的静默挂起项。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.alert import KIND_CRITICAL, KIND_LOW, KIND_REPEAT, AlertPolicy
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))


def at(hour: int, minute: int = 0, day: int = 7) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=LOCAL)


def reading(amount, when: datetime, *, code: str | None = CODE) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)) if amount is not None else None,
        room=Room(room_code=code, name="1-101") if code else None,
        fetched_at=when,
    )


def make_cfg(**repeat) -> dict:
    cfg = {
        "alert": {
            "threshold": 10.0,
            "mail_threshold": 5.0,
            "quiet_hours": "23:00-07:00",
            "defer_in_quiet": True,
            "min_interval_hours": 6,
            "repeat": {
                "enabled": True,
                "threshold": 3.0,
                "interval_minutes": 30,
                "ignore_quiet_hours": True,
            },
        }
    }
    cfg["alert"]["repeat"].update(repeat)
    return cfg


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "repeat.db")


# ------------------------------------------------------------------ 触发边界
def test_repeat_triggers_at_threshold(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("3.00", at(10)))[0]

    assert decision.status == "sent"
    assert decision.kind == KIND_REPEAT
    assert decision.reason == "repeat_low"
    assert decision.email is True
    assert decision.threshold == 3.0
    assert decision.line().startswith("ALERT ")
    assert "kind=balance_repeat" in decision.line()
    assert "amount=3.00" in decision.line()

    rows = store.alerts(CODE, kind=KIND_REPEAT)
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail"])
    assert detail["interval_minutes"] == 30.0


def test_above_repeat_threshold_falls_back_to_critical(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("3.01", at(10)))[0]

    assert decision.status == "sent"
    assert decision.kind == KIND_CRITICAL
    assert decision.email is True
    assert store.alerts(CODE, kind=KIND_REPEAT) == []


def test_repeat_is_immediate_then_waits_30_minutes(store):
    policy = AlertPolicy(make_cfg(), store)

    first = policy.process(reading("2.90", at(10, 0)))[0]
    early = policy.process(reading("2.80", at(10, 29)))[0]
    due = policy.process(reading("2.70", at(10, 30)))[0]

    assert first.status == "sent"
    assert early.status == "suppressed"
    assert early.reason == "repeat_interval"
    assert due.status == "sent"
    assert len(store.alerts(CODE, kind=KIND_REPEAT, status="sent")) == 2


def test_repeat_ignores_amount_change_inside_interval(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("2.90", at(10, 0)))

    decision = policy.process(reading("1.20", at(10, 10)))[0]
    assert decision.status == "suppressed"
    assert decision.reason == "repeat_interval"
    assert len(store.alerts(CODE, kind=KIND_REPEAT)) == 1


def test_repeat_survives_restart(store):
    AlertPolicy(make_cfg(), store).process(reading("2.90", at(10, 0)))

    restarted = AlertPolicy(make_cfg(), store).process(reading("2.90", at(10, 10)))[0]
    assert restarted.status == "suppressed"
    assert restarted.reason == "repeat_interval"
    assert len(store.alerts(CODE, kind=KIND_REPEAT)) == 1


# ------------------------------------------------------------------ 静默
def test_repeat_breaks_quiet_hours_by_default(store):
    decision = AlertPolicy(make_cfg(), store).process(reading("2.50", at(23, 30)))[0]

    assert decision.status == "sent"
    assert decision.email is True
    assert len(store.alerts(CODE, kind=KIND_REPEAT)) == 1


def test_repeat_respects_quiet_when_configured(store):
    cfg = make_cfg(ignore_quiet_hours=False)
    decision = AlertPolicy(cfg, store).process(reading("2.50", at(23, 30)))[0]

    assert decision.status == "suppressed"
    assert decision.reason == "quiet_hours"
    assert store.alerts(CODE, kind=KIND_REPEAT) == []


# ------------------------------------------------------------------ 接管与恢复
def test_repeat_cancels_pending_lower_tier(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("9.50", at(23, 30)))  # 静默期挂起 10 元预警

    decision = policy.process(reading("2.50", at(23, 40)))[0]

    assert decision.status == "sent"
    assert decision.kind == KIND_REPEAT
    assert store.pending_alert(CODE, KIND_LOW) is None
    cancelled = store.alerts(CODE, status="cancelled")
    assert len(cancelled) == 1
    assert cancelled[0]["reason"] == "superseded_by_repeat"


def test_repeat_stops_after_recovery(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading("2.50", at(10, 0)))

    recovered = policy.process(reading("5.50", at(10, 30)))[0]

    # 已回到 3 元以上：不再重复提醒，但 10 元档仅日志预警仍按原规则生效
    assert recovered.status == "sent"
    assert recovered.kind == KIND_LOW
    assert recovered.email is False
    assert len(store.alerts(CODE, kind=KIND_REPEAT)) == 1


def test_repeat_disabled_falls_back_to_critical(store):
    policy = AlertPolicy(make_cfg(enabled=False), store)
    decision = policy.process(reading("2.50", at(10)))[0]

    assert decision.kind == KIND_CRITICAL
    assert decision.email is True
    assert store.alerts(CODE, kind=KIND_REPEAT) == []


def test_repeat_skips_missing_amount_and_room(store):
    policy = AlertPolicy(make_cfg(), store)

    no_amount = policy.process(reading(None, at(10)))[0]
    no_room = policy.process(reading("2.50", at(10), code=None))[0]

    assert no_amount.status == "ok"
    assert no_amount.reason == "no_amount"
    assert no_room.status == "ok"
    assert no_room.reason == "no_room"
    assert store.alerts(CODE, kind=KIND_REPEAT) == []
