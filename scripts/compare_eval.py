#!/usr/bin/env python
"""对比两次评测 JSON 的指定估算器行，逐场景输出变化量。

用法：
    python scripts/compare_eval.py .state/eval_baseline.json .state/eval_after.json [C_runtime C_fixed]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def load(path: str) -> dict[str, dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {sc["scenario"]: sc for sc in data}


def row(sc: dict, key: str) -> dict | None:
    for r in sc["rows"]:
        if r["key"] == key:
            return r
    return None


def pct(v):
    return "-" if v is None else f"{v * 100:.1f}%"


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    before, after = load(sys.argv[1]), load(sys.argv[2])
    keys = sys.argv[3:] or ["C_runtime", "C_fixed"]
    for key in keys:
        print(f"\n===== {key} =====")
        print(f"{'场景':<14}{'MAPE前':>9}{'MAPE后':>9}{'Δpp':>8}"
              f"{'偏差前':>9}{'偏差后':>9}{'保守前':>9}{'保守后':>9}{'可用前':>9}{'可用后':>9}")
        for name in before:
            b, a = row(before[name], key), row(after.get(name, {"rows": []}), key)
            if b is None or a is None:
                continue
            dm = "-" if (b["mape"] is None or a["mape"] is None) else \
                f"{(a['mape'] - b['mape']) * 100:+.1f}"
            print(f"{name:<14}{pct(b['mape']):>9}{pct(a['mape']):>9}{dm:>8}"
                  f"{pct(b['rel_bias']):>9}{pct(a['rel_bias']):>9}"
                  f"{pct(b['safe']):>9}{pct(a['safe']):>9}"
                  f"{pct(b['avail']):>9}{pct(a['avail']):>9}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
