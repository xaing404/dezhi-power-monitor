"""报告 18 的隔离用例，始终使用临时存储和虚构目标。"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.config import DEFAULTS
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore


@pytest.fixture
def review_cfg(tmp_path):
    cfg = deepcopy(DEFAULTS)
    cfg["gateway"].update(base_url="https://meter.example.invalid", min_interval=0, max_retries=0)
    cfg["storage"].update(sqlite=str(tmp_path / "local.db"), failed_dir=str(tmp_path / "failures"))
    cfg["auth"].update(token="fixture-only", token_file=str(tmp_path / "local.json"))
    cfg["room"].update(code="sample", id="A", type="PROPERTY")
    cfg["stats"]["unit_price"] = "0.55"
    cfg["stats"]["charts"] = {"enabled": False}
    cfg["notify"]["email"].update(enabled=True, username="from@example.invalid",
                                 recipients=["one@example.invalid"], auth_code="unused",
                                 retry_delay_seconds=0)
    return cfg


@pytest.fixture
def ledger(review_cfg):
    return ReadingStore(review_cfg["storage"]["sqlite"])


@pytest.fixture
def instant():
    return datetime(2026, 12, 8, 22, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def sample(instant):
    def build(amount, *, hours=0, seconds=0, at=None, **kw):
        stamp = at or instant + timedelta(hours=hours, seconds=seconds)
        return BalanceReading(Decimal(str(amount)), room=Room(room_code="sample", room_id="A",
                              room_type="PROPERTY"), fetched_at=stamp, **kw)
    return build
