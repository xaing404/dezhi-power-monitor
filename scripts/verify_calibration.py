"""在单房间只读快照中，按历史采样时刻比较自动校准前后的时长、充值参考与误差范围。"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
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
from dezhi.store import parse_ts
from scripts.verify_runtime_forecast import CFG, HOUR, ZONE, charges, summarize, target

AMOUNTS = ("0.30", "1", "3", "5")


@dataclass(frozen=True)
class Match:
    at: datetime
    actual: Decimal
    before: Decimal
    after: Decimal
    advice_before: Decimal | None
    advice_after: Decimal | None
    interval: dict | None


def _coverage(items):
    covered = sum(hit for hit, _ in items)
    return dict(count=len(items), covered=covered,
                coverage_pct=round(100 * covered / len(items), 2) if items else None,
                mean_width_h=round(mean(width for _, width in items), 4) if items else None)


def report(rows: list[Match], excluded: dict) -> dict:
    """按看板实际显示的两个端点计覆盖。无范围的配对单列，不计入覆盖率分母。"""
    result = summarize([(r.actual, r.after, r.advice_after, r.before) for r in rows],
                       excluded, baseline=True)
    result["baseline_recharge"] = summarize(
        [(r.actual, r.before, r.advice_before, None) for r in rows], {})["recharge"]
    result["changed"] = sum(r.after != r.before for r in rows)
    for model, field in (("baseline", "before"), ("current", "after")):
        errors = sorted(abs(getattr(r, field) - r.actual) for r in rows)
        result[model]["p90_abs_h"] = (round(float(errors[ceil(.9 * len(errors)) - 1]) / 60, 4)
                                      if errors else None)
    by_source = defaultdict(list)
    for row in rows:
        if row.interval is None:
            continue
        source = row.interval["source"]
        lower, upper = (datetime.fromisoformat(row.interval[key]) for key in ("earliest", "latest"))
        if (source not in ("replay", "observed", "scenario") or lower.tzinfo is None
                or upper.tzinfo is None or lower > upper):
            raise ValueError("误差范围来源、时区或上下界无效")
        actual = row.at + timedelta(minutes=float(row.actual))
        by_source[source].append((lower <= actual <= upper, (upper - lower) / HOUR))
    available = [item for group in by_source.values() for item in group]
    result["range"] = {
        **_coverage(available), "missing": len(rows) - len(available),
        "by_source": {source: _coverage(group) for source, group in by_source.items()},
    }
    return result


def origins(store, start, series):
    """每次 yield 只开放当时已入库的读数。回放不继承事后写入的校准记录。"""
    conn = store.connection
    gate = start
    conn.create_function("visible_until", 0, lambda: gate.isoformat(), deterministic=True)
    conn.execute("CREATE TEMP VIEW readings AS SELECT * FROM main.readings "
                 "WHERE julianday(fetched_at)<=julianday(visible_until())")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='forecast_log'").fetchone():
        conn.execute("CREATE TEMP VIEW forecast_log AS SELECT * FROM main.forecast_log WHERE 0")
    for index, origin in enumerate(series):
        if origin.at is not None and origin.at - start >= 168 * HOUR:
            gate = origin.at
            yield index, origin


def _compare(store, code, balance, at, actual):
    from dezhi.calibration import error_range

    before = summary.runtime_forecast(store, code, balance, at, cfg=CFG, calibrate=False)
    after = summary.runtime_forecast(store, code, balance, at, cfg=CFG)
    if before.raw_minutes is None or after.raw_minutes is None:
        return None
    return Match(at, actual, before.raw_minutes, after.raw_minutes, before.recharge_minutes,
                 after.recharge_minutes, error_range(store, code, after))


def verify(db: Path, split: datetime | None = None) -> dict:
    if split and split.tzinfo is None:
        split = split.replace(tzinfo=ZONE)
    matches, excluded = defaultdict(list), defaultdict(Counter)
    with DashboardStore(db).snapshot() as store:
        conn = store.connection
        codes = conn.execute("SELECT DISTINCT room_code FROM readings LIMIT 2").fetchall()
        if len(codes) != 1 or not codes[0][0]:
            raise ValueError("请使用有效的单房间快照")
        code = codes[0][0]
        rows = [dict(r, _ts=parse_ts(r["fetched_at"])) for r in conn.execute(
            "SELECT * FROM readings ORDER BY julianday(fetched_at), id")]
        if any(r["_ts"] is None for r in rows):
            raise ValueError("无法排序无效采样时间")
        series = charges(rows)
        for index, origin in origins(store, rows[0]["_ts"], series):
            for name in AMOUNTS:
                balance = Decimal(name)
                actual, reason = target(series, index, balance)
                row = _compare(store, code, balance, origin.at, actual) if actual is not None else None
                if row is None:
                    reason = reason or "no_prediction"
                phases = {"all": reason}
                if split:
                    if origin.at < split:
                        phases["pre"] = target(series, index, balance, split)[1] or reason
                    else:
                        phases["post"] = reason
                for phase, why in phases.items():
                    for bucket in ((name, "low") if balance <= 3 else (name,)):
                        if not why and row is not None:
                            matches[phase, bucket].append(row)
                        else:
                            excluded[phase, bucket][why] += 1
    return {phase: {name: report(matches[phase, name], excluded[phase, name])
                    for name in (*AMOUNTS, "low")}
            for phase in (("all", "pre", "post") if split else ("all",))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="只读单房间 SQLite 快照")
    parser.add_argument("--split", type=datetime.fromisoformat, help="可选的前后段分界，默认北京时间")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        data = verify(args.db, args.split)
    except (sqlite3.Error, OSError, ValueError) as exc:
        parser.error(f"请检查快照、分界时间及区间证据（{type(exc).__name__}）")
    if args.json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        for phase, groups in data.items():
            for name, group in groups.items():
                print(phase, name, json.dumps(group, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
