"""按 docs/24 的手算序列验证实际用于邮件和看板的入口。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest

from dezhi.consumption import settled_hours
from dezhi.summary import runtime_forecast, repeat_context

AT = datetime(2026, 12, 18, 0, 45, tzinfo=timezone(timedelta(hours=8)))
H = timedelta(hours=1)
D = Decimal
CFG = {"watch": {"hourly_meter": True}}


def seed(ledger, sample, costs, end_balance, missing=()):
    v = sum(costs, D(end_balance))
    for i, cost in enumerate([D(0), *costs]):
        v -= cost
        if i not in missing:
            ledger.save(sample(v, at=AT + H * i))
    return AT + H * len(costs)


def forecast(ledger, balance, at, **kwargs):
    return runtime_forecast(ledger, "sample", D(balance), at, cfg=CFG, **kwargs)


@pytest.mark.parametrize("missing,count", [((), 24), (range(4, 9), 18)])
def test_unchanged_wait_keeps_evidence_and_eta(ledger, sample, missing, count):
    at = seed(ledger, sample, [D('1.1')] + [D('.10')] * 23, '6.60', missing)
    first = forecast(ledger, "6.60", at)
    ledger.save(sample("6.60", at=at + H))
    waiting = forecast(ledger, "6.60", at + H)
    assert waiting.source_seconds == count * 3600
    assert waiting.source_at == first.source_at
    assert waiting.mail_until(at + H) == first.mail_until(at)
    assert waiting.average == first.average
    assert first.raw_minutes - waiting.raw_minutes == pytest.approx(D(60))
    # 补查入库不能影响历史时点的预测。
    ledger.save(sample("6.40", at=at + H + timedelta(minutes=5)))
    assert forecast(ledger, "6.60", at + H) == waiting


def test_consecutive_missing_rechecks_keep_eta_until_evidence_expires(ledger, sample):
    at = seed(ledger, sample, [D(".1")] * 24, "7.60")
    first = forecast(ledger, "7.60", at)
    for hours in range(1, 5):
        stamp = at + H * hours
        ledger.save(sample("7.60", at=stamp))
        waiting = forecast(ledger, "7.60", stamp)
        if hours <= 3:
            assert waiting.source_at == at
            assert waiting.mail_until(stamp) == first.mail_until(at)
        else:
            assert waiting.stale and waiting.mail_until(stamp) is None


def test_unconfirmed_zero_does_not_turn_two_hours_into_one(ledger, sample):
    for i, amount in enumerate([10, 10, 9, 8]):
        ledger.save(sample(amount, at=AT + i * H))
    rows = ledger.readings_between("sample", AT, AT + 3 * H)
    assert [c.spend for c in settled_hours(rows, 3 * H)] == [D(1)]
    ledger.save(sample(10, at=AT + H + timedelta(minutes=5)))
    rows = ledger.readings_between("sample", AT, AT + 3 * H)
    assert [c.spend for c in settled_hours(rows, 3 * H)] == [D(0), D(1), D(1)]


def test_first_exhaustion_even_for_integer_weeks_with_a_zero_tail(ledger, sample):
    # 每天前半天每小时 0.2 元，后半天为零。:50 已确认零消耗。
    for i in range(169):
        spent = D('.2') * (12 * (i // 24) + min(i % 24, 12))
        ledger.save(sample(50 - spent, at=AT + i * H + timedelta(minutes=5)))
    at = AT + 168 * H + timedelta(minutes=5)
    for balance, minutes in [('2.39',717), ('2.40',720), ('4.80',2160), ('16.80',9360), ('33.60',19440)]:
        result = forecast(ledger, balance, at)
        assert result.profile_minutes == minutes
        assert result.display_minutes() == minutes - 11


def test_nonterminating_mean_cannot_skip_last_week_with_zero_tail(ledger, sample):
    costs = ([D(".20")] * 12 + [D(0)] * 12) * 7
    costs[0] = D(".19")  # 1.39 / 7 的循环小数不能把整周交点移到下周。
    start = AT + timedelta(minutes=5)
    amount = D("50")
    for i, cost in enumerate([D(0), *costs]):
        amount -= cost
        ledger.save(sample(amount, at=start + i * H))
    for balance, minutes in [("16.79", 9360), ("33.58", 19440)]:
        assert forecast(ledger, balance, start + 168 * H).profile_minutes == minutes
    assert forecast(ledger, "16.80", start + 168 * H).profile_minutes > 10080


def test_weekday_profile_capped_outlier_and_recharge_reserve(ledger, sample):
    # 首个同星期时段 0.7，其余六天同小时均为 0，时段均值 0.1，上限 0.2。
    costs = [D('.10')] * 168
    for d in range(7):
        costs[d * 24] = D('.70') if not d else D(0)
    for i in range(169):
        ledger.save(sample(50 - sum(costs[:i]), at=AT + i * H + timedelta(minutes=5)))
    at = AT + 168 * H + timedelta(minutes=5)
    assert forecast(ledger, ".15", at).profile_minutes == 60
    f = forecast(ledger, "1.05", at)
    assert f.profile_minutes == 600
    assert f.raw_minutes - f.recharge_minutes == 60
    assert f.recharge_hint(at) == "建议 12-25 09:39 前充值"
    assert f.as_dict()["recharge_hint"] == f.recharge_hint(at)
    assert forecast(ledger, "0.30", at).recharge_minutes == 0
    assert forecast(ledger, "0.30", at).recharge_hint(at + timedelta(seconds=55)) == "建议尽快充值"
    assert forecast(ledger, "3.01", at).recharge_minutes is None
    assert forecast(ledger, "0", at).recharge_minutes is None
    assert forecast(ledger, "1", at, now=at + 2 * H).recharge_minutes is None


def test_quantile_is_separate_from_expected_cost(ledger, sample):
    # 同一时段 7 个 0.1,0.1,0.1,0.1,0.1,0.2,0.2。P75 为 0.2。
    costs = [D(".1")] * 120 + [D(".2")] * 48
    at = seed(ledger, sample, costs, "1.00")
    f = forecast(ledger, "1.00", at)
    assert float(f.profile_minutes) == pytest.approx(525)
    assert float(f.recharge_minutes) == pytest.approx(300 - 60 - 361/60)
    assert f.recharge_hint(at, now=at + 4 * H) == "建议尽快充值"


def test_expired_forecast_is_not_a_positive_minute_or_a_blackout(ledger, sample):
    at = seed(ledger, sample, [D(".10")] * 24, "0.01")
    f = forecast(ledger, ".01", at)
    assert f.expired(at, at) and f.raw_minutes == 0
    assert f.display_minutes() == 0 and f.mail_until(at) is None
    assert "等待" in f.text() and "已耗尽" not in f.text()
    assert f.recharge_hint(at) == "建议尽快充值"


def test_hourly_repeat_cannot_override_pending_with_backup(ledger, sample, review_cfg):
    review_cfg["watch"]["hourly_meter"] = True
    review_cfg["stats"]["runtime"] = {"mode": "on"}
    at = seed(ledger, sample, [D(".1")] * 24, "1.95")
    pending = sample("1.95", at=at + H)
    ledger.save(pending)
    ctx = repeat_context(ledger, pending, cfg=review_cfg)
    assert ctx["runtime_until"] == forecast(ledger, "1.95", at).mail_until(at)
    assert ctx["hours_left"] == 18.4
