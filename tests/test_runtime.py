"""dezhi/runtime 优化估算的回归测试（对应 docs/12 §11 测试清单 RT-01~RT-17）。

数据构造约定：读数时间戳带 +8 偏移（与 stats.timezone=Asia/Shanghai 一致），
每小时一条；FLAT = 恒定 1 元/小时；PEAKY = 18:00-22:59 高峰 2 元/小时、其余 0.1 元/小时
（日消费 = 5×2 + 19×0.1 = 11.9 元/天）。

RT-13（工作日/周末分别画像）属 Phase 2 范围，当前实现为全局画像，见 docs/12 §4.6。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi import summary as summary_mod
from dezhi.models import BalanceReading, Room
from dezhi.notify import render_repeat
from dezhi.runtime import (
    _clean,
    _daily_profile,
    _intervals,
    estimate_time_to_empty,
    settings,
)
from dezhi.store import ReadingStore

LOCAL = timezone(timedelta(hours=8))
TZ_NAME = "Asia/Shanghai"
CODE = "TEST000000001"
NOW = datetime(2026, 12, 7, 19, 0, tzinfo=LOCAL)  # 周一 19:00，处于 PEAKY 高峰

FLAT = {h: 1.0 for h in range(24)}
PEAKY = {**{h: 0.1 for h in range(24)}, 18: 2.0, 19: 2.0, 20: 2.0, 21: 2.0, 22: 2.0}
PEAKY_DAILY = 5 * 2.0 + 19 * 0.1  # 11.9


def cfg(**over) -> dict:
    runtime: dict = {"mode": "on"}
    runtime.update(over)
    return {"stats": {"timezone": TZ_NAME, "runtime": runtime}}


@pytest.fixture()
def store(tmp_path) -> ReadingStore:
    return ReadingStore(tmp_path / "readings.db")


def add(store: ReadingStore, amount, when: datetime, unit: str = "CNY") -> None:
    store.save(BalanceReading(
        amount=Decimal(str(amount)),
        unit=unit,
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=when,
    ))


def build_hourly(store, end, rates_by_hour, *, days=7, start_balance=100.0, unit="CNY") -> Decimal:
    """从 end 回溯 days*24 小时逐小时写读数；小时 h 的消费率取 rates_by_hour[h]。"""
    n = days * 24
    times = [end - timedelta(hours=n - i) for i in range(n + 1)]
    amounts = [Decimal(str(start_balance))]
    for i in range(1, n + 1):
        amounts.append(amounts[-1] - Decimal(str(rates_by_hour[times[i - 1].hour])))
    for t, a in zip(times, amounts):
        add(store, a, t, unit=unit)
    return amounts[-1]


def overwrite_tail(store, base: Decimal, rate: float, hours: int, end: datetime) -> None:
    """把最近 hours 小时的读数改成按 rate 元/小时消耗（含 end 时刻本身）。"""
    for i in range(hours, -1, -1):
        add(store, float(base) - rate * (hours - i), end - timedelta(hours=i))


# ------------------------------------------------------------------ 配置
def test_settings_clamps_and_mode():
    s = settings({"stats": {"timezone": TZ_NAME, "runtime": {
        "mode": "bogus", "recent_hours": 0, "max_gap_minutes": 5,
        "min_gap_minutes": 10, "smoothing_hours": 4,
        "scale_min": 5.0, "scale_max": 1.0,
    }}})
    assert s["mode"] == "shadow"          # 非法 mode 回落 shadow
    assert s["recent_hours"] == 0.5       # 下界收敛
    assert s["max_gap_minutes"] == 11.0   # max <= min 时修正为 min+1
    assert s["smoothing_hours"] == 5      # 偶数平滑宽度 +1
    assert s["scale_min"] == 5.0 and s["scale_max"] == 5.0  # 上下界倒挂时取较大者


# ------------------------------------------------------------------ 区间与过滤
def test_intervals_skip_recharge():
    """RT-05（单元）：充值造成的余额上升不构成消费区间。"""
    rows = [
        {"amount": "10.00", "_ts": datetime(2026, 12, 7, 10, 0, tzinfo=LOCAL)},
        {"amount": "5.00", "_ts": datetime(2026, 12, 7, 11, 0, tzinfo=LOCAL)},
        {"amount": "15.00", "_ts": datetime(2026, 12, 7, 12, 0, tzinfo=LOCAL)},  # 充值 +10
        {"amount": "14.00", "_ts": datetime(2026, 12, 7, 13, 0, tzinfo=LOCAL)},
    ]
    intervals, notes = _intervals(rows, settings(cfg()))
    assert notes == []
    assert len(intervals) == 2
    assert all(iv["rate"] > 0 for iv in intervals)
    assert intervals[0]["rate"] == pytest.approx(5.0)
    assert intervals[1]["rate"] == pytest.approx(1.0)


def test_clean_filters_only_above_physical_cap():
    """RT-16/RT-17（单元）：只按物理上限过滤，真实高耗与夜间低耗都保留。"""
    ivs = [{"rate": 0.05}, {"rate": 10.0}, {"rate": 50.0}, {"rate": 60.0}]
    kept = _clean(ivs, 50.0)
    assert [iv["rate"] for iv in kept] == [0.05, 10.0, 50.0]


# ------------------------------------------------------------------ 画像
def test_day_coverage_threshold():
    """RT-07（单元）：按有效区间总时长判定有效日，不固定 ÷7。"""
    s = settings(cfg())

    def day_intervals(day_start: datetime, coverage_h: float, n: int = 5, rate: float = 0.5):
        gap = coverage_h / n
        out = []
        t = day_start
        for _ in range(n):
            out.append({
                "start": t, "end": t + timedelta(hours=gap), "gap": gap,
                "delta": Decimal(str(rate * gap)), "rate": rate,
            })
            t += timedelta(hours=gap)
        return out

    intervals = []
    for d in (1, 2, 3):  # 三个 21h 覆盖的有效日
        intervals += day_intervals(datetime(2026, 12, d, 0, 0, tzinfo=LOCAL), 21.0)
    intervals += day_intervals(datetime(2026, 12, 4, 0, 0, tzinfo=LOCAL), 18.0)  # <20h 剔除

    d_hist, d_p75, profile, valid = _daily_profile(intervals, s)
    assert valid == 3
    assert d_hist == pytest.approx(0.5 * 21.0, abs=0.01)
    assert d_p75 == pytest.approx(d_hist, abs=0.01)   # 各日相同 → 分位相同
    assert max(profile) < 0.1                          # 恒定速率 → 画像均匀

    bad = []
    for d in (1, 2, 3, 4):  # 全部 18h 覆盖 → 无有效日
        bad += day_intervals(datetime(2026, 12, d, 0, 0, tzinfo=LOCAL), 18.0)
    d_hist_bad, _, _, valid_bad = _daily_profile(bad, s)
    assert valid_bad == 0 and d_hist_bad is None


def test_profile_uses_configured_timezone():
    """RT-11：小时画像按 stats.timezone 归桶，而不是读数原始偏移/UTC。"""
    utc = timezone.utc
    s = settings({"stats": {"timezone": TZ_NAME, "runtime": {
        "mode": "on", "min_day_coverage_hours": 0.5, "min_day_intervals": 1,
    }}})
    # 每天仅在 UTC 10:00-11:00（= 北京 18:00-19:00）消费 2 元
    intervals = []
    for d in (1, 2, 3):
        start = datetime(2026, 12, d, 10, 0, tzinfo=utc)
        intervals.append({
            "start": start, "end": start + timedelta(hours=1), "gap": 1.0,
            "delta": Decimal("2.0"), "rate": 2.0,
        })
    _, _, profile, valid = _daily_profile(intervals, s)
    assert valid == 3
    assert profile[18] == pytest.approx(max(profile))  # 峰值在北京小时 18
    assert profile[18] > 3 * profile[10]               # 若按 UTC 归桶，峰值会落在 10


# ------------------------------------------------------------------ 端到端
def test_rt01_constant_rate(store):
    """RT-01：恒定 1 元/小时，余额 3 元 → T≈3 小时（误差 <5%）。"""
    build_hourly(store, NOW, FLAT, start_balance=200.0)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "blend"
    assert est.hours_p50 == pytest.approx(3.0, abs=0.15)
    assert est.days_p50 == pytest.approx(0.1, abs=0.01)
    assert est.hours_cons == pytest.approx(3.0, abs=0.3)
    assert est.confidence in ("medium", "high")


def test_rt02_evening_peak_shorter_than_flat(store):
    """RT-02：日间高峰（当前 19:00）→ T 明显短于平坦算法。"""
    build_hourly(store, NOW, PEAKY, start_balance=100.0)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    flat_hours = 3.0 * 24.0 / PEAKY_DAILY  # 旧口径：6.05 小时
    assert 1.0 < est.hours_p50 < flat_hours * 0.85


def test_rt03_night_longer_than_flat(store):
    """RT-03：夜间低谷（当前 02:00）→ T 明显长于平坦算法。"""
    build_hourly(store, NOW, PEAKY, start_balance=100.0)
    night = datetime(2026, 12, 8, 2, 0, tzinfo=LOCAL)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), night, cfg())
    flat_hours = 3.0 * 24.0 / PEAKY_DAILY
    assert est.hours_p50 > flat_hours * 1.5


def test_rt04_glitch_does_not_skew_result(store):
    """RT-04：3 天前的异常低读数（瞬时掉 25 元）不把 T 推到极端。"""
    build_hourly(store, NOW, FLAT, start_balance=200.0)
    glitch = NOW - timedelta(days=3)
    anchor = float(200 - (7 * 24 - 72))  # glitch 时刻前一条的余额
    add(store, anchor - 1 - 25, glitch + timedelta(minutes=30))  # 异常低读数
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "blend"
    assert 2.0 <= est.hours_p50 <= 6.0    # 日中位数抗单点，T 不极端
    assert est.days_p50 < 1.0


def test_rt05_recharge_not_negative_spend(store):
    """RT-05：充值 10 元不被当成消费，T 不被高估。"""
    end = NOW - timedelta(hours=6)
    final = build_hourly(store, end, FLAT, start_balance=200.0)  # 32 元
    add(store, float(final) + 10.0, end + timedelta(minutes=30))  # 充值
    for i in range(5, -1, -1):  # 充值后按 1 元/小时继续
        add(store, float(final) + 10.0 - (5 - i), NOW - timedelta(hours=i))
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "blend"
    assert est.hours_p50 == pytest.approx(3.0, abs=0.3)  # 未被充值扭曲


def test_rt06_sparse_two_readings_fallback(store):
    """RT-06：只有 2 条读数 → fallback（调用方保留旧估算）。"""
    add(store, 10.0, NOW - timedelta(minutes=30))
    add(store, 9.5, NOW)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "fallback"
    assert est.hours_p50 is None
    assert est.confidence == "low"


def test_rt08_zero_recent_but_valid_history(store):
    """RT-08：近 24h 零消费 → 降级 hist，不显示巨大天数。"""
    final = build_hourly(store, NOW - timedelta(hours=24), FLAT, start_balance=200.0)
    for i in range(24, 0, -1):  # 最近 24 小时余额不变
        add(store, final, NOW - timedelta(hours=i - 1))
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "hist"
    assert any("无消费区间" in n for n in est.notes)
    assert est.hours_p50 == pytest.approx(3.0, abs=0.5)  # 用历史画像，不是 None/巨大值


def test_rt08b_all_zero_no_huge_days(store):
    """RT-08（续）：7 天完全零消费 → fallback，绝不输出大数。"""
    add(store, 50.0, NOW - timedelta(days=7))
    add(store, 50.0, NOW)
    est = estimate_time_to_empty(store, CODE, Decimal("50.00"), NOW, cfg())
    assert est.method == "fallback"
    assert est.hours_p50 is None


def test_rt09_zero_and_missing_balance(store):
    """RT-09：余额 0 → 0 小时已耗尽；余额缺失 → fallback。"""
    est = estimate_time_to_empty(store, CODE, Decimal("0.00"), NOW, cfg())
    assert est.method == "zero_balance"
    assert est.hours_p50 == 0.0 and est.hours_cons == 0.0
    est2 = estimate_time_to_empty(store, CODE, None, NOW, cfg())
    assert est2.method == "fallback" and est2.hours_p50 is None


def test_rt10_non_currency_unit_rejected(tmp_path):
    """RT-10：unit=kWh（电量口径）的读数整体拒绝，不按“元”计算。"""
    s1 = ReadingStore(tmp_path / "a.db")
    s2 = ReadingStore(tmp_path / "b.db")
    build_hourly(s1, NOW, FLAT, start_balance=200.0)
    build_hourly(s2, NOW, FLAT, start_balance=200.0, unit="kWh")
    est1 = estimate_time_to_empty(s1, CODE, Decimal("3.00"), NOW, cfg())
    est2 = estimate_time_to_empty(s2, CODE, Decimal("3.00"), NOW, cfg())
    assert est1.method == "blend"
    assert est2.method == "fallback"
    assert any("kWh" in n for n in est2.notes)


def test_rt12_dense_sampling_not_truncated(tmp_path):
    """RT-12：1 分钟采样（>2000 条）不被 history(limit=2000) 上限截断。

    密集采样间隔 < min_gap_minutes，区间全部丢弃 → fallback 是设计行为；
    本测试的关键断言是 readings_between 拿到全量数据、估算不崩溃。
    """
    store = ReadingStore(tmp_path / "dense.db")
    n = 2100  # 35 小时，1 分钟一条
    for i in range(n + 1):
        add(store, 100 - i / 60.0, NOW - timedelta(minutes=n - i))
    rows = store.readings_between(CODE, NOW - timedelta(days=7), NOW)
    assert len(rows) == n + 1 > 2000
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "fallback"


def test_rt14_recent_2x_scales_up(store):
    """RT-14：近期速率 2× 历史同时刻 → scale 上调（未触及 10.0 上限）。

    P1-1 后 r_recent 改比率估计量 Σdelta/Σgap：近期 6h 窗口按 `end >= now-6h` 取区间，
    边界上那条历史末尾区间（1 元/小时）也计入 → (1.0 + 6×2.0) / 7 = 1.857 元/小时。
    分母同步改成窗口对齐的画像均值（P1-6，FLAT 画像下仍为 1.0 元/小时）。
    """
    final = build_hourly(store, NOW - timedelta(hours=6), FLAT, start_balance=200.0)
    overwrite_tail(store, final, 2.0, 6, NOW)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.rate_recent == pytest.approx(13.0 / 7.0, abs=0.01)
    assert est.scale == pytest.approx(0.636 * (13.0 / 7.0) + 0.364, abs=0.02)  # ≈1.545
    assert est.hours_p50 == pytest.approx(3.0 / 1.545, abs=0.2)


def test_rt15_recent_slow_scales_down(store):
    """RT-15：近期速率 0.1× 历史 → scale 下调但不低于 0.2。"""
    final = build_hourly(store, NOW - timedelta(hours=6), FLAT, start_balance=200.0)
    overwrite_tail(store, final, 0.1, 6, NOW)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.scale == pytest.approx(0.46, abs=0.05)  # 0.6*0.1+0.4 ≥ 0.2
    assert est.hours_p50 > 3.0                          # 3/0.46 ≈ 6.5


def test_rt16_real_high_rate_not_filtered(store):
    """RT-16：真实高耗 10 元/小时（< max_rate）不被过滤，T 明显缩短。

    P1-1 后 r_recent = (1.0 + 6×10.0) / 7 = 8.714 元/小时（边界区间计入）。
    """
    final = build_hourly(store, NOW - timedelta(hours=6), FLAT, start_balance=200.0)
    overwrite_tail(store, final, 10.0, 6, NOW)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.rate_recent == pytest.approx(61.0 / 7.0, abs=0.05)
    # n_eff=7（近期窗口边界上还有一条历史末尾的 1 元/h 区间），w=7/11≈0.636
    assert est.scale == pytest.approx(0.636 * (61.0 / 7.0) + 0.364, abs=0.05)  # ≈5.91，未触及上限 10.0
    assert est.hours_p50 < 1.0                          # 3/5.91 ≈ 0.51


def test_rt17_night_low_rate_kept(store):
    """RT-17：夜间低耗 0.05 元/小时不被剔除，T 走保守方向不被高估。

    P1-1 后 r_recent = (1.0 + 6×0.05) / 7 = 0.186 元/小时（边界区间计入）。
    """
    final = build_hourly(store, NOW - timedelta(hours=6), FLAT, start_balance=200.0)
    overwrite_tail(store, final, 0.05, 6, NOW)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.rate_recent == pytest.approx(1.3 / 7.0, abs=0.005)
    assert est.scale == pytest.approx(0.636 * (1.3 / 7.0) + 0.364, abs=0.02)  # ≈0.482，n_eff=7
    assert est.hours_p50 > 5.0                          # 3/0.482 ≈ 6.2


# ------------------------------------------------------------------ 集成：repeat_context / render_repeat
def test_repeat_context_modes(store):
    """off / shadow / on 三种模式：shadow 保留旧展示口径，on 切新口径。"""
    build_hourly(store, NOW, PEAKY, start_balance=100.0)
    reading = BalanceReading(
        amount=Decimal("2.50"),
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=NOW,
    )
    old_hours = 2.5 * 24.0 / PEAKY_DAILY  # 旧口径：≈5.04h

    ctx_off = summary_mod.repeat_context(store, reading, cfg=cfg(mode="off"))
    assert ctx_off["runtime"] is None
    assert ctx_off["hours_left"] == pytest.approx(old_hours, abs=0.1)

    ctx_shadow = summary_mod.repeat_context(store, reading, cfg=cfg(mode="shadow"))
    assert ctx_shadow["runtime"]["mode"] == "shadow"
    assert ctx_shadow["runtime"]["hours_p50"] is not None
    assert ctx_shadow["hours_left"] == pytest.approx(old_hours, abs=0.1)  # 展示口径不变
    assert ctx_shadow["runtime"]["hours_p50"] < old_hours                 # 新算法更短（高峰）

    ctx_on = summary_mod.repeat_context(store, reading, cfg=cfg(mode="on"))
    assert ctx_on["runtime"]["mode"] == "on"
    assert ctx_on["hours_left"] == pytest.approx(ctx_on["runtime"]["hours_p50"], abs=0.01)
    assert ctx_on["hours_left"] < old_hours


def test_repeat_context_fallback_keeps_old(store):
    """on 模式下新算法 fallback（数据不足）→ 自动保留旧估算。"""
    add(store, 10.0, NOW - timedelta(minutes=30))
    add(store, 9.5, NOW)
    reading = BalanceReading(
        amount=Decimal("2.50"),
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=NOW,
    )
    ctx = summary_mod.repeat_context(store, reading, cfg=cfg(mode="on"))
    assert ctx["runtime"]["method"] == "fallback"
    # 只有 2 条读数：avg7 覆盖率不足 → 旧口径本身也是 None，on 模式不得编造数值
    assert ctx["hours_left"] is None and ctx["days_left"] is None
    assert "runtime" in ctx


def test_render_repeat_on_vs_shadow():
    """邮件展示：on 显示 P50+保守值+依据；shadow 回落旧展示。"""
    reading = BalanceReading(
        amount=Decimal("2.50"),
        room=Room(room_code=CODE, name="1-101"),
        fetched_at=NOW,
    )
    minimal_cfg = {"alert": {"repeat": {"threshold": 3.0, "interval_minutes": 30}}}
    runtime = {
        "mode": "on", "hours_p50": 6.5, "days_p50": 0.3, "hours_cons": 4.2,
        "method": "blend", "confidence": "medium",
    }
    _, body_on, _ = render_repeat(
        reading, minimal_cfg, days_left=0.1, hours_left=2.5, runtime=runtime,
    )
    assert "6.5 小时" in body_on
    assert "保守 4.2 小时" in body_on
    assert "估算依据" in body_on and "blend" in body_on

    _, body_shadow, _ = render_repeat(
        reading, minimal_cfg, days_left=0.1, hours_left=2.5,
        runtime={**runtime, "mode": "shadow"},
    )
    assert "保守" not in body_shadow
    assert "2.5 小时（0.1 天）" in body_shadow  # 旧展示格式


# ================================================================== docs/14 缺陷回归
# 以下 7 项对应 docs/14 §2.4 的回归清单。每个测试的注释写明：缺陷 ID、
# 修复前的实测错误值、修复后的期望值。
#
# 数据构造刻意保留平台的「两位小数量化」：amount 只有 2 位小数，0.01 元 =
# 0.0182 kWh = 持续 1 小时的 18.2 W 负载，这是 P0-2 / P1-1 / P2-1 的共同放大器。

def build_quantized(store, end, rate, *, days=7, start_balance=200.0, step_hours=1.0):
    """逐小时（或 step_hours）写读数：余额按 rate 元/小时下降，落库前量化到 2 位小数。"""
    n = int(days * 24 / step_hours)
    for i in range(n + 1):
        when = end - timedelta(hours=(n - i) * step_hours)
        amount = Decimal(f"{start_balance - rate * i * step_hours:.2f}")
        add(store, amount, when)


def test_min_rate_no_cliff(store):
    """P0-1：min_rate 静默悬崖。

    构造 8 个低耗小时（0.010 元/小时）+ 16 个常规小时（0.01375 元/小时），
    日均恰为 0.30 元。低耗小时的画像档位 = 0.010 / 0.30 = 0.03333，
    修复前 ``rate <= min_rate`` 命中 continue（时间推进、余额一分不扣），
    每天 8 小时白走 → 实测 hours_p50=330.25（+37.6% 高估）。
    修复后：只有 ``rate <= 0`` 才白走时间，余额 3.00 元回到 240.0 小时。

    受控条件：``min_rate=0.011`` 把悬崖从浮点边界（0.30 × 1/30 恰好 0.01）
    变成确定性触发；``scale=1.0`` 隔离融合权重，只考察 min_rate 一项。
    """
    n = 7 * 24
    times = [NOW - timedelta(hours=n - i) for i in range(n + 1)]
    consumed = Decimal("0")
    amounts = [Decimal("200.00")]
    for i in range(1, n + 1):
        hour = times[i - 1].hour
        consumed += Decimal("0.0100") if hour < 8 else Decimal("0.01375")
        # 按累计消费取整（平台的余额是绝对值），逐级取整会把 0.00375 的余数每步丢掉
        amounts.append((Decimal("200.00") - consumed).quantize(Decimal("0.01")))
    for when, amount in zip(times, amounts):
        add(store, amount, when)

    est = estimate_time_to_empty(
        store, CODE, Decimal("3.00"), NOW,
        cfg(min_rate=0.011, scale_min=1.0, scale_max=1.0),
    )
    assert est.method == "blend"
    assert est.hours_p50 == pytest.approx(240.0, abs=5.0)


def test_zero_delta_counted_in_coverage(store):
    """P0-2：零消费区间被丢弃且不计入覆盖。

    10 W 待机（0.008 元/小时），7 天逐小时读数。0.01 元量化让约 20% 的小时 delta=0。
    修复前：`_intervals` 只留 delta > 0，每日有效时长不足 20h 门槛 → 实测 valid_days=1，
            method=recent（画像建不起来）。
    修复后：delta == 0 的区间保留并计入 coverage，valid_days >= 5。
    """
    build_quantized(store, NOW, 0.008)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.valid_days >= 5
    assert est.method != "fallback"


def test_horizon_truncation_flagged(store):
    """P0-3：horizon 截断静默回退旧口径。

    日均 0.24 元/天（0.01 元/小时），余额 50 元 → 真实可用 5000 小时，远超 30 天上限。
    修复前：`_time_to_empty` 触顶返回 None → 实测 hours_p50=None，调用方回退到偏差最大的
            旧口径（充值场景下旧口径直接返回 0）。
    修复后：返回积分上限 720 小时并置 truncated=True，邮件展示「≥ 720 小时」。
    """
    build_quantized(store, NOW, 0.01)
    est = estimate_time_to_empty(store, CODE, Decimal("50.00"), NOW, cfg())
    assert est.hours_p50 is not None
    assert est.truncated is True
    assert est.hours_p50 == pytest.approx(720.0, abs=0.5)


def test_recent_rate_ratio_estimator(store):
    """P1-1：r_recent 用逐区间速率中位数。

    真实速率 0.0125 元/小时恒定。逐区间速率被 0.01 量化成 0.01 / 0.02 两档，
    中位数恰好落在被截断的低值上。
    修复前：实测 rate_recent=0.0100（−20.0% 偏差）。
    修复后：改 Σdelta/Σgap 比率估计量，应回到 0.0125 ± 0.001。
    """
    build_quantized(store, NOW, 0.0125)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.rate_recent == pytest.approx(0.0125, abs=0.001)


def test_scale_denominator_window_matched(store):
    """P1-6：scale 分母口径错配。

    昼夜曲线（夜 0.02 / 白天 0.08 / 晚 0.35，日均 3.26 元），评估点 18:00。
    修复前：分母用「当前单小时画像速率」= 峰值 0.35，分子是近 6 小时均值 0.08，
            实测 scale≈0.51 → 整体画像被压低 → 可用时长被高估。
    修复后：分母改「历史画像在同一近期窗口上的平均速率」，scale 应回到 1.0 ± 0.15。
    """
    diurnal = {h: 0.02 for h in range(24)}
    diurnal.update({7: 0.15, 8: 0.15})
    diurnal.update({h: 0.08 for h in range(9, 18)})
    diurnal.update({h: 0.35 for h in range(18, 24)})
    evening = datetime(2026, 12, 7, 18, 0, tzinfo=LOCAL)
    build_hourly(store, evening, diurnal, start_balance=200.0)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), evening, cfg())
    assert est.method == "blend"
    assert est.scale == pytest.approx(1.0, abs=0.15)


def test_confidence_not_high_when_mad_zero(store):
    """P2-1：MAD=0 → 置信度虚高。

    30 分钟采样、速率恒定 0.5 元/小时：所有区间速率被量化压成同一个值 → MAD=0 → sigma=0。
    修复前：`_confidence` 在 rel=0 时失去区分能力，实测 confidence=high（误导用户）。
    修复后：sigma == 0 且样本 ≥3 时降级为 medium，并记 note。
    """
    build_quantized(store, NOW, 0.5, step_hours=0.5)
    est = estimate_time_to_empty(store, CODE, Decimal("3.00"), NOW, cfg())
    assert est.method == "blend"
    assert est.confidence != "high"
    assert est.confidence == "medium"
    assert any("量化" in n for n in est.notes)


def test_daily_attribution_across_midnight(store):
    """P1-5：跨午夜日归属。

    恒定 0.20 元/小时，跨午夜逐小时读数（12-01 00:00 → 12-08 00:00），每日真实消费 4.80 元。
    修复前：日归属按区间「结束时刻」归日，跨午夜的 [23:00, 00:00] 区间整体记到次日 →
            实测首日 4.60（少 0.20）、末日 0.20（只有 1 个区间）。
    修复后：日归属按区间在各自然日内的时长比例分摊，每日消费都应等于 4.80 ± 0.05。
    """
    from dezhi import runtime as runtime_mod

    start = datetime(2026, 12, 1, 0, 0, tzinfo=LOCAL)
    end = datetime(2026, 12, 8, 0, 0, tzinfo=LOCAL)
    n = int((end - start).total_seconds() // 3600)
    for i in range(n + 1):
        add(store, 200.0 - 0.20 * i, start + timedelta(hours=i))

    totals_fn = getattr(runtime_mod, "_daily_totals", None)
    assert totals_fn is not None, "P1-5 未修：runtime 缺少按自然日分摊的 _daily_totals"

    s = settings(cfg())
    rows = store.readings_between(CODE, end - timedelta(days=7), end)
    intervals, _ = _intervals(rows, s)
    totals = totals_fn(intervals, s)
    assert totals, "窗口内应有消费区间"
    for day, value in sorted(totals.items()):
        assert value == pytest.approx(4.80, abs=0.05), f"{day} 日消费 {value}"


