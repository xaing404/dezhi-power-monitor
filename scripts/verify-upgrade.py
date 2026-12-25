"""升级后自检：数据完整性 + 服务可用性。

只读：不写库、不发邮件、不请求网关（不消耗平台配额），全部通过 ``docker exec``
在容器内执行，避免宿主机直接打开卷内 SQLite 造成锁竞争。

用法::

    python scripts/verify-upgrade.py
    python scripts/verify-upgrade.py --baseline dist/backup-2026-12-09-pre-1.3.3/pre-state.json
    python scripts/verify-upgrade.py --container dezhi-electricity --max-age-hours 3

退出码：0 全部 PASS / SKIP；1 存在 FAIL。

检查项：

    C1 容器在运行，且镜像标签符合预期
    C2 镜像内 ``dezhi.__version__``
    C3 命名卷挂载在 ``/app/.state``（数据在卷里，不在容器层）
    C4 ``pragma integrity_check``
    C5 与基线比对：历史读数 / alerts 的 sha256 是否逐字节一致（升级不得改动历史）
    C6 最新读数新鲜度（服务是否还在采数）
    C7 邮件渲染冒烟：3 元提醒正文必须含「预计可用」行
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

SNIPPET = r"""
import hashlib, json, sqlite3
from datetime import datetime
from decimal import Decimal

import dezhi
from dezhi.config import load_config
from dezhi.models import BalanceReading, Room, row_amount
from dezhi.notify import render_repeat
from dezhi.dashboard import DashboardSnapshot
from dezhi.store import parse_ts
from dezhi.summary import repeat_context

cfg = load_config("/app/config.yaml")
db = "/app/.state/readings.db"
con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
con.row_factory = sqlite3.Row
con.execute("BEGIN")
cur = con.cursor()


def digest(sql):
    h = hashlib.sha256()
    for row in cur.execute(sql):
        h.update(("|".join("" if v is None else str(v) for v in row) + "\n").encode())
    return h.hexdigest()


out = {
    "version": dezhi.__version__,
    "integrity": cur.execute("pragma integrity_check").fetchone()[0],
    "count": cur.execute("select count(*) from readings").fetchone()[0],
    "max_id": cur.execute("select max(id) from readings").fetchone()[0],
    "max_at": cur.execute("select max(fetched_at) from readings").fetchone()[0],
    "alerts": cur.execute("select count(*) from alerts").fetchone()[0],
    "all_sha": digest("select id,room_code,amount,unit,fetched_at from readings order by id"),
    "alerts_sha": digest(
        "select id,room_code,amount,status,reason,kind,created_at,sent_at from alerts order by id"
    ),
}

room_cfg = cfg.get("room") or {}
target = room_cfg.get("code")
if not target:
    raise SystemExit("未指定目标房间")
row = cur.execute(
    "select * from readings where room_code=? order by julianday(fetched_at) desc, id desc limit 1",
    (target,),
).fetchone()
if not row or row_amount(dict(row)) is None or parse_ts(row["fetched_at"]) is None:
    raise SystemExit("目标房间缺少有效的最新读数")
out["last_at"] = parse_ts(row["fetched_at"]).isoformat()
price = cfg.get("stats", {}).get("unit_price")
reading = BalanceReading(
    amount=row_amount(dict(row)),
    room=Room(room_code=room_cfg.get("code"), room_id=room_cfg.get("id"),
              room_type=room_cfg.get("type"), name=room_cfg.get("name")),
    fetched_at=parse_ts(row["fetched_at"]),
    unit_price=Decimal(str(price)) if price else None,
)
ctx = repeat_context(DashboardSnapshot(con), reading,
                     unit_price=reading.unit_price, cfg=cfg)
subject, body, _html = render_repeat(reading, cfg, **ctx)
con.close()
out["has_runtime_row"] = "预计可用" in body
out["mode"] = (ctx.get("runtime") or {}).get("mode")

# C8：确认本轮新增模块与依赖真的进了镜像，而不是构建上下文漏拷
import importlib
for _mod in ("charts", "consumption", "digest", "forecast", "calibration", "forecast_log", "levels", "polling", "runtime"):
    try:
        importlib.import_module("dezhi." + _mod)
    except Exception as _exc:  # noqa: BLE001
        out.setdefault("modules_missing", []).append(f"dezhi.{_mod} ({_exc})")
try:
    import matplotlib
    out["has_matplotlib"] = True
    out["matplotlib_version"] = matplotlib.__version__
except Exception:  # noqa: BLE001
    out["has_matplotlib"] = False
    out["matplotlib_version"] = None
out["cfg_levels"] = bool((cfg.get("alert") or {}).get("levels"))
out["cfg_charts"] = bool((cfg.get("stats") or {}).get("charts"))
out["cfg_runtime"] = ((cfg.get("stats") or {}).get("runtime") or {}).get("mode")
print(json.dumps(out, ensure_ascii=False))
"""


SNIPPET_HIST = r"""
import hashlib, json, sqlite3, sys

base_read_id = int(sys.argv[1])
base_alert_id = int(sys.argv[2]) if len(sys.argv) > 2 else base_read_id
cur = sqlite3.connect("file:/app/.state/readings.db?mode=ro", uri=True).cursor()


def digest(sql, params=()):
    h = hashlib.sha256()
    for row in cur.execute(sql, params):
        h.update(("|".join("" if v is None else str(v) for v in row) + "\n").encode())
    return h.hexdigest()


print(json.dumps({
    "readings": digest(
        "select id,room_code,amount,unit,fetched_at from readings "
        "where id<=? order by id", (base_read_id,)
    ),
    "alerts": digest(
        "select id,room_code,amount,status,reason,kind,created_at,sent_at from alerts "
        "where id<=? order by id", (base_alert_id,)
    ),
}))
"""


def run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return 1, "Docker 命令不可用或超时"
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    return proc.returncode, text


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def add(self, name: str, status: str, detail: str) -> None:
        self.rows.append((name, status, detail))

    def dump(self) -> int:
        width = max(len(n) for n, _, _ in self.rows) + 2
        for name, status, detail in self.rows:
            print(f"{name:<{width}}{status:<6}{detail}")
        fails = sum(1 for _, s, _ in self.rows if s == "FAIL")
        passes = sum(1 for _, s, _ in self.rows if s == "PASS")
        skips = sum(1 for _, s, _ in self.rows if s == "SKIP")
        print("-" * 88)
        print(f"PASS {passes}   FAIL {fails}   SKIP {skips}")
        return 1 if fails else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="升级后自检：数据完整性 + 服务可用性")
    ap.add_argument("--container", default="dezhi-electricity")
    ap.add_argument("--expect-image", default=os.environ.get("DEZHI_IMAGE") or
                    "dezhi-electricity:1.14.0-hourly-private")
    ap.add_argument("--expect-volume", default="dezhi-state")
    ap.add_argument("--expect-id", default="", help="可选，核对实际镜像 sha256 ID")
    ap.add_argument("--expect-version", default="1.14.0",
                    help="镜像内 dezhi.__version__ 期望值；传空串可跳过断言")
    ap.add_argument("--baseline", default="", help="升级前导出的 pre-state.json")
    ap.add_argument("--max-age-hours", type=float, default=3.0,
                    help="最新读数允许的最大年龄（小时）")
    args = ap.parse_args()

    if not math.isfinite(args.max_age_hours) or args.max_age_hours <= 0:
        ap.error("--max-age-hours 须为正数")
    rep = Report()

    # C1 容器与镜像
    code, out = run(["docker", "inspect", args.container, "--format",
                     "{{.State.Status}}|{{.Config.Image}}|{{.Image}}|{{json .Mounts}}"])
    if code != 0:
        rep.add("C1 容器运行", "FAIL", out.splitlines()[0] if out else "docker inspect 失败")
        return rep.dump()
    try:
        status, image, image_id, mounts = out.split("|", 3)
    except ValueError:
        rep.add("C1 容器运行", "FAIL", "无法识别容器状态")
        return rep.dump()
    if status != "running":
        rep.add("C1 容器运行", "FAIL", f"status={status}")
    elif args.expect_image and image != args.expect_image:
        rep.add("C1 容器运行", "FAIL", f"镜像 {image} ≠ 期望 {args.expect_image}")
    else:
        rep.add("C1 容器运行", "PASS", f"{image} / {status}")
    rep.add("C1b 镜像摘要", "FAIL" if args.expect_id and image_id != args.expect_id else "PASS",
            image_id if args.expect_id else f"{image_id}（仅记录）")

    # C3 卷挂载（容器层里的数据会随容器删除而消失，必须在命名卷上）
    try:
        mount_list = json.loads(mounts)
    except json.JSONDecodeError:
        mount_list = []
    state_mount = next((m for m in mount_list if m.get("Destination") == "/app/.state"), None)
    if not state_mount:
        rep.add("C3 数据卷挂载", "FAIL", "/app/.state 未挂载，数据会落在容器层")
    elif (state_mount.get("Type") != "volume" or state_mount.get("RW") is not True
          or state_mount.get("Name") != args.expect_volume):
        rep.add("C3 数据卷挂载", "FAIL", "采集服务须读写挂载指定的命名卷")
    else:
        rep.add("C3 数据卷挂载", "PASS", f"volume {state_mount.get('Name')}")

    # C2/C4/C5/C6/C7 一次性取回
    code, out = run(["docker", "exec", args.container, "python", "-c", SNIPPET])
    if code != 0:
        rep.add("C2 容器内版本", "FAIL", "只读检查失败，请检查目标房间、读数与数据库")
        return rep.dump()
    try:
        data = json.loads(out.splitlines()[-1])
        if not isinstance(data, dict) or not all(k in data for k in (
            "version", "integrity", "count", "alerts", "last_at", "has_runtime_row"
        )):
            raise ValueError
    except (ValueError, IndexError):
        rep.add("C2 容器内版本", "FAIL", "自检返回格式无效")
        return rep.dump()

    rep.add("C2 容器内版本", "PASS", f"dezhi {data['version']}")

    # 版本必须真的等于期望值：只打印不断言的话，镜像里跑着旧代码也会 PASS。
    if args.expect_version and data["version"] != args.expect_version:
        rep.add("C2b 版本断言", "FAIL",
                f"镜像内 {data['version']} ≠ 期望 {args.expect_version}（代码没同步进镜像）")
    elif args.expect_version:
        rep.add("C2b 版本断言", "PASS", f"= {args.expect_version}")

    # C8 本轮新增能力是否真的进了镜像（模块 + matplotlib + 配置键）
    missing = [m for m in data.get("modules_missing", [])]
    if missing:
        rep.add("C8 新增能力", "FAIL", f"镜像缺模块：{', '.join(missing)}")
    elif not data.get("has_matplotlib"):
        rep.add("C8 新增能力", "FAIL", "镜像缺 matplotlib，邮件图表会降级为纯文字")
    else:
        rep.add("C8 新增能力", "PASS",
                f"模块齐全 / matplotlib {data.get('matplotlib_version')} / "
                f"levels={data.get('cfg_levels')} charts={data.get('cfg_charts')}")

    ok = data["integrity"] == "ok"
    rep.add("C4 库完整性", "PASS" if ok else "FAIL",
            f"integrity_check={data['integrity']} / readings={data['count']} / "
            f"alerts={data['alerts']}")

    if args.baseline:
        try:
            base = json.loads(Path(args.baseline).read_text(encoding="utf-8-sig"))
            for table in ("readings", "alerts"):
                part = base[table]
                if (type(part["count"]) is not int or part["count"] < 0
                        or len(part["sha256"]) != 64 or not isinstance(part["sha256"], str)):
                    raise ValueError
                int(part["sha256"], 16)
                if part["count"] == 0 and part["max_id"] is None:
                    part["max_id"] = 0
                if type(part["max_id"]) is not int or part["max_id"] < part["count"]:
                    raise ValueError
            base_id = base["readings"]["max_id"]
            base_alert_id = base["alerts"]["max_id"]
        except (OSError, ValueError, KeyError, TypeError):
            rep.add("C5 历史数据比对", "FAIL", "基线缺失或格式无效")
        else:
            code, hist = run(["docker", "exec", args.container, "python", "-c",
                              SNIPPET_HIST, str(base_id), str(base_alert_id)])
            hist = hist.splitlines()[-1] if hist else ""
            if code != 0:
                rep.add("C5 历史数据比对", "FAIL", "计算历史切片哈希失败")
            else:
                try:
                    slices = json.loads(hist)
                    if not all(isinstance(slices[k], str) for k in ("readings", "alerts")):
                        raise ValueError
                except (ValueError, TypeError, KeyError):
                    rep.add("C5 历史数据比对", "FAIL", "历史切片输出无法解析")
                else:
                    problems = []
                    if slices["readings"] != base["readings"]["sha256"]:
                        problems.append(
                            f"readings id≤{base_id} 哈希不一致："
                            f"{slices['readings'][:12]}… ≠ {base['readings']['sha256'][:12]}…")
                    if slices["alerts"] != base["alerts"]["sha256"]:
                        problems.append(
                            f"alerts id≤{base_alert_id} 哈希不一致："
                            f"{slices['alerts'][:12]}… ≠ {base['alerts']['sha256'][:12]}…")
                    if problems:
                        rep.add("C5 历史数据比对", "FAIL", "；".join(problems))
                    else:
                        # 升级后新增的读数/告警是正常业务行为，不是数据损坏
                        new_r = data["count"] - base["readings"]["count"]
                        new_a = data["alerts"] - base["alerts"]["count"]
                        rep.add("C5 历史数据比对", "PASS",
                                f"id≤{base_id} 共 {base['readings']['count']} 条读数、"
                                f"id≤{base_alert_id} 共 {base['alerts']['count']} 条告警逐字节一致"
                                f"（升级后新增 {new_r} 条读数 / {new_a} 条告警）")
    else:
        rep.add("C5 历史数据比对", "SKIP", "未提供 --baseline")

    # C6 新鲜度
    try:
        last = datetime.fromisoformat(data["last_at"])
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - last).total_seconds() / 3600.0
    except (TypeError, ValueError):
        age = None
    if age is None:
        rep.add("C6 读数新鲜度", "FAIL", "无法解析最新读数时间")
    elif age < 0:
        rep.add("C6 读数新鲜度", "FAIL", "目标房间最新读数来自未来")
    elif age > args.max_age_hours:
        rep.add("C6 读数新鲜度", "FAIL",
                f"最新读数 {last:%Y-%m-%d %H:%M:%S}，已 {age:.1f}h 未更新")
    else:
        rep.add("C6 读数新鲜度", "PASS",
                f"最新 {last:%H:%M:%S}（{age * 60:.0f} 分钟前）")

    # C7 邮件渲染冒烟
    if data["has_runtime_row"]:
        rep.add("C7 邮件字段", "PASS", "含「预计可用」")
    else:
        rep.add("C7 邮件字段", "FAIL", "3 元提醒正文仍缺「预计可用」")

    return rep.dump()


if __name__ == "__main__":
    sys.exit(main())
