"""用只读单房间快照回放小时表预测。参考值是未来扣费的线性插值，无法证明真实断电时间。"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
from importlib import import_module
from itertools import groupby, pairwise
import json
from math import ceil
from pathlib import Path
import sqlite3
from statistics import mean
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dezhi import summary
from dezhi.dashboard import DashboardStore
from dezhi.models import row_amount
from dezhi.store import parse_ts


ZONE = timezone(timedelta(hours=8))
HOUR = timedelta(hours=1)
AMOUNTS = ("0.30", "1", "3", "5", "10", "15")
CFG = {"watch": {"hourly_meter": True, "interval_minutes": 60}}


def _edge(at):
    local = at.astimezone(ZONE)
    bound = local.replace(minute=38, second=59, microsecond=0)
    return bound if local >= bound else bound - HOUR


@dataclass(frozen=True)
class Charge:
    edge: datetime
    at: datetime | None  # 本周期首次观察到下降的时刻
    last: datetime
    cost: Decimal
    issue: str | None


def charges(rows):
    """独立按时钟周期分组。参考扣费取上周期末到本期末，持平未获补查确认时中止。"""
    # 在充值或回升发生前，孤立的大幅下跌可能已错误地越过模拟余额。
    # 连同确认该次回升的时间一起记录，避免跨过留出分界使用纠正证据。
    suspect = {}
    for a, b, c in zip(rows, rows[1:], rows[2:]):
        x, y, z = map(row_amount, (a, b, c))
        if (None not in (x, y, z) and x - y >= 5 and abs(x - z) <= (x - y) / 5
                and c["_ts"] - b["_ts"] <= 3 * HOUR):
            suspect[b["_ts"]] = c["_ts"]
    groups = [(edge, list(g)) for edge, g in groupby(rows, lambda r: _edge(r["_ts"]))]
    result = []
    for (prev, older), (edge, current) in pairwise(groups):
        at, cost = None, Decimal(0)
        last = current[-1]["_ts"]
        issue = "gap" if edge - prev != HOUR else None
        for left, right in pairwise([older[-1], *current]):
            before, after = row_amount(left), row_amount(right)
            if right["_ts"] in suspect:
                last = max(last, suspect[right["_ts"]])
                issue = issue or "invalid"
            elif before is None or after is None or left["_ts"] >= right["_ts"]:
                issue = issue or "invalid"
            elif after > before:
                issue = issue or "recharge"
            elif before > after:
                cost += before - after
                if at is None and not issue:
                    at = right["_ts"]
        if not cost and last < edge.replace(minute=50, second=0):
            issue = issue or "unconfirmed"
        result.append(Charge(edge, at, last, cost, issue))
    return result


def target(series, index, balance, cutoff=None):
    """未来每笔扣费分配到结束于其分界点的一小时，扣掉已过时间。"""
    origin = series[index]
    if cutoff and origin.last >= cutoff:
        return None, "split"
    if origin.issue:
        return None, origin.issue
    for i in range(index + 1, len(series)):
        item = series[i]
        if cutoff and item.last >= cutoff:
            return None, "split"
        if item.issue:
            return None, item.issue
        if item.cost >= balance:
            elapsed = Decimal((item.edge - HOUR - origin.at).total_seconds())
            minutes = elapsed / 60 + balance * 60 / item.cost
            return (minutes, None) if minutes > 0 else (None, "elapsed")
        balance -= item.cost
    return None, "end"


def _metrics(errors):
    if not errors:
        return dict(mae_h=None, over_pct=None, p90_late_h=None)
    late = sorted(max(e, 0) for e in errors)
    return {
        "mae_h": round(float(mean(map(abs, errors))) / 60, 4),
        "over_pct": round(100 * sum(e > 0 for e in errors) / len(errors), 2),
        "p90_late_h": round(float(late[ceil(len(late) * .9) - 1]) / 60, 4),
    }


def summarize(rows, excluded, baseline=False):
    """每项按同一批有参考值且有预测的起点配对。正提前量表示建议早于耗尽。"""
    leads = [actual - advice for actual, _, advice, _ in rows if advice is not None]
    result = {
        "origins": len(rows) + sum(excluded.values()), "paired": len(rows),
        "excluded": dict(excluded),
        "current": _metrics([new - actual for actual, new, _, _ in rows]),
        "recharge": {
            "count": len(leads),
            "on_time_pct": round(100 * sum(d >= 0 for d in leads) / len(leads), 2) if leads else None,
            "lead_h": round(float(mean(leads)) / 60, 4) if leads else None,
        },
    }
    if baseline or (rows and rows[0][3] is not None):
        result["baseline"] = _metrics([old - actual for actual, _, _, old in rows])
    return result


@contextmanager
def _baseline(root):
    """仅加载显式指定的可信旧版源码，单独的包名隔离其相对导入。"""
    spec = importlib.util.spec_from_file_location("_forecast_base", root / "dezhi" / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    old_flag = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(package)
        dashboard = import_module(spec.name + ".dashboard")
        yield package.summary.runtime_forecast, dashboard.DashboardSnapshot
    finally:
        sys.dont_write_bytecode = old_flag
        for name in list(sys.modules):
            if name == spec.name or name.startswith(spec.name + "."):
                del sys.modules[name]


def verify(db: Path, split: datetime, baseline_root: Path | None = None):
    if split.tzinfo is None:
        split = split.replace(tzinfo=ZONE)
    pairs, excluded = defaultdict(list), defaultdict(Counter)
    with DashboardStore(db).snapshot() as store, ExitStack() as stack:
        conn = store.connection
        codes = conn.execute("SELECT DISTINCT room_code FROM readings LIMIT 2").fetchall()
        if len(codes) != 1 or not codes[0][0]:
            raise ValueError("请使用有效的单房间快照")
        code = codes[0][0]
        rows = [dict(r, _ts=parse_ts(r["fetched_at"])) for r in conn.execute(
            "SELECT * FROM readings ORDER BY julianday(fetched_at), id")]
        if any(r["_ts"] is None for r in rows):
            raise ValueError("含无效采样时间，无法排序")
        series = charges(rows)
        if baseline_root:
            old_forecast, old_snapshot = stack.enter_context(_baseline(baseline_root))
            old_store = old_snapshot(conn)
        # 临时视图只在当前只读连接中可见。连模型的辅助查询也取不到预测点后的读数。
        gate = rows[0]["_ts"]
        conn.create_function("visible_until", 0, lambda: gate.isoformat(), deterministic=True)
        conn.execute("CREATE TEMP VIEW readings AS SELECT * FROM main.readings "
                     "WHERE julianday(fetched_at)<=julianday(visible_until())")
        for idx, origin in enumerate(series):
            if origin.at is None or origin.at - rows[0]["_ts"] < 168 * HOUR:
                continue
            gate = origin.at
            phase = "pre" if gate < split else "post"
            for name in AMOUNTS:
                balance = Decimal(name)
                actual, reason = target(series, idx, balance)
                pre_reason = target(series, idx, balance, split)[1] if phase == "pre" else None
                if actual is not None:
                    current = summary.runtime_forecast(store, code, balance, gate, cfg=CFG)
                    new = current.raw_minutes
                    advice = getattr(current, "recharge_minutes", None)
                    old = (old_forecast(old_store, code, balance, gate, cfg=CFG).raw_minutes
                           if baseline_root else None)
                    if new is None or (baseline_root and old is None):
                        reason = "no_prediction"
                for part, why in (("all", reason), (phase, pre_reason or reason)):
                    for bucket in ([name, "low"] if balance <= 3 else [name]):
                        if why:
                            excluded[part, bucket][why] += 1
                        else:
                            pairs[part, bucket].append((actual, new, advice, old))
    return {phase: {name: summarize(pairs[phase, name], excluded[phase, name], bool(baseline_root))
                    for name in (*AMOUNTS, "low")} for phase in ("all", "pre", "post")}


def acceptance_errors(data):
    """按修复文档第 4 节检查已配对的低余额回放，缺失数据不能判为通过。"""
    full, post = data["all"]["low"], data["post"]["low"]
    if not all(r["paired"] and r.get("baseline") for r in (full, post)):
        return ["缺少可比样本或旧版结果"]
    errors = []
    old, new, advice = full["baseline"], full["current"], full["recharge"]
    if full["excluded"].get("no_prediction"):
        errors.append("有参考值的窗口缺少预测")
    if old["mae_h"] <= 0 or new["mae_h"] > old["mae_h"] * .9:
        errors.append("低余额平均绝对误差未降低 10%")
    if post["current"]["mae_h"] > post["baseline"]["mae_h"]:
        errors.append("后段平均绝对误差增加")
    if new["p90_late_h"] > old["p90_late_h"] + .5:
        errors.append("单侧第 90 百分位误差增加超过半小时")
    if advice["count"] != full["paired"] or (advice["on_time_pct"] or 0) < 90:
        errors.append("充值参考缺失或不晚于模拟耗尽的比例不足 90%")
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--split", type=datetime.fromisoformat, required=True, help="北京时间或带时区的 ISO 时间")
    parser.add_argument("--baseline-root", type=Path, help="可信旧版源码根目录，含 dezhi 子目录")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check", action="store_true", help="核验修复文档中的低余额验收阈值，须提供旧版")
    args = parser.parse_args(argv)
    try:
        data = verify(args.db, args.split, args.baseline_root)
    except (sqlite3.Error, OSError, ValueError) as exc:
        parser.error(f"请检查只读单房间快照、时间和参考包（{type(exc).__name__}）")
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        for phase, strata in data.items():
            print(phase)
            for name, row in strata.items():
                print(name, json.dumps(row, ensure_ascii=False))
    if args.check:
        errors = acceptance_errors(data)
        print("验收未通过，" + "，".join(errors) if errors else "低余额回放验收通过", file=sys.stderr)
        return int(bool(errors))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
