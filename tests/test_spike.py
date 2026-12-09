"""短时高耗告警测试（v1.1.0 AC-6 / AC-8 / AC-9）。

策略：最近窗口费用速率 > 阈值才告警；默认突破静默（安全告警）；
冷却期内不重复；余额告警与高耗告警按 kind 各自去重，互不遮挡。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.alert import KIND_CRITICAL, KIND_LOW, KIND_SPIKE, AlertPolicy
from dezhi.models import BalanceReading, Room
from dezhi.stats import HourlyRate
from dezhi.store import ReadingStore

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))


def at(hour: int, minute: int = 0, day: int = 8) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=LOCAL)


def reading(amount="7.00", when: datetime | None = None, code: str | None = CODE):
    return BalanceReading(
        amount=Decimal(str(amount)),
        room=Room(room_code=code, name="1-101") if code else None,
        fetched_at=when or at(10),
    )


def make_cfg(
    *,
    enabled: bool = True,
    threshold: float = 4.0,
    cooldown: float = 2.0,
    ignore_quiet: bool = True,
    quiet: str = "23:00-07:00",
) -> dict:
    return {
        "alert": {
            "threshold": 10.0,
            "mail_threshold": 5.0,
            "quiet_hours": quiet,
            "defer_in_quiet": True,
            "min_interval_hours": 6,
            "spike": {
                "enabled": enabled,
                "threshold": threshold,
                "window_minutes": 60,
                "min_gap_minutes": 20,
                "max_gap_minutes": 90,
                "cooldown_hours": cooldown,
                "ignore_quiet_hours": ignore_quiet,
            },
        }
    }


def hourly(value="4.50", *, gap: float = 60.0, status: str = "ok",
           when: datetime | None = None) -> HourlyRate:
    moment = when or at(10)
    rate = Decimal(str(value)) if value is not None else None
    delta = rate if rate is not None else None
    return HourlyRate(
        rate=rate,
        delta=delta,
        gap_minutes=gap,
        status=status,
        prev_at=moment - timedelta(minutes=gap),
        at=moment,
    )


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "spike.db")


# --------------------------------------------------------------- 触发边界
def test_spike_triggers_above_threshold(store):
    policy = AlertPolicy(make_cfg(), store)
    decision = policy.check_spike(reading(), hourly("4.50"))

    assert decision is not None
    assert decision.status == "sent"
    assert decision.kind == KIND_SPIKE
    assert decision.reason == "hourly_spike"
    assert decision.email is True
    assert decision.threshold == 4.0

    line = decision.line()
    assert line.startswith("ALERT ")
    assert "kind=hourly_spike" in line
    assert "rate=4.50" in line
    assert "threshold=4.00" in line
    assert "gap=60m" in line


def test_spike_does_not_trigger_below_threshold(store):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.check_spike(reading(), hourly("3.50")) is None
    assert store.alerts(CODE, kind=KIND_SPIKE) == []


def test_spike_does_not_trigger_at_threshold(store):
    """阈值判定是「>」，等于 4.00 不告警。"""
    policy = AlertPolicy(make_cfg(), store)
    assert policy.check_spike(reading(), hourly("4.00")) is None


def test_spike_disabled_returns_none(store):
    policy = AlertPolicy(make_cfg(enabled=False), store)
    assert policy.check_spike(reading(), hourly("10.00")) is None
    assert store.alerts(CODE) == []


# ------------------------------------------------------------------ 冷却
def test_spike_no_cooldown_sends_every_time(store):
    """已取消冷却：每次超阈值都发，不再受 cooldown_hours 约束。"""
    policy = AlertPolicy(make_cfg(cooldown=2.0), store)

    first = policy.check_spike(reading(when=at(10)), hourly("4.50", when=at(10)))
    second = policy.check_spike(reading(when=at(11)), hourly("4.50", when=at(11)))

    assert first is not None and first.status == "sent"
    assert second is not None and second.status == "sent"
    assert len(store.alerts(CODE, kind=KIND_SPIKE)) == 2


def test_spike_alerts_again_after_cooldown(store):
    policy = AlertPolicy(make_cfg(cooldown=2.0), store)

    policy.check_spike(reading(when=at(10)), hourly("4.50", when=at(10)))
    later = policy.check_spike(reading(when=at(12, 30)), hourly("4.50", when=at(12, 30)))

    assert later is not None and later.status == "sent"
    assert len(store.alerts(CODE, kind=KIND_SPIKE)) == 2


def test_legacy_cooldown_key_is_ignored(store):
    """配置里残留 cooldown_hours 也会被忽略，不再拦截发送。"""
    policy = AlertPolicy(make_cfg(cooldown=999.0), store)
    policy.check_spike(reading(when=at(10)), hourly("4.50", when=at(10)))
    second = policy.check_spike(reading(when=at(10, 5)), hourly("4.50", when=at(10, 5)))
    assert second is not None and second.status == "sent"


# ------------------------------------------------------------------ 静默
def test_spike_breaks_quiet_hours_by_default(store):
    policy = AlertPolicy(make_cfg(ignore_quiet=True), store)
    decision = policy.check_spike(reading(when=at(23, 30)), hourly("4.50", when=at(23, 30)))

    assert decision is not None and decision.status == "sent"
    assert decision.email is True


def test_spike_respects_quiet_hours_when_configured(store):
    policy = AlertPolicy(make_cfg(ignore_quiet=False), store)
    decision = policy.check_spike(reading(when=at(23, 30)), hourly("4.50", when=at(23, 30)))

    assert decision is not None
    assert decision.status == "suppressed"
    assert decision.reason == "quiet_hours"
    assert store.alerts(CODE, kind=KIND_SPIKE) == []


# --------------------------------------------------------------- 数据可用性
@pytest.mark.parametrize("status", ["stale", "too_close", "recharge", "insufficient_data"])
def test_spike_skips_unusable_rate(store, status):
    policy = AlertPolicy(make_cfg(), store)
    rate = HourlyRate(None, None, 120.0, status)
    assert policy.check_spike(reading(), rate) is None


def test_spike_skips_when_room_missing(store):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.check_spike(reading(code=None), hourly("9.00")) is None


# --------------------------------------------------- 与余额告警互不遮挡
def test_balance_alert_does_not_block_spike(store):
    policy = AlertPolicy(make_cfg(), store)
    store.add_alert(
        CODE, "9.50", status="sent", reason="below_threshold",
        kind=KIND_LOW, created_at=at(10), sent_at=at(10),
    )

    decision = policy.check_spike(reading(when=at(10, 30)), hourly("4.50", when=at(10, 30)))

    assert decision is not None and decision.status == "sent", "余额预警不应挡住高耗告警"


def test_spike_does_not_block_balance_alert(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.check_spike(reading(when=at(10)), hourly("4.50", when=at(10)))

    decisions = policy.process(reading(amount="9.50", when=at(11)))
    balance = [d for d in decisions if d.kind in (KIND_LOW, KIND_CRITICAL)]

    assert len(balance) == 1
    assert balance[0].status == "sent", "高耗告警不应挡住余额告警"
    assert balance[0].kind == KIND_LOW


def test_spike_detail_persisted_for_review(store):
    policy = AlertPolicy(make_cfg(), store)
    policy.check_spike(reading(when=at(10)), hourly("4.50", when=at(10)))

    row = store.alerts(CODE, kind=KIND_SPIKE)[0]
    detail = json.loads(row["detail"])

    assert row["amount"] == "4.50"
    assert detail["status"] == "ok"
    assert detail["rate"] == "4.50"
    assert detail["gap_minutes"] == 60.0
    assert detail["prev_at"] == "2026-12-08T09:00:00+08:00"
