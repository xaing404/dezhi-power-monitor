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


def test_same_level_sends_every_time(store):
    """已取消同级抑制：余额持续处于同一等级时每次读数都发。"""
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(2.0, at(12, 0)))[0].status == "sent"
    second = policy.process(reading(2.0, at(13, 0)))[0]
    assert second.status == "sent"
    assert second.reason == "level_repeat"
    assert second.email is True


def test_same_amount_after_restart_still_sends(store):
    """去重状态不再拦截发送，进程重启后同样照发。"""
    AlertPolicy(make_cfg(), store).process(reading(2.0, at(12, 0)))
    restarted = AlertPolicy(make_cfg(), store).process(reading(2.0, at(13, 0)))[0]
    assert restarted.status == "sent"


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
    policy = AlertPolicy(make_cfg(repeat_interval_minutes=30), store)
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
    """多房间互不遮挡：每个房间每次读数都发。"""
    policy = AlertPolicy(make_cfg(), store)
    assert policy.process(reading(2.0, at(12, 0), code="ROOM-A"))[0].status == "sent"
    assert policy.process(reading(2.0, at(12, 1), code="ROOM-B"))[0].status == "sent"
    assert policy.process(reading(2.0, at(12, 2), code="ROOM-A"))[0].status == "sent"
    assert policy.process(reading(2.0, at(12, 3), code="ROOM-B"))[0].status == "sent"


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
