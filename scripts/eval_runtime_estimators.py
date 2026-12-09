#!/usr/bin/env python
"""估算器横向评测：带已知真值的仿真回测。

回答的问题：「预计可用时长」改用「最近几小时平均每小时耗电量」是否更精确？

做法：构造 7 种已知真实消费函数 r(t) 的场景，按真实采样/量化/平台刷新滞后生成
readings 写入临时 SQLite，然后对每个评估时刻 t：

    T_true = 满足 ∫_t^{t+T} r(τ)dτ = 余额 的时长（数值积分，1 分钟步长）
    T_pred = 各估算器只看「量化 + 采样 + 滞后」后的读数给出的估计

估算器只允许看到读数，不允许看到 r(t)。指标：

    MAPE      mean(|T_pred - T_true| / T_true)        越小越好
    rel_bias  mean(T_pred - T_true) / mean(T_true)    正 = 高估可用时长（危险）
    safe      P(T_pred <= T_true)                     保守覆盖率，越高越安全
    avail     P(T_pred is not None)                   可用率

用法::

    python scripts/eval_runtime_estimators.py                 # 全部场景
    python scripts/eval_runtime_estimators.py --scenario diurnal
    python scripts/eval_runtime_estimators.py --json out.json

只读代码 + 临时库，不触碰 .state/readings.db，不请求平台接口。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dezhi import summary as S  # noqa: E402
from dezhi.models import BalanceReading, Room  # noqa: E402
from dezhi.runtime import estimate_time_to_empty, settings  # noqa: E402
from dezhi.store import ReadingStore  # noqa: E402

TZ = timezone(timedelta(hours=8))
ROOM = "EVAL_ROOM"
SIM_DAYS = 16
EVAL_FROM_DAY = 8          # 前 8 天只用于给估算器积累历史
BALANCES = (Decimal("3.00"), Decimal("10.00"), Decimal("30.00"))
T_CAP_HOURS = 24 * 30      # T_true 超过 30 天视为右删失，跳过


# ------------------------------------------------------------------ 场景定义
@dataclass
class Scenario:
    """一个已知真值的消费场景。

    rate(t)          真实瞬时消费率（元/小时）
    sample_hours(t)  该时刻的采样间隔（小时），用于模拟不规则采样
    refresh_hours    平台余额刷新周期（小时）；None 表示余额连续可见
    recharge         是否在仿真中插入充值
    """

    key: str
    title: str
    note: str
    rate: Callable[[datetime], float]
    sample_hours: Callable[[datetime], float] = lambda _t: 1.0
    refresh_hours: float | None = None
    recharge: bool = False
    quantize: bool = True


def _diurnal(t: datetime) -> float:
    """宿舍典型昼夜曲线：夜间待机、白天上课、晚间高峰。日均 ≈3.26 元。"""
    h = t.hour
    if h < 7:
        return 0.02
    if h < 9:
        return 0.15
    if h < 18:
        return 0.08
    return 0.35


def _step_up(t: datetime) -> float:
    """第 10 天 18:00 起持续高耗（空调/取暖常开）：0.10 → 0.60 元/小时。"""
    pivot = datetime(2026, 12, 10, 18, 0, tzinfo=TZ)
    return 0.60 if t >= pivot else 0.10


def _step_revert(t: datetime) -> float:
    """高耗只持续 2 小时就回落：考验估算器会不会把短时尖峰当常态。"""
    a = datetime(2026, 12, 10, 18, 0, tzinfo=TZ)
    b = datetime(2026, 12, 10, 20, 0, tzinfo=TZ)
    return 0.60 if a <= t < b else 0.10


def _irregular(t: datetime) -> float:
    """采样间隔在 10 分钟 ~ 6 小时之间抖动（对应真实库的中位 4 分钟 / 最大 23 小时）。"""
    cycle = [1 / 6, 0.5, 1.0, 1.0, 2.0, 0.25, 6.0, 1.0]
    return cycle[(t.day * 24 + t.hour) % len(cycle)]


SCENARIOS: list[Scenario] = [
    Scenario("stationary", "平稳消耗", "速率恒定 0.15 元/小时，60 分钟采样",
             lambda _t: 0.15),
    Scenario("diurnal", "昼夜周期", "夜间 0.02 / 白天 0.08 / 晚间 0.35，日均 ≈3.26 元",
             _diurnal),
    Scenario("step_up", "阶跃上升", "第 10 天 18:00 起 0.10 → 0.60 并保持",
             _step_up),
    Scenario("step_revert", "短时尖峰", "高耗仅持续 2 小时后回落 0.10",
             _step_revert),
    Scenario("lag", "平台刷新滞后", "真实 0.20 元/小时，但平台每 3 小时才刷新余额",
             lambda _t: 0.20, refresh_hours=3.0),
    Scenario("sparse", "不规则采样", "昼夜曲线 + 采样间隔 10 分钟~6 小时抖动",
             _diurnal, sample_hours=_irregular),
    Scenario("lowpower", "低耗待机", "0.008 元/小时（10W），低于 0.01 元量化门槛",
             lambda _t: 0.008),
    Scenario("recharge", "含充值", "平稳 0.15 元/小时，每 3 天充值 30 元",
             lambda _t: 0.15, recharge=True),
]


# ------------------------------------------------------------------ 仿真
def _quantize(value: float) -> Decimal:
    """模拟平台 2 位小数返回。"""
    return Decimal(f"{value:.2f}")


def simulate(sc: Scenario) -> ReadingStore:
    """生成读数并写入临时库。

    余额按 1 分钟步长积分（保证与 rate() 的量纲一致），但只在采样时刻落库；
    落库值是「平台刷新滞后 + 2 位小数量化」之后的结果，估算器只能看到它。
    """
    tmp = tempfile.mkdtemp(prefix="dezhi-eval-")
    store = ReadingStore(Path(tmp) / "eval.db")

    start = datetime(2026, 12, 1, 0, 0, tzinfo=TZ)
    end = start + timedelta(days=SIM_DAYS)
    balance = 200.0
    step = timedelta(minutes=1)

    t = start
    next_sample = start
    last_refresh_at = start
    last_refresh_balance = balance
    next_recharge = start + timedelta(days=3)
    while t <= end:
        balance -= sc.rate(t) / 60.0            # 1 分钟 = 1/60 小时
        if sc.recharge and t >= next_recharge:
            balance += 30.0
            next_recharge += timedelta(days=3)
        if sc.refresh_hours is None or \
                (t - last_refresh_at).total_seconds() / 3600.0 >= sc.refresh_hours:
            last_refresh_at, last_refresh_balance = t, balance
        visible = last_refresh_balance if sc.refresh_hours else balance
        if t >= next_sample:
            store.save(BalanceReading(
                amount=_quantize(visible) if sc.quantize else Decimal(str(visible)),
                unit="CNY", room=Room(room_code=ROOM), status="normal",
                source_path="chargeTypeDetail.balance", fetched_at=t,
            ))
            next_sample = t + timedelta(hours=sc.sample_hours(t))
        t += step
    return store


def true_time_to_empty(sc: Scenario, t: datetime, balance: Decimal) -> float | None:
    """数值求 T_true：∫_t^{t+T} r = balance。超过 T_CAP_HOURS 返回 None（右删失）。

    直接对真实 rate() 积分，与仿真出的余额轨迹无关——评估的是「若此刻余额为 X，
    还能用多久」，这样余额水平与场景解耦，可以同时考察 3/10/30 元三档。
    """
    if balance <= 0:
        return None
    need = float(balance)
    acc = 0.0
    cursor = t
    step = timedelta(minutes=1)
    limit = t + timedelta(hours=T_CAP_HOURS)
    while cursor < limit:
        acc += sc.rate(cursor) / 60.0
        if acc >= need:
            return (cursor - t).total_seconds() / 3600.0 + (1 / 60.0)
        cursor += step
    return None


# ------------------------------------------------------------------ 估算器
def _recent_intervals(store: ReadingStore, t: datetime, hours: float) -> list[dict]:
    """最近 hours 小时内的消费区间（gap 10 分钟 ~ 3 小时，delta > 0）。"""
    rows = store.readings_between(ROOM, t - timedelta(hours=hours), t)
    out: list[dict] = []
    prev: tuple[Decimal, datetime] | None = None
    for row in rows:
        ts, amount = row.get("_ts"), row.get("amount")
        if ts is None or amount is None:
            continue
        amount = Decimal(str(amount))
        if prev is not None:
            gap = (ts - prev[1]).total_seconds() / 3600.0
            delta = prev[0] - amount
            if 10 / 60.0 <= gap <= 3.0 and delta > 0:
                out.append({"gap": gap, "delta": delta, "rate": float(delta) / gap})
        prev = (amount, ts)
    return out


def est_recent_median(store, sc, t, bal, hours: float) -> float | None:
    """R-median：最近 hours 小时逐区间速率的中位数。"""
    ivs = _recent_intervals(store, t, hours)
    if len(ivs) < 2:
        return None
    r = statistics.median(iv["rate"] for iv in ivs)
    return float(bal) / r if r > 0 else None


def est_recent_ratio(store, sc, t, bal, hours: float) -> float | None:
    """R-ratio：最近 hours 小时 Σdelta / Σgap（比率估计量）。"""
    ivs = _recent_intervals(store, t, hours)
    if len(ivs) < 2:
        return None
    tot_d = sum(float(iv["delta"]) for iv in ivs)
    tot_g = sum(iv["gap"] for iv in ivs)
    r = tot_d / tot_g if tot_g > 0 else 0.0
    return float(bal) / r if r > 0 else None


def est_dailyburn(store, sc, t, bal) -> float | None:
    """A：daily_burn 7 天首尾净额斜率（report/trend/watch 现用口径）。"""
    burn = store.daily_burn(ROOM, days=7, now=t)
    if not burn or burn <= 0:
        return None
    return S.estimate_runtime(bal, burn)[1]


def est_avg7(store, sc, t, bal) -> float | None:
    """B：window_usage ÷ 固定 7（日报/周报/3 元邮件日均行现用口径）。"""
    w = S.window(store, ROOM, t - timedelta(days=7), t)
    avg = S._avg_per_day(w, 7)
    return S.estimate_runtime(bal, avg)[1] if avg else None


def est_avg_coverage(store, sc, t, bal) -> float | None:
    """B'：window_usage ÷ 实际覆盖天数（P1-2 修法）。"""
    w = S.window(store, ROOM, t - timedelta(days=7), t)
    if not w.sufficient or w.spend is None or w.coverage_hours <= 0:
        return None
    avg = (w.spend / Decimal(str(w.coverage_hours / 24.0))).quantize(Decimal("0.01"))
    return S.estimate_runtime(bal, avg)[1]


def est_runtime(store, sc, t, bal) -> float | None:
    """C：dezhi/runtime.py 当前实现（mode=on 时的展示口径）。"""
    cfg = {"stats": {"timezone": "Asia/Shanghai", "runtime": {"mode": "on"}}}
    return estimate_time_to_empty(store, ROOM, bal, t, cfg).hours_p50


# ---- 修复版原型（验证 docs/14 的 P0-1/2/3 + P1-1 修法是否有效） ----
def _fixed_prepare(store: ReadingStore, t: datetime, s: dict) -> dict | None:
    """修复版数据准备：零消费区间计入覆盖、近期速率改比率估计量。"""
    rows = store.readings_between(ROOM, t - timedelta(days=s["history_days"]), t)
    if len(rows) < 2:
        return None

    min_gap, max_gap = s["min_gap_minutes"] / 60.0, s["max_gap_minutes"] / 60.0
    ivs: list[dict] = []
    prev: tuple[Decimal, datetime] | None = None
    for row in rows:
        ts, amount = row.get("_ts"), row.get("amount")
        if ts is None or amount is None:
            continue
        amount = Decimal(str(amount))
        if prev is not None:
            gap = (ts - prev[1]).total_seconds() / 3600.0
            delta = prev[0] - amount
            if min_gap <= gap <= max_gap and delta >= 0:      # P0-2：保留 delta == 0
                ivs.append({
                    "start": prev[1], "end": ts, "gap": gap, "delta": delta,
                    "rate": float(delta) / gap, "zero": delta == 0,
                })
        prev = (amount, ts)
    ivs = [iv for iv in ivs if iv["rate"] <= s["max_rate"]]
    if not ivs:
        return None

    recent = [iv for iv in ivs if iv["end"] >= t - timedelta(hours=s["recent_hours"])]
    # P1-1：比率估计量 Σdelta/Σgap，且纳入零消费区间（只排除充值造成的负 delta）
    tot_d = sum(float(iv["delta"]) for iv in recent)
    tot_g = sum(iv["gap"] for iv in recent)
    r_recent = tot_d / tot_g if (tot_g > 0 and len(recent) >= s["min_intervals"]) else None

    by_day: dict[str, list[dict]] = {}
    for iv in ivs:
        by_day.setdefault(iv["end"].date().isoformat(), []).append(iv)
    daily, shares = [], []
    for _key, items in sorted(by_day.items()):
        total = sum(float(iv["delta"]) for iv in items)
        cov = sum(iv["gap"] for iv in items)                  # P0-2：含零消费区间
        if total <= 0 or len(items) < s["min_day_intervals"] or cov < s["min_day_coverage_hours"]:
            continue
        daily.append(total)
        hour_sum = [0.0] * 24
        for iv in items:
            for h, share in _hour_shares_local(iv["start"], iv["end"]).items():
                hour_sum[h] += float(iv["delta"]) * share
        shares.append([x / total for x in hour_sum])

    d_hist = statistics.median(daily) if len(daily) >= s["min_profile_days"] else None
    if d_hist is None:
        return {"r_recent": r_recent, "daily": None, "profile": [1 / 24] * 24,
                "scale": 1.0, "n_recent": len(recent)}

    flat = [statistics.median(sh[h] for sh in shares) for h in range(24)]
    half = s["smoothing_hours"] // 2
    smooth = [sum(flat[(h + o) % 24] for o in range(-half, half + 1)) / (2 * half + 1)
              for h in range(24)]
    tot = sum(smooth) or 1.0
    profile = [x / tot for x in smooth]

    # P1-6：scale 分母用「历史画像在同一近期窗口上的平均速率」，而非当前单小时
    scale = 1.0
    if r_recent:
        window_h = s["recent_hours"]
        acc, cur = 0.0, t - timedelta(hours=window_h)
        while cur < t:
            nxt = min(cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), t)
            acc += profile[cur.hour] * (nxt - cur).total_seconds() / 3600.0
            cur = nxt
        r_hist_win = d_hist * acc / window_h
        if r_hist_win > 0:
            n = float(len(recent))
            w = min(max(n / (n + s["shrink_k"]), s["weight_min"]), s["weight_max"])
            scale = min(max(w * (r_recent / r_hist_win) + (1 - w),
                            s["scale_min"]), s["scale_max"])
    return {"r_recent": r_recent, "daily": d_hist, "profile": profile,
            "scale": scale, "n_recent": len(recent)}


def _hour_shares_local(start: datetime, end: datetime) -> dict[int, float]:
    shares: dict[int, float] = {}
    cursor = start
    while cursor < end:
        nxt = min(cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), end)
        h = cursor.hour
        shares[h] = shares.get(h, 0.0) + (nxt - cursor).total_seconds() / 3600.0
        cursor = nxt
    total = sum(shares.values()) or 1.0
    return {h: v / total for h, v in shares.items()}


def _integrate(bal: Decimal, t: datetime, daily: float, profile: list[float],
               scale: float, s: dict) -> float:
    """时间积分求 T。P0-1：不再用 min_rate 上抬（它会把低耗房间的速率抬成 0.01）；
    P0-3：超过积分上限返回上限值而非 None。"""
    remaining = float(bal)
    horizon = s["max_horizon_days"] * 24.0
    cursor, elapsed = t, 0.0
    while elapsed < horizon:
        nxt = min(cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1),
                  t + timedelta(hours=horizon))
        dt = (nxt - cursor).total_seconds() / 3600.0
        rate = daily * profile[cursor.hour] * scale
        if rate <= 0:
            cursor, elapsed = nxt, elapsed + dt
            continue
        if remaining <= rate * dt:
            return elapsed + remaining / rate
        remaining -= rate * dt
        cursor, elapsed = nxt, elapsed + dt
    return horizon


def est_runtime_fixed(store, sc, t, bal) -> float | None:
    """C''：修复版（近期比率速率 + 小时画像积分 + 三项 P0/P1 修法）。"""
    s = settings({"stats": {"timezone": "Asia/Shanghai"}})
    prep = _fixed_prepare(store, t, s)
    if prep is None:
        return None
    if prep["daily"] is None:
        return float(bal) / prep["r_recent"] if prep["r_recent"] else None
    return _integrate(bal, t, prep["daily"], prep["profile"], prep["scale"], s)


def est_runtime_adaptive(store, sc, t, bal) -> float | None:
    """C'''：C'' + 自适应权重（近期/历史偏离大时把权重推向 weight_max）。"""
    s = settings({"stats": {"timezone": "Asia/Shanghai"}})
    prep = _fixed_prepare(store, t, s)
    if prep is None:
        return None
    if prep["daily"] is None:
        return float(bal) / prep["r_recent"] if prep["r_recent"] else None
    scale, daily, profile = prep["scale"], prep["daily"], prep["profile"]
    r_recent = prep["r_recent"]
    if r_recent:
        window_h = s["recent_hours"]
        acc, cur = 0.0, t - timedelta(hours=window_h)
        while cur < t:
            nxt = min(cur.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), t)
            acc += profile[cur.hour] * (nxt - cur).total_seconds() / 3600.0
            cur = nxt
        r_hist_win = daily * acc / window_h
        if r_hist_win > 0:
            import math
            ratio = r_recent / r_hist_win
            dev = abs(math.log2(ratio)) if ratio > 0 else 0.0
            n = float(prep["n_recent"])
            base = min(max(n / (n + s["shrink_k"]), s["weight_min"]), s["weight_max"])
            w = min(max(base, min(1.0, dev / 2.0)), s["weight_max"])
            scale = min(max(w * ratio + (1 - w), s["scale_min"]), s["scale_max"])
    return _integrate(bal, t, daily, profile, scale, s)


# ------------------------------------------------------------------ 评测
ESTIMATORS: list[tuple[str, str, Callable]] = [
    ("A_dailyburn", "A · daily_burn 7天净额斜率", est_dailyburn),
    ("B_avg7", "B · window_usage ÷ 固定7", est_avg7),
    ("B_avgcov", "B' · ÷ 实际覆盖天数", est_avg_coverage),
    ("R_med_1h", "R-median · 最近1小时", lambda *a: est_recent_median(*a, 1.0)),
    ("R_med_3h", "R-median · 最近3小时", lambda *a: est_recent_median(*a, 3.0)),
    ("R_med_6h", "R-median · 最近6小时", lambda *a: est_recent_median(*a, 6.0)),
    ("R_med_24h", "R-median · 最近24小时", lambda *a: est_recent_median(*a, 24.0)),
    ("R_rat_1h", "R-ratio · 最近1小时", lambda *a: est_recent_ratio(*a, 1.0)),
    ("R_rat_3h", "R-ratio · 最近3小时", lambda *a: est_recent_ratio(*a, 3.0)),
    ("R_rat_6h", "R-ratio · 最近6小时", lambda *a: est_recent_ratio(*a, 6.0)),
    ("R_rat_24h", "R-ratio · 最近24小时", lambda *a: est_recent_ratio(*a, 24.0)),
    ("C_runtime", "C · runtime.py 现实现", est_runtime),
    ("C_fixed", "C'' · 修复版(三项修法)", est_runtime_fixed),
    ("C_adapt", "C''' · +自适应权重", est_runtime_adaptive),
]


def evaluate(sc: Scenario, eval_step_hours: float = 3.0) -> dict:
    store = simulate(sc)
    start = datetime(2026, 12, 1, 0, 0, tzinfo=TZ) + timedelta(days=EVAL_FROM_DAY)
    end = datetime(2026, 12, 1, 0, 0, tzinfo=TZ) + timedelta(days=SIM_DAYS) - timedelta(hours=1)

    pairs: dict[str, list[tuple[float, float]]] = {k: [] for k, _, _ in ESTIMATORS}
    n_points = 0
    t = start
    while t <= end:
        for bal in BALANCES:
            t_true = true_time_to_empty(sc, t, bal)
            if t_true is None or t_true <= 0:
                continue
            n_points += 1
            for key, _label, fn in ESTIMATORS:
                try:
                    pred = fn(store, sc, t, bal)
                except Exception:  # noqa: BLE001 - 估算器异常本身也是评测结果
                    pred = None
                if pred is not None and pred > 0:
                    pairs[key].append((float(pred), t_true))
        t += timedelta(hours=eval_step_hours)

    rows = []
    for key, label, _fn in ESTIMATORS:
        ps = pairs[key]
        if not ps:
            rows.append({"key": key, "label": label, "n": 0, "avail": 0.0,
                         "mape": None, "rel_bias": None, "safe": None})
            continue
        mape = statistics.fmean(abs(p - a) / a for p, a in ps)
        rel_bias = statistics.fmean(p - a for p, a in ps) / statistics.fmean(a for _p, a in ps)
        safe = statistics.fmean(1.0 if p <= a else 0.0 for p, a in ps)
        rows.append({
            "key": key, "label": label, "n": len(ps),
            "avail": round(len(ps) / n_points, 4) if n_points else 0.0,
            "mape": round(mape, 4), "rel_bias": round(rel_bias, 4), "safe": round(safe, 4),
        })
    return {"scenario": sc.key, "title": sc.title, "note": sc.note,
            "points": n_points, "rows": rows}


def _cell(v: float | None, pct: bool = True) -> str:
    if v is None:
        return "-"
    return f"{v * 100:.1f}%" if pct else f"{v:.3f}"


def main() -> int:
    ap = argparse.ArgumentParser(description="预计可用时长估算器横向评测")
    ap.add_argument("--scenario", default=None, help="只跑指定场景 key")
    ap.add_argument("--json", dest="json_path", default=None, help="结果写入 JSON")
    args = ap.parse_args()

    scenarios = [s for s in SCENARIOS if not args.scenario or s.key == args.scenario]
    if not scenarios:
        print(f"未知场景：{args.scenario}；可选 {[s.key for s in SCENARIOS]}", file=sys.stderr)
        return 2

    all_results = []
    for sc in scenarios:
        res = evaluate(sc)
        all_results.append(res)
        print(f"\n{'=' * 96}")
        print(f"场景 {sc.key} · {sc.title}  —— {sc.note}")
        print(f"评估点 {res['points']} 个（余额 {', '.join(str(b) for b in BALANCES)} 元 × 每 3 小时）")
        print(f"{'-' * 96}")
        print(f"{'估算器':<28}{'可用率':>9}{'MAPE':>10}{'相对偏差':>11}{'保守率':>9}")
        for r in res["rows"]:
            print(f"{r['label']:<28}{_cell(r['avail']):>9}{_cell(r['mape']):>10}"
                  f"{_cell(r['rel_bias']):>11}{_cell(r['safe']):>9}")
        print("  相对偏差 >0 = 高估可用时长（危险）；保守率 = P(预测 ≤ 真实)")

    if args.json_path:
        Path(args.json_path).write_text(
            json.dumps(all_results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {args.json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
