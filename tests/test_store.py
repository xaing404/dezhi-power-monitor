"""读数存储与趋势估算。

补的是 P4 之后发现的一个真实缺陷：`daily_burn(days=7)` 原先忽略 `days`，
用全部历史算日均——数据攒过一个月后，「可用天数」会被上个月的用电习惯稀释。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.config import DEFAULTS
from dezhi.models import BalanceReading, Room
from dezhi.service import DezhiService
from dezhi.store import ReadingStore

LOCAL = timezone(timedelta(hours=8))
CODE = "TEST000000001"
NOW = datetime(2026, 12, 7, 23, 0, tzinfo=LOCAL)


def reading(amount, when: datetime) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)),
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=when,
    )


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "readings.db")


def test_daily_burn_only_counts_window(store):
    """10 天前那条不能参与 7 天窗口：全历史是 1.1/天，窗口内应是 1.0/天。"""
    store.save(reading("20.00", NOW - timedelta(days=10)))
    store.save(reading("15.00", NOW - timedelta(days=6)))
    store.save(reading("9.00", NOW))

    burn = store.daily_burn(CODE, days=7, now=NOW)
    assert burn is not None
    assert abs(burn - Decimal("1.0")) < Decimal("0.01"), f"窗口外读数被算进来了：{burn}"


def test_daily_burn_returns_none_when_window_too_short(store):
    store.save(reading("20.00", NOW - timedelta(days=10)))
    store.save(reading("9.00", NOW))
    assert store.daily_burn(CODE, days=7, now=NOW) is None, "窗口内只有 1 个样本应返回 None"


def test_daily_burn_zero_after_recharge(store):
    store.save(reading("9.00", NOW - timedelta(days=2)))
    store.save(reading("50.00", NOW))
    assert store.daily_burn(CODE, days=7, now=NOW) == Decimal("0"), "充值后不应出现负消耗"


def test_daily_burn_rejects_non_positive_days(store):
    with pytest.raises(ValueError):
        store.daily_burn(CODE, days=0)


def test_trend_reports_window_and_days_left(tmp_path):
    cfg = json.loads(json.dumps(DEFAULTS))
    cfg["storage"]["sqlite"] = str(tmp_path / "trend.db")
    cfg["auth"]["token_file"] = str(tmp_path / "token.json")
    svc = DezhiService(cfg)

    svc.store.save(reading("20.00", NOW - timedelta(days=10)))
    for step in range(49):
        svc.store.save(reading(Decimal("15") - Decimal("0.125") * step,
                               NOW - timedelta(hours=144 - 3 * step)))

    out = svc.trend(CODE, days=7, now=NOW)
    assert out["window_days"] == 7
    assert out["days_left"] == 9.0, out
    assert out["hours_left"] == 216.0, out
    assert out["runtime_text"] == "216.0 小时（9.0 天）", out
    assert out["samples"] == 49
    assert out["daily_burn_text"] == "1.00", "CLI 需要 2 位小数的可读值"
