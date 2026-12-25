"""四级余额预警：等级映射、升级、去重、恢复与配置校验。

对应需求二的 7 条逻辑要求与第八节的验收场景。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.alert import KIND_REPEAT, AlertPolicy
from dezhi.errors import ConfigError
from dezhi.levels import KIND_RECOVERED, load_level_config, notified_level
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore

CODE = "TEST000000001"
LOCAL = timezone(timedelta(hours=8))


def at(hour: int = 12, minute: int = 0, day: int = 8) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=LOCAL)


def reading(amount, when: datetime | None = None, *, code: str = CODE) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)) if amount is not None else None,
        room=Room(room_code=code, name="1-101"),
        fetched_at=when or at(),
    )


def make_cfg(**over) -> dict:
    levels = {
        "enabled": True,
        "low": 3.0,
        "urgent": 1.0,
        "blackout": 0.3,
        "exhausted": 0.0,
        "recovery_threshold": 5.0,
        "recovery_enabled": True,
        "repeat_interval_minutes": 0,
        "ignore_quiet_hours": True,
        "stale_after_minutes": 180,
    }
    levels.update(over)
    return {
        "alert": {
            "threshold": 10.0,
            "mail_threshold": 5.0,
            "quiet_hours": "",
            "levels": levels,
        }
    }


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "levels.db")


# --------------------------------------------------------------- 等级映射
@pytest.mark.parametrize(
    "amount,level",
    [
        (5.00, None),   # 安全区
        (3.01, None),
        (3.00, 1),      # 边界：≤ 3.00
        (2.00, 1),
        (1.01, 1),
        (1.00, 2),      # 边界：≤ 1.00
        (0.80, 2),
        (0.31, 2),
        (0.30, 3),      # 边界：≤ 0.30
        (0.20, 3),
        (0.01, 3),
        (0.00, 4),      # 边界：≤ 0.00
        (-0.10, 4),     # 负数余额按耗尽处理
    ],
)
def test_level_mapping(amount, level):
    cfg = load_level_config(make_cfg()["alert"])
    hit = cfg.hit(Decimal(str(amount)))
    assert (hit.level if hit else None) == level


def test_single_reading_hits_only_highest_level(store):
    """0.20 元只能得到 3 级，不能同时触发 1、2 级。"""
    policy = AlertPolicy(make_cfg(), store)
    decisions = policy.process(reading(0.20))
    assert len(decisions) == 1
    assert decisions[0].level == 3
    assert decisions[0].kind == "balance_level_3"


# --------------------------------------------------------------- 发送逻辑
def test_above_threshold_no_alert(store):
    policy = AlertPolicy(make_cfg(), store)
    decision = policy.process(reading(5.0))[0]
    assert decision.status == "ok"
    assert decision.level is None


@pytest.mark.parametrize("amount,level", [(2.0, 1), (0.8, 2), (0.2, 3), (-0.1, 4)])
def test_each_level_sends_once(store, amount, level):
    policy = AlertPolicy(make_cfg(), store)
    decision = policy.process(reading(amount))[0]
    assert decision.status == "sent"
    assert decision.email is True
    assert decision.level == level
    assert f"level={level}" in decision.line()


def test_low_repeat_boundary_survives_restart(store):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading("3.00", at()))[0].notify
    restarted = AlertPolicy(make_cfg(), ReadingStore(store.path))
    for seconds in (0, 1800, 7200, 14400, 19800, 21599):
        blocked = restarted.process(reading("1.01", at() + timedelta(seconds=seconds)))[0]
        assert not blocked.notify and not blocked.email and blocked.alert_id is None
        assert blocked.reason == "low_repeat_interval"
    assert len(store.alerts(CODE)) == 1
    assert restarted.process(reading(2, at(18)))[0].reason == "level_repeat"
    assert not restarted.process(reading(2, at(19)))[0].notify
    assert restarted.process(reading(2, at(0, day=9)))[0].notify


@pytest.mark.parametrize("amount", ["0.30", "0.00"])
def test_critical_tiers_log_but_do_not_mail_identical_balance(store, amount):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(2, at()))[0].notify
    assert policy.process(reading(amount, at(12, 1)))[0].reason == "level_upgrade"
    again = policy.process(reading(amount, at(12, 2)))[0]
    assert again.notify and not again.email and again.reason == "level_repeat"
    assert store.delivery_states(again.alert_id) == {"email": "skipped", "webhook": "pending"}


def test_urgent_repeat_boundary_survives_restart(store):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading("1.00", at()))[0].notify
    restarted = AlertPolicy(make_cfg(), ReadingStore(store.path))
    for seconds in (0, 1200, 2400, 3599):
        blocked = restarted.process(reading("0.31", at() + timedelta(seconds=seconds)))[0]
        assert not blocked.notify and not blocked.email and blocked.alert_id is None
        assert blocked.reason == "urgent_repeat_interval"
    assert len(store.alerts(CODE)) == 1
    assert restarted.process(reading("0.50", at(13)))[0].notify
    assert not restarted.process(reading("0.70", at(13, 40)))[0].notify
    assert restarted.process(reading("0.60", at(14)))[0].notify


def test_urgent_cooldown_does_not_block_level_transitions(store):
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(2, at()))[0].notify
    assert policy.process(reading("1.00", at(12, 1)))[0].reason == "level_upgrade"
    assert not policy.process(reading("0.31", at(12, 2)))[0].notify
    assert policy.process(reading("0.30", at(12, 3)))[0].reason == "level_upgrade"
    assert policy.process(reading("0.30", at(12, 4)))[0].notify
    assert policy.process(reading("0.00", at(12, 5)))[0].reason == "level_upgrade"
    assert policy.process(reading("0.00", at(12, 6)))[0].notify
    assert policy.process(reading("0.80", at(12, 7)))[0].reason == "level_downgrade"
    assert not policy.process(reading("0.31", at(12, 8)))[0].notify
    assert policy.process(reading(5, at(12, 9)))[0].kind == KIND_RECOVERED
    assert policy.process(reading("0.70", at(12, 10)))[0].notify


def test_urgent_interval_can_be_disabled_without_disabling_low(store):
    policy = AlertPolicy(make_cfg(urgent_repeat_interval_minutes=0), store)
    assert policy.process(reading(2, at()))[0].notify
    assert not policy.process(reading(2, at(12, 20)))[0].notify
    assert policy.process(reading("1.00", at(12, 40)))[0].notify
    assert policy.process(reading("0.31", at(12, 59)))[0].notify


@pytest.mark.parametrize("enabled", [True, False])
def test_low_repeat_resets_on_recovery(store, enabled):
    policy = AlertPolicy(make_cfg(recovery_enabled=enabled), store)
    assert policy.process(reading(2, at()))[0].notify
    policy.process(reading(5, at(12, 15)))
    again = policy.process(reading(2, at(12, 30)))[0]
    assert again.notify and again.email
    assert not policy.process(reading(1.9, at(12, 31)))[0].notify


def test_low_repeat_is_configurable(store):
    policy = AlertPolicy(make_cfg(low_repeat_interval_minutes=15), store)
    assert policy.process(reading(2, at()))[0].notify
    assert not policy.process(reading(2, at(12, 14)))[0].notify
    assert policy.process(reading(2, at(12, 15)))[0].notify


@pytest.mark.parametrize("field", ["low_repeat_interval_minutes", "urgent_repeat_interval_minutes"])
@pytest.mark.parametrize("bad", [-1, "NaN", "inf", "oops", True, None])
def test_invalid_repeat_interval_fails_at_startup(field, bad):
    with pytest.raises(ConfigError, match=field):
        load_level_config({"levels": {field: bad}})


def test_concurrent_low_readings_claim_one_notice(store):
    from concurrent.futures import ThreadPoolExecutor

    def check(_):
        return AlertPolicy(make_cfg(), store).process(reading(2, at()))[0].notify

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(check, range(8))) == 1
    assert len(store.alerts(CODE)) == 1


def test_direct_drop_sends_only_highest_level(store):
    """5 元 → 0.2 元：只发 3 级，不补发 1、2 级（需求 2.2.3）。"""
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(5.0, at(12, 0)))[0].status == "ok"
    decisions = policy.process(reading(0.2, at(13, 0)))
    assert len(decisions) == 1
    assert decisions[0].level == 3
    assert decisions[0].reason == "level_3"


def test_escalation_sends_new_notice(store):
    """0.8 → 0.2：等级升高，允许发送升级通知（需求 2.2.5）。"""
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(0.8, at(12, 0)))[0].level == 2
    upgraded = policy.process(reading(0.2, at(13, 0)))[0]
    assert upgraded.status == "sent"
    assert upgraded.level == 3
    assert upgraded.reason == "level_upgrade"


def test_partial_recharge_sends_downgrade(store):
    """已取消降级抑制：部分充值（0.8 → 1.5）照发当前等级，状态仍照常更新。"""
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading(0.8, at(12, 0)))
    downgrade = policy.process(reading(1.5, at(13, 0)))[0]
    assert downgrade.status == "sent"
    assert downgrade.reason == "level_downgrade"
    assert downgrade.level == 1
    assert notified_level(store, CODE) == 1
    again = policy.process(reading(0.9, at(14, 0)))[0]
    assert again.status == "sent"


def test_recovery_after_recharge(store):
    """充值回到安全范围：发一次恢复通知并重置状态（需求 2.2.6/2.2.7）。"""
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading(0.8, at(12, 0)))
    recovered = policy.process(reading(5.5, at(13, 0)))[0]
    assert recovered.status == "sent"
    assert recovered.kind == KIND_RECOVERED
    assert recovered.level == 0
    assert notified_level(store, CODE) == 0

    # 恢复后再次跌破，要重新进入预警
    again = policy.process(reading(2.0, at(14, 0)))[0]
    assert again.status == "sent"
    assert again.level == 1


def test_recovery_waits_for_hysteresis(store):
    """回升到 1 级阈值以上但没到恢复线（3.0–5.0）时不发恢复通知。"""
    policy = AlertPolicy(make_cfg(), store)
    policy.process(reading(0.8, at(12, 0)))
    holding = policy.process(reading(3.5, at(13, 0)))[0]
    assert holding.status == "ok"
    assert holding.reason == "holding_level"
    assert notified_level(store, CODE) == 2


def test_recovery_can_be_disabled_but_still_resets(store):
    policy = AlertPolicy(make_cfg(recovery_enabled=False), store)
    policy.process(reading(0.8, at(12, 0)))
    silent = policy.process(reading(6.0, at(13, 0)))[0]
    assert silent.status == "ok"
    assert silent.reason == "recovered_silent"
    assert notified_level(store, CODE) == 0


def test_quiet_hours_can_block_levels(store):
    cfg = make_cfg(ignore_quiet_hours=False)
    cfg["alert"]["quiet_hours"] = "23:00-07:00"
    policy = AlertPolicy(cfg, store)
    decision = policy.process(reading(2.0, at(23, 30)))[0]
    assert decision.status == "suppressed"
    assert decision.reason == "quiet_hours"


def test_quiet_hours_ignored_by_default(store):
    cfg = make_cfg()
    cfg["alert"]["quiet_hours"] = "23:00-07:00"
    policy = AlertPolicy(cfg, store)
    decision = policy.process(reading(0.2, at(2, 0)))[0]
    assert decision.status == "sent"


def test_repeat_interval_key_no_longer_gates(store):
    """配置里的 repeat_interval_minutes 不再参与判定，每次读数都发。"""
    policy = AlertPolicy(make_cfg(repeat_interval_minutes=30, low_repeat_interval_minutes=0), store)
    assert policy.process(reading(2.0, at(12, 0)))[0].status == "sent"
    assert policy.process(reading(2.0, at(12, 20)))[0].status == "sent"
    again = policy.process(reading(2.0, at(12, 40)))[0]
    assert again.status == "sent"
    assert again.reason == "level_repeat"


def test_missing_amount_is_not_zero(store):
    policy = AlertPolicy(make_cfg(), store)
    decision = policy.process(reading(None))[0]
    assert decision.status == "ok"
    assert decision.reason == "no_amount"


def test_multi_room_state_is_independent(store):
    """多房间互不遮挡：冷却按房间独立计算。"""
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(2.0, at(12, 0), code="ROOM-A"))[0].status == "sent"
    assert policy.process(reading(2.0, at(12, 1), code="ROOM-B"))[0].status == "sent"
    assert policy.process(reading(2.0, at(12, 2), code="ROOM-A"))[0].status == "suppressed"
    assert policy.process(reading(2.0, at(12, 3), code="ROOM-B"))[0].status == "suppressed"


def test_disabled_levels_keep_legacy_repeat(store):
    cfg = make_cfg(enabled=False)
    cfg["alert"]["repeat"] = {"enabled": True, "threshold": 3.0, "interval_minutes": 30}
    policy = AlertPolicy(cfg, store)
    assert policy.levels.enabled is False
    decision = policy.process(reading(2.0))[0]
    assert decision.kind == KIND_REPEAT


# --------------------------------------------------------------- 配置校验
def test_threshold_order_is_validated():
    with pytest.raises(ConfigError) as excinfo:
        load_level_config({"levels": {"low": 1.0, "urgent": 2.0}})
    assert "exhausted < blackout < urgent < low" in str(excinfo.value)


def test_recovery_threshold_must_not_be_below_low():
    with pytest.raises(ConfigError) as excinfo:
        load_level_config({"levels": {"low": 3.0, "recovery_threshold": 2.0}})
    assert "recovery_threshold" in str(excinfo.value)


def test_negative_exhausted_rejected():
    with pytest.raises(ConfigError):
        load_level_config({"levels": {"exhausted": -1.0}})


def test_repeat_interval_no_longer_validated():
    """已取消该配置项与校验：残留任何取值都不再抛 ConfigError。"""
    conf = load_level_config({"levels": {"repeat_interval_minutes": -5}})
    assert conf.enabled is False
    assert not hasattr(conf, "repeat_interval_minutes")


def test_invalid_number_rejected():
    with pytest.raises(ConfigError):
        load_level_config({"levels": {"low": "三块"}})
