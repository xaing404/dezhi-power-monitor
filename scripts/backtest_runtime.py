#!/usr/bin/env python
"""滚动回测：3 元告警「预计可用时长」旧口径 vs 新口径（docs/12 Phase 1 第 5 步）。

对最近 ``--days`` 天内的每个评估时刻 t（按 ``--step-hours`` 网格遍历）：

    实际消费 = t → t+H 之间的余额下降（区间内出现充值则跳过该窗口）
    旧预测 = daily_burn(7 天首尾割线) × H/24        （summary.estimate_runtime 的速率口径）
    新预测 = projected_spend(近期速率 × 小时画像融合) （dezhi.runtime 的口径）

指标：
    MAE   元/H 窗口内平均绝对误差
    MAPE  平均绝对百分比误差（实际 ≥0.2 元的窗口才计入）
    bias  预测 − 实际 的均值（正 = 高估消费 → 预计可用偏短）
    耗尽子集：窗口内真实耗尽到 ≤0.05 元时，对比 T_pred/T_cons 与真实剩余时长，
              输出 MAPE 与保守覆盖率（T_cons ≤ 真实时长的比例，目标 ≈75%）

用法::

    python scripts/backtest_runtime.py                        # 用 config.yaml + .state/readings.db
    python scripts/backtest_runtime.py --days 30 --horizon 6  # 回看 30 天，6 小时窗口
    python scripts/backtest_runtime.py --json backtest.json   # 结果落盘

只读本地库，不请求平台接口；不修改任何数据。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dezhi.config import load_config  # noqa: E402
from dezhi.runtime import _prepare, estimate_time_to_empty, projected_spend, settings  # noqa: E402
from dezhi.store import ReadingStore  # noqa: E402

FRESH_WINDOW = timedelta(hours=2)      # 评估时刻前 2h 内必须有读数，否则跳过
END_TOLERANCE = timedelta(minutes=30)  # t+H 处 ±30 分钟内要有读数
RECHARGE_EPS = Decimal("0.01")         # 余额上升超过此值视为充值
DEPLETED_BELOW = 0.05                  # 余额 ≤ 此值视为耗尽
MAPE_MIN_ACTUAL = 0.2                  # 实际消费低于此值的窗口不进 MAPE


def _mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _mape(pairs: list[tuple[float, float]]) -> float | None:
    rel = [abs(p - a) / a for p, a in pairs if a >= MAPE_MIN_ACTUAL]
    return None if not rel else statistics.fmean(rel)


def _mae(pairs: list[tuple[float, float]]) -> float | None:
    if not pairs:
        return None
    return statistics.fmean(abs(p - a) for p, a in pairs)


def _bias(pairs: list[tuple[float, float]]) -> float | None:
    if not pairs:
        return None
    return statistics.fmean(p - a for p, a in pairs)


def backtest(
    store: ReadingStore,
    room: str,
    cfg: dict[str, Any],
    *,
    days: int,
    step_hours: float,
    horizon_hours: float,
    now: datetime | None = None,
) -> dict[str, Any]:
    s = settings(cfg)
    moment = now or datetime.now().astimezone()
    start = moment - timedelta(days=days)
    rows = store.readings_between(room, start, moment)
    points = sorted(
        (r["_ts"], Decimal(str(r["amount"])))
        for r in rows
        if r["_ts"] is not None and r.get("amount") is not None
    )
    if len(points) < 10:
        return {"error": f"读数太少（{len(points)} 条），无法回测", "room": room}

    h = float(horizon_hours)
    old_pairs: list[tuple[float, float]] = []
    new_pairs: list[tuple[float, float]] = []
    methods: dict[str, int] = {}
    depletion: list[dict[str, float]] = []
    skipped_recharge = 0
    skipped_sparse = 0
    evaluated = 0

    t = start
    end_limit = moment - timedelta(hours=h)
    while t <= end_limit:
        t += timedelta(hours=step_hours)
        # 评估时刻的余额：t 前 2h 内最新的读数
        before = [(ts, a) for ts, a in points if ts <= t]
        if not before or (t - before[-1][0]) > FRESH_WINDOW:
            skipped_sparse += 1
            continue
        balance_t = before[-1][1]
        # t+H 处的余额：±30 分钟内的读数
        target = t + timedelta(hours=h)
        after = [(ts, a) for ts, a in points if abs((ts - target).total_seconds()) <= END_TOLERANCE.total_seconds()]
        if not after:
            skipped_sparse += 1
            continue
        ts_end, balance_end = min(after, key=lambda p: abs((p[0] - target).total_seconds()))
        if ts_end <= before[-1][0]:
            skipped_sparse += 1
            continue
        # 充值窗口跳过：区间内余额不得上升
        inner = [a for ts, a in points if before[-1][0] < ts < ts_end]
        if any(a - prev > RECHARGE_EPS for prev, a in zip([balance_t] + inner[:-1], inner)):
            skipped_recharge += 1
            continue
        actual = float(balance_t - balance_end)
        if actual < 0:
            skipped_recharge += 1
            continue
        evaluated += 1

        # 旧口径：7 天首尾割线 × H/24
        burn = store.daily_burn(room, days=7, now=t)
        old_pred = float(burn) * h / 24.0 if burn is not None else None

        # 新口径：融合画像投影
        prep = _prepare(store, room, t, s)
        new_pred = projected_spend(prep, t, h) if prep is not None else None
        if prep is not None:
            methods[prep.method] = methods.get(prep.method, 0) + 1

        if old_pred is not None:
            old_pairs.append((old_pred, actual))
        if new_pred is not None:
            new_pairs.append((new_pred, actual))

        # 耗尽子集：窗口内真实耗尽
        if float(min([balance_t] + inner + [balance_end])) <= DEPLETED_BELOW:
            depl_points = [ts for ts, a in zip([before[-1][0]] + [p[0] for p in points
                          if before[-1][0] < p[0] <= ts_end],
                          [balance_t] + inner + [balance_end])
                          if float(a) <= DEPLETED_BELOW]
            if depl_points:
                t_true = (depl_points[0] - t).total_seconds() / 3600.0
                est = estimate_time_to_empty(store, room, balance_t, t, cfg)
                if est.hours_p50 is not None and t_true > 0:
                    depletion.append({
                        "t_true": round(t_true, 2),
                        "t_p50": round(est.hours_p50, 2),
                        "t_cons": round(est.hours_cons, 2) if est.hours_cons is not None else None,
                        "cons_covered": bool(est.hours_cons is not None and est.hours_cons <= t_true),
                        "p50_err": round(abs(est.hours_p50 - t_true) / t_true, 3),
                    })

    return {
        "room": room,
        "window_days": days,
        "horizon_hours": h,
        "step_hours": step_hours,
        "evaluated": evaluated,
        "skipped_recharge": skipped_recharge,
        "skipped_sparse": skipped_sparse,
        "methods": methods,
        "old": {
            "mae": _r(_mae(old_pairs)),
            "mape": _r(_mape(old_pairs), 4),
            "bias": _r(_bias(old_pairs)),
            "n": len(old_pairs),
        },
        "new": {
            "mae": _r(_mae(new_pairs)),
            "mape": _r(_mape(new_pairs), 4),
            "bias": _r(_bias(new_pairs)),
            "n": len(new_pairs),
        },
        "depletion": {
            "n": len(depletion),
            "p50_mape": _r(_mean([d["p50_err"] for d in depletion]), 4),
            "cons_coverage": _r(
                _mean([1.0 if d["cons_covered"] else 0.0 for d in depletion]), 4),
        },
        "samples": sorted(depletion, key=lambda d: d["t_true"])[:20],
    }


def _r(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def main() -> int:
    parser = argparse.ArgumentParser(description="预计可用时长新旧口径回测")
    parser.add_argument("-c", "--config", default=None, help="配置文件路径")
    parser.add_argument("--db", default=None, help="readings.db 路径（默认取配置）")
    parser.add_argument("--room", default=None, help="房间编码（默认取配置）")
    parser.add_argument("--days", type=int, default=30, help="回看天数（默认 30）")
    parser.add_argument("--step", dest="step_hours", type=float, default=6.0, help="评估步长（小时）")
    parser.add_argument("--horizon", dest="horizon_hours", type=float, default=6.0, help="预测窗口（小时）")
    parser.add_argument("--json", dest="json_path", default=None, help="结果写入 JSON 文件")
    args = parser.parse_args()

    cfg = load_config(args.config)
    db_path = args.db or cfg.get("storage", {}).get("sqlite", ".state/readings.db")
    room = args.room or cfg.get("room", {}).get("code") or ""
    if not room:
        print("错误：未指定 --room，配置里也没有 room.code", file=sys.stderr)
        return 2
    store = ReadingStore(db_path)
    result = backtest(
        store, room, cfg,
        days=args.days, step_hours=args.step_hours, horizon_hours=args.horizon_hours,
    )

    if "error" in result:
        print(f"回测失败：{result['error']}", file=sys.stderr)
        return 1

    old, new, dep = result["old"], result["new"], result["depletion"]
    print(f"== 回测 room={room} days={result['window_days']} "
          f"horizon={result['horizon_hours']:.0f}h step={result['step_hours']:.0f}h ==")
    print(f"评估窗口 {result['evaluated']} 个（充值跳过 {result['skipped_recharge']}，"
          f"采样不足跳过 {result['skipped_sparse']}）")
    if result["evaluated"] == 0:
        print("没有可评估的窗口：读数太少或采样间隔与 --horizon 不匹配。"
              "试试减小 --step / --horizon，或积累更多读数后再回测。")
        return 1
    print(f"新口径方法分布：{result['methods'] or '-'}")
    print()
    print(f"{'指标':<14}{'旧口径(日均÷7)':>16}{'新口径(融合画像)':>18}")
    print(f"{'MAE(元/窗口)':<14}{_cell(old['mae']):>16}{_cell(new['mae']):>18}")
    print(f"{'MAPE':<14}{_cell(old['mape']):>16}{_cell(new['mape']):>18}")
    print(f"{'bias(元)':<14}{_cell(old['bias']):>16}{_cell(new['bias']):>18}")
    print()
    print(f"耗尽子集 n={dep['n']}：T_p50 MAPE={_cell(dep['p50_mape'])}，"
          f"保守覆盖率(T_cons≤真实)={_cell(dep['cons_coverage'])}（目标 ≈0.75）")
    if args.json_path:
        Path(args.json_path).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {args.json_path}")

    mae_old, mae_new = old["mae"], new["mae"]
    if mae_old and mae_new:
        improve = (mae_old - mae_new) / mae_old * 100
        print(f"\n结论：新口径 MAE {'降低' if improve >= 0 else '上升'} {abs(improve):.1f}%")
    return 0


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


if __name__ == "__main__":
    raise SystemExit(main())
