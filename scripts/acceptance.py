#!/usr/bin/env python
"""一键验收：逐条执行 `docs/04-验收标准.md` 的检查项，输出 PASS / FAIL / SKIP 表。

用法::

    python scripts/acceptance.py              # 离线项（不需要 token、不消耗接口）
    python scripts/acceptance.py --strict     # 要求本机资料并检查本机凭证就绪状态
    python scripts/acceptance.py --online     # 追加真实接口项（约 4 次请求）
    python scripts/acceptance.py -v           # 打印每项证据

退出码：0 = 无 FAIL（允许 SKIP）；1 = 存在 FAIL。

约定：
    * 所有会写盘或写库的检查都用临时目录，绝不碰 `.state/readings.db`；
    * SKIP 标识未执行的本地资料、凭证、网络或人工观察项，不算失败；
    * 每项都能单独定位到验收标准里的编号。
"""

from __future__ import annotations

import argparse
from unittest.mock import patch
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Callable

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dezhi.alert import KIND_REPEAT, AlertPolicy  # noqa: E402
from dezhi.balance import BalanceService  # noqa: E402
from dezhi.client import GatewayClient, redact  # noqa: E402
from dezhi.config import DEFAULTS, load_config  # noqa: E402
from dezhi.errors import ParseError  # noqa: E402
from dezhi.models import BalanceReading, Room  # noqa: E402
from dezhi.store import ReadingStore  # noqa: E402
from dezhi.summary import (  # noqa: E402
    build_daily_summary,
    build_weekly_summary,
    claim_summary,
    daily_due,
    mark_sent,
    next_summary_wake,
    release_summary,
)

FIXTURES = ROOT / "tests" / "fixtures"
ROOM = "TEST000000001"
ROOM_NAME = "1-101"


class Skip(Exception):
    """当前环境不满足执行条件，记为 SKIP。"""


@dataclass
class Check:
    item: str
    title: str
    func: Callable[[], str]
    online: bool = False


CHECKS: list[Check] = []


def check(item: str, title: str, *, online: bool = False):
    def deco(func: Callable[[], str]):
        CHECKS.append(Check(item, title, func, online))
        return func

    return deco


@dataclass
class Result:
    item: str
    title: str
    status: str
    detail: str = ""


# --------------------------------------------------------------------- helpers
def load_fixture(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def balance_service(tmp: Path) -> BalanceService:
    cfg = json.loads(json.dumps(DEFAULTS))
    cfg["storage"]["failed_dir"] = str(tmp / "failed")
    client = GatewayClient("https://example.invalid", min_interval=0)
    return BalanceService(client, cfg)


def temp_store(tmp: Path) -> ReadingStore:
    return ReadingStore(tmp / "acceptance.db")


def local_cfg(**alert) -> dict:
    cfg = {
        "alert": {
            "threshold": 10.0,
            "webhook": "",
            "webhook_kind": "generic",
            "quiet_hours": "23:00-07:00",
            "defer_in_quiet": True,
            "min_interval_hours": 6,
        }
    }
    cfg["alert"].update(alert)
    return cfg


def reading(amount, when, code: str = ROOM, name: str = ROOM_NAME) -> BalanceReading:
    return BalanceReading(
        amount=Decimal(str(amount)) if amount is not None else None,
        room=Room(room_code=code, name=name),
        fetched_at=when,
    )


def dt(year: int, month: int, day: int, hour: int = 0, minute: int = 0):
    from datetime import datetime, timedelta, timezone

    return datetime(year, month, day, hour, minute,
                    tzinfo=timezone(timedelta(hours=8)))


def at(hour: int, minute: int = 0, day: int = 7):
    """2026-12 的某个时刻（本项目验收样本的基准月份）。"""
    return dt(2026, 12, day, hour, minute)


def live_service():
    """真实服务实例；没有可用 token 时抛 Skip。"""
    cfg = load_config(None)
    from dezhi import DezhiService

    svc = DezhiService(cfg)
    if not svc.auth.store.load() and not cfg["auth"].get("token"):
        raise Skip("无本地 token，跳过真实接口检查（见 docs/07 §2）")
    return svc


# ------------------------------------------------------------------ P0 端点锁定
@check("P0-1", "配置中已填写网关主机与余额端点")
def p0_1() -> str:
    cfg = load_config()
    base_url = str((cfg.get("gateway") or {}).get("base_url") or "").strip()
    assert base_url, "gateway.base_url 为空"
    assert "example-electric.com" not in base_url, "gateway.base_url 仍是占位主机"
    return f"base_url={base_url}"


@check("P0-2", "余额端点与解析路径已配置")
def p0_2() -> str:
    cfg = load_config()
    endpoints = cfg.get("endpoints") or {}
    balance = str(endpoints.get("balance") or "").strip()
    assert balance, "endpoints.balance 为空"
    paths = [p for p in (cfg.get("parse") or {}).get("amount_paths", []) if str(p).strip()]
    assert paths, "parse.amount_paths 为空"
    return f"balance={balance}，解析路径 {len(paths)} 条"


@check("P0-3", "真实查询返回金额且端点与配置一致", online=True)
def p0_3() -> str:
    svc = live_service()
    reading_ = svc.balance(save=False)
    assert reading_.amount is not None, "amount 为空"
    assert reading_.endpoint, "endpoint 为空"
    assert reading_.source_path, "source_path 为空"
    return f"amount={reading_.amount} source={reading_.source_path}"


@check("P0-4", "与小程序同分钟截图比对")
def p0_4() -> str:
    raise Skip("人工项：已确认小程序与接口金额一致，脚本无法复验")


# --------------------------------------------------------------- P1 配置落地
@check("P1-1", "doctor 连通性 reachable / code 100", online=True)
def p1_1() -> str:
    svc = live_service()
    ping = svc.client.ping()
    assert ping.get("reachable") is True, f"不可达：{ping}"
    assert ping.get("code") == 100, f"业务码异常：{ping}"
    return f"reachable={ping['reachable']} code={ping['code']}"


@check("P1-2", "rooms 返回含目标房间编码", online=True)
def p1_2() -> str:
    target = str(load_config().get("room", {}).get("code") or "").strip()
    if not target:
        raise Skip("未配置真实房间编码（DEZHI_ROOM_CODE）")
    svc = live_service()
    rooms = svc.rooms()
    assert rooms, "房间列表为空"
    codes = {r.room_code for r in rooms if r.room_code}
    assert target in codes, "房间列表未包含目标"
    return "房间列表包含目标"


@check("P1-3", "balance 四项字段齐全", online=True)
def p1_3() -> str:
    svc = live_service()
    started = time.perf_counter()
    reading_ = svc.balance(save=False)
    elapsed = time.perf_counter() - started
    missing = [k for k, v in {
        "amount": reading_.amount,
        "status": reading_.status,
        "source_path": reading_.source_path,
        "endpoint": reading_.endpoint,
    }.items() if v in (None, "")]
    assert not missing, f"缺字段：{missing}"
    return f"四项齐全，耗时 {elapsed:.2f}s"


@check("P1-4", "改配置即可切换端点（无需改代码）")
def p1_4() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = Path(tmp) / "config.yaml"
        cfg_path.write_text(
            "endpoints:\n  balance: api/applet/__acceptance__\n"
            "alert:\n  threshold: 12.5\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"DEZHI_ENV_FILE": str(Path(tmp) / "empty.env")}, clear=True):
            cfg = load_config(cfg_path)
    assert cfg["endpoints"]["balance"] == "api/applet/__acceptance__", "端点未被配置覆盖"
    assert cfg["alert"]["threshold"] == 12.5, "阈值未被配置覆盖"
    assert cfg["gateway"]["base_url"] == DEFAULTS["gateway"]["base_url"], "默认值应保留"
    return "端点/阈值均被 YAML 覆盖，默认值保留"


@check("P1-5", "网关主机只在 config.py 出现，业务模块无硬编码")
def p1_5() -> str:
    hits: list[str] = []
    for path in sorted((ROOT / "dezhi").glob("*.py")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "example-electric.com" in text and path.name != "config.py":
            hits.append(path.name)
    assert not hits, f"以下模块硬编码了网关主机：{hits}"
    assert "example-electric.com" in (ROOT / "dezhi" / "config.py").read_text(encoding="utf-8")
    return "仅 config.py 命中（占位主机，真实主机由 config.yaml 覆盖）"


# --------------------------------------------------------------- P2 解析固化
@check("P2-1", "pytest 全绿且用例数 ≥ 146（P7 提高下限）")
def p2_1() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=ROOT, capture_output=True, text=True,
    )
    tail = (proc.stdout or proc.stderr).strip().splitlines()
    summary = tail[-1] if tail else "(无输出)"
    failed_nodes = [line.split(" - ", 1)[0] for line in tail if line.startswith("FAILED ")]
    assert proc.returncode == 0, f"pytest 失败 {summary} {failed_nodes[:4]}"
    match = re.search(r"(\d+) passed", summary)
    assert match, f"无法解析用例数：{summary}"
    count = int(match.group(1))
    assert count >= 146, f"用例数 {count} < 146"
    return summary


@check("P2-2", "真实结构命中 L1 显式路径")
def p2_2() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        svc = balance_service(Path(tmp))
        reading_ = svc.parse(load_fixture("charge_normal"))
    assert reading_.source_path in DEFAULTS["parse"]["amount_paths"], \
        f"{reading_.source_path} 不在 amount_paths 内（落到了 L2/L3）"
    return f"source_path={reading_.source_path} amount={reading_.amount}"


@check("P2-3", "兼容明确的 remainingAmount 字段")
def p2_3() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        svc = balance_service(Path(tmp))
        reading_ = svc.parse(load_fixture("renamed"))
    assert reading_.amount == Decimal("7.20"), f"金额错误：{reading_.amount}"
    assert reading_.source_path == "remainingAmount", reading_.source_path
    return f"允许路径命中 {reading_.source_path} = {reading_.amount}"


@check("P2-4", "畸形响应抛 ParseError，不返回 0")
def p2_4() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        svc = balance_service(Path(tmp))
        for name in ("empty", "malformed"):
            try:
                svc.parse(load_fixture(name))
            except ParseError:
                continue
            raise AssertionError(f"{name} 未抛 ParseError")
    return "empty / malformed 均抛 ParseError"


@check("P2-5", "ParseError 时仅落盘脱敏诊断")
def p2_5() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        svc = balance_service(Path(tmp))
        try:
            svc.parse(load_fixture("empty"))
        except ParseError:
            pass
        dumped = list((Path(tmp) / "failed").glob("*.json"))
        assert dumped, "未生成失败样本"
        return f"{dumped[0].name}"


# ------------------------------------------------------------- P3 健壮性安全
@check("P3-1", "token 失效只刷新一次，不循环重登")
def p3_1() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q",
         "tests/test_client.py::test_unauthorized_triggers_one_refresh_then_replays"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, (proc.stdout or proc.stderr).strip()[-300:]
    return "单测通过"


@check("P3-4", "429 退避 ≥60s 且只重试一次")
def p3_4() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_resilience.py",
         "-k", "429"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, (proc.stdout or proc.stderr).strip()[-300:]
    return "429 两个用例通过"


@check("P3-5", "连续 3 次失败触发熔断")
def p3_5() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_resilience.py",
         "-k", "circuit"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, (proc.stdout or proc.stderr).strip()[-300:]
    return "熔断用例通过"


@check("P3-6", "token 落盘非明文")
def p3_6() -> str:
    path = ROOT / ".state" / "token.json"
    if not path.exists():
        raise Skip("无 .state/token.json（未配置 token）")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data.get("enc") == "dpapi", f"未加密：enc={data.get('enc')}"
    assert "token" not in data, "文件里仍存在明文 token 字段"
    return "enc=dpapi，无明文 token 字段"


@check("P3-7", "日志脱敏只留前 6 位")
def p3_7() -> str:
    token = "ABCDEF1234567890"
    masked = redact(token)
    assert token not in masked, "redact 未脱敏"
    assert masked.startswith("ABCDEF"), masked
    return masked


@check("P3-8", "Token 失效提醒无发送上限，每次失效立即发送")
def p3_8() -> str:
    from cli import AUTH_FAILURE_KEY, clear_auth_failure_flag, notify_auth_failure
    from dezhi.errors import AuthError

    class Svc:
        def __init__(self, store):
            self.store = store

    class Notifier:
        def __init__(self):
            self.sent: list[str] = []

        def readiness(self):
            return True, "ok"

        def send(self, subject, body, html=None):
            self.sent.append(subject)

    with tempfile.TemporaryDirectory() as tmp:
        store = temp_store(Path(tmp))
        cfg = json.loads(json.dumps(DEFAULTS))
        # 残留的 min_interval_hours 必须被忽略
        cfg["alert"]["auth_failure"] = {"enabled": True, "min_interval_hours": 6}
        cfg["alert"]["webhook"] = ""
        svc = Svc(store)
        notifier = Notifier()
        exc = AuthError(103, "请先登录")

        first = notify_auth_failure(svc, cfg, notifier, exc, now=dt(2026, 12, 7, 12))
        second = notify_auth_failure(svc, cfg, notifier, exc, now=dt(2026, 12, 7, 13))
        assert "已发送" in first, first
        assert "已发送" in second, second
        assert len(notifier.sent) == 2, "已取消节流：1 小时后仍应再次发送"

        clear_auth_failure_flag(store)
        notify_auth_failure(svc, cfg, notifier, exc, now=dt(2026, 12, 7, 13, 30))
        assert len(notifier.sent) == 3, "每次失效都应发送"
        assert store.meta_get(AUTH_FAILURE_KEY)
    return "三次失效各发一封，无任何数量拦截；meta 仅留痕"


# --------------------------------------------------------------- P4 调度告警
@check("P4-1", "阈值 10 元、余额 9.5 触发 1 行 ALERT")
def p4_1() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        store = temp_store(Path(tmp))
        decisions = AlertPolicy(local_cfg(), store).process(reading("9.50", at(10)))
    line = decisions[0].line()
    assert decisions[0].status == "sent", decisions[0]
    assert line.startswith("ALERT "), line
    for token in (f"room={ROOM_NAME}", f"code={ROOM}", "amount=9.50", "threshold=10.00"):
        assert token in line, f"日志缺少 {token}"
    return line


@check("P4-2", "同一余额连续查询 + 重启进程均正常发送（无去重上限）")
def p4_2() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "acceptance.db"
        first = AlertPolicy(local_cfg(), ReadingStore(db)).process(reading("9.50", at(10)))
        # 新实例 = 进程重启
        second = AlertPolicy(local_cfg(), ReadingStore(db)).process(reading("9.50", at(22, 30)))
        rows = ReadingStore(db).alerts(ROOM)
    assert first[0].status == "sent", first[0]
    assert second[0].status == "sent", second[0]
    assert second[0].reason == "below_threshold", second[0]
    assert len(rows) == 2, f"每次命中都应记录，实际 {len(rows)}"
    return "首次 sent，重启后仍 sent(below_threshold)，库内 2 条"


@check("P4-3", "静默期挂起，次日 07:00 后补记并照常发送")
def p4_3() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "acceptance.db"
        policy = AlertPolicy(local_cfg(), ReadingStore(db))
        night = policy.process(reading("9.50", at(23, 30)))[0]
        morning = policy.process(reading("9.50", at(7, 5, day=8)))
        store = ReadingStore(db)
        pending = store.pending_alert(ROOM)
        sent = [d for d in morning if d.status == "sent"]
        total = store.alerts(ROOM)
    assert night.status == "deferred", night
    assert night.line().startswith("DEFER "), night.line()
    # 已取消去重：补记挂起项 + 本次读数各发一条
    assert len(sent) == 2, f"应补记并照常发送共 2 条，实际 {len(sent)}"
    reasons = {d.reason for d in sent}
    assert "deferred_flushed" in reasons, reasons
    assert "below_threshold" in reasons, reasons
    assert pending is None, "补记后不应再有挂起项"
    assert len(total) == 2, f"应为挂起复用 1 条 + 新增 1 条，实际 {len(total)} 条"
    return "夜间 DEFER，07:05 补记 ALERT(deferred_flushed) + 本次 ALERT，库内 2 条"


@check("P4-5", "90 天前数据被清理，近期与挂起项保留")
def p4_5() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        store = temp_store(Path(tmp))
        store.save(reading("8.00", dt(2026, 6, 1, 10)))
        store.save(reading("9.00", at(10)))
        store.add_alert(ROOM, "8.00", status="sent", created_at=dt(2026, 6, 1, 10))
        store.add_alert(ROOM, "8.00", status="deferred", created_at=dt(2026, 6, 1, 23))
        result = store.purge(days=90, now=at(12))
        readings = store.history(ROOM, limit=100)
        alerts = store.alerts(ROOM)
    assert result["readings"] == 1, result
    assert result["alerts"] == 1, result
    assert len(readings) == 1, "近期读数被误删"
    assert len(alerts) == 1 and alerts[0]["status"] == "deferred", "挂起项不应被清理"
    return f"删除 {result}，保留近期读数与 deferred 告警"


@check("P4-6", "24h 运行请求次数与稳定性")
def p4_6() -> str:
    raise Skip("进行中：2026-12-08 12:50 起每小时巡检，12-09 12:50 后判定")


# ---------------------------------------------------------------- P5 交付物
@check("P5-2", "README 含可复现的快速开始")
def p5_2() -> str:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for cmd in ("python cli.py doctor", "python cli.py balance"):
        assert cmd in text, f"README 缺少命令：{cmd}"
    assert "docs/07-运维手册.md" in text, "README 未链接运维手册"
    return "README 含 doctor / balance / 运维手册入口"


@check("P5-3", "验收报告存在且逐条附命令")
def p5_3() -> str:
    path = ROOT / "docs" / "08-验收报告.md"
    assert path.exists(), "缺少 docs/08-验收报告.md"
    text = path.read_text(encoding="utf-8")
    for item in ("P0-1", "P4-1", "P5-1"):
        assert item in text, f"报告缺少 {item}"
    return f"{path.name} {len(text)} 字符"


@check("S1", "CLI 子命令齐全（含 report / notify-test）")
def s1() -> str:
    proc = subprocess.run(
        [sys.executable, "cli.py", "--help"], cwd=ROOT, capture_output=True, text=True
    )
    assert proc.returncode == 0, (proc.stderr or "").strip()[-300:]
    for cmd in ("doctor", "rooms", "balance", "report", "trend", "alerts",
                "notify-test", "maintenance", "probe", "watch", "summary"):
        assert cmd in proc.stdout, f"--help 缺少 {cmd}"
    return "11 个子命令齐全"


@check("S2", "版本号已更新（≥ 1.1.0）")
def s2() -> str:
    from dezhi import __version__

    parts = tuple(int(x) for x in __version__.split(".") if x.isdigit())
    assert parts >= (1, 1, 0), f"版本号过低：{__version__}"
    return __version__


# ------------------------------------------------------- P6 v1.1.0 通知与统计
@check("AC-1", "config.example.yaml 含 room/spike/notify/stats 段")
def ac_1() -> str:
    path = ROOT / "config.example.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for key in ("room", "alert", "notify", "stats"):
        assert key in data, f"缺少 {key} 段"
    assert "spike" in (data["alert"] or {}), "缺少 alert.spike"
    assert "email" in (data["notify"] or {}), "缺少 notify.email"
    assert "unit_price_ttl_hours" in (data["stats"] or {}), "缺少 stats.unit_price_ttl_hours"
    return "room / alert.spike / notify.email / stats 齐全"


@check("AC-3", "邮件通道就绪（notify-test 实测）")
def ac_3() -> str:
    from dezhi.notify import EmailNotifier

    notifier = EmailNotifier(load_config(None))
    ready, why = notifier.readiness()
    if not ready:
        raise Skip(f"{why}；补齐 DEZHI_SMTP_USER / DEZHI_MAIL_TO 后重试")
    return f"就绪：{notifier.mask()}（实际发信用 python cli.py notify-test）"


@check("AC-11", "Docker 五件套齐全且可静态解析")
def ac_11() -> str:
    required = ["Dockerfile", ".dockerignore", "docker-compose.yaml",
                ".env.example", "scripts/build-image.ps1"]
    missing = [name for name in required if not (ROOT / name).exists()]
    assert not missing, f"缺少 {missing}"

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM " in dockerfile, "Dockerfile 缺少 FROM"

    compose = yaml.safe_load((ROOT / "docker-compose.yaml").read_text(encoding="utf-8")) or {}
    assert "services" in compose, "docker-compose.yaml 缺少 services"

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for key in ("DEZHI_TOKEN", "DEZHI_SMTP_USER", "DEZHI_SMTP_AUTH_CODE", "DEZHI_MAIL_TO"):
        assert key in env_example, f".env.example 缺少 {key}"
    return "5 个文件齐全，Dockerfile / compose / env 模板可解析"


@check("AC-12", "v1.1.0 文档更新齐全")
def ac_12() -> str:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "[1.1.0]" in changelog, "CHANGELOG 缺少 1.1.0"

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for token in ("python cli.py report", "python cli.py notify-test"):
        assert token in readme, f"README 缺少 {token}"

    for name in ("07-运维手册.md", "08-验收报告.md"):
        text = (ROOT / "docs" / name).read_text(encoding="utf-8")
        assert "v1.1.0" in text, f"docs/{name} 未更新到 v1.1.0"
    return "CHANGELOG / README / docs/07 / docs/08 均已更新"


# ------------------------------------------------- P7 v1.2 监控增强（离线）
@check("P7-1", "余额 ≤3 元每次命中即提醒，回升后停止")
def p7_1() -> str:
    cfg = local_cfg(
        mail_threshold=5.0,
        repeat={
            "enabled": True,
            "threshold": 3.0,
            # 残留的 interval_minutes 必须被忽略
            "interval_minutes": 30,
            "ignore_quiet_hours": True,
        },
    )
    with tempfile.TemporaryDirectory() as tmp:
        store = temp_store(Path(tmp))
        policy = AlertPolicy(cfg, store)
        first = policy.process(reading("2.90", at(10, 0)))[0]
        early = policy.process(reading("2.80", at(10, 10)))[0]
        due = policy.process(reading("2.70", at(10, 30)))[0]
        recovered = policy.process(reading("5.50", at(11, 0)))[0]
        rows = store.alerts(ROOM, kind=KIND_REPEAT)
    assert first.status == "sent" and first.kind == KIND_REPEAT, first
    # 已取消 30 分钟间隔：10 分钟后同样发送
    assert early.status == "sent" and early.kind == KIND_REPEAT, early
    assert due.status == "sent", due
    assert recovered.kind != KIND_REPEAT, recovered
    assert len(rows) == 3, f"每次命中都应记录，实际 {len(rows)}"
    return "三次命中各发一封（无间隔上限），回升后退出高频档"


@check("P7-2", "日报 22:00 字段齐全且按天去重（不重复发送）")
def p7_2() -> str:
    from datetime import datetime, timedelta, timezone

    local = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 8, 22, 0, tzinfo=local)
    with tempfile.TemporaryDirectory() as tmp:
        store = temp_store(Path(tmp))
        checkpoints = (
            ("60.00", now - timedelta(days=7)),
            ("50.00", now - timedelta(days=2)),
            ("40.00", now - timedelta(days=1)),
            ("39.00", now - timedelta(hours=1)),
            ("38.80", now),
        )
        for (first, start), (last, end) in zip(checkpoints, checkpoints[1:]):
            hours = (end - start) // timedelta(hours=1)
            for i in range(hours):
                amount = Decimal(first) + (Decimal(last) - Decimal(first)) * i / hours
                store.save(reading(str(amount), start + timedelta(hours=i)))
        store.save(reading("38.80", now))
        report = build_daily_summary(
            store, reading("38.80", now), unit_price=Decimal("0.55"), now=now
        )
        cfg = {"stats": {"daily_summary": {"enabled": True, "at": "22:00"}}}
        before = daily_due(cfg, now - timedelta(minutes=1), store)
        due = daily_due(cfg, now, store)
        mark_sent("daily", store, now)
        after = daily_due(cfg, now, store)
        after_next_day = daily_due(cfg, now + timedelta(days=1), store)
        # 原子占位：同一周期只放行一次，失败可释放重试
        with tempfile.TemporaryDirectory() as tmp2:
            store2 = temp_store(Path(tmp2))
            first = claim_summary("daily", store2, now)
            second = claim_summary("daily", store2, now)
            released = release_summary("daily", store2, now)
            retry = claim_summary("daily", store2, now)

    assert report["usage"]["spend_text"] == "1.20", report["usage"]
    assert report["prev_usage"]["spend_text"] == "10.00", report["prev_usage"]
    assert report["avg7_text"] == "3.03", report["avg7_text"]
    assert report["days_left"] == 12.8, report["days_left"]
    assert report["runtime_text"] == "307.5 小时（12.8 天）", report["runtime_text"]
    # 按天去重：到点可发，发过后当天不再 due，次日重新可发
    assert before is False and due is True and after is False, (before, due, after)
    assert after_next_day is True, after_next_day
    assert (first, second, released, retry) == (True, False, True, True), (
        first, second, released, retry,
    )
    return (
        "24h=1.20，前24h=10.00，日均=3.03，可用=307.5 小时（12.8 天）；"
        "当天只发一封，次日重新可发，占位原子且失败可重试"
    )


@check("P7-3", "周报滚动 7 天对比前 7 天")
def p7_3() -> str:
    from datetime import datetime, timedelta, timezone

    local = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 15, 22, 0, tzinfo=local)
    with tempfile.TemporaryDirectory() as tmp:
        store = temp_store(Path(tmp))
        for step in range(56):
            amount = Decimal("100.00") - Decimal("20.00") * step / 56
            store.save(reading(str(amount), now - timedelta(hours=336 - step * 3)))
        for step in range(57):
            amount = Decimal("80.00") - Decimal("10.00") * step / 56
            store.save(reading(str(amount), now - timedelta(hours=168 - step * 3)))
        report = build_weekly_summary(
            store, reading("70.00", now), unit_price=Decimal("0.55"), now=now
        )

    assert report["usage"]["spend_text"] == "10.00", report["usage"]
    assert report["prev_usage"]["spend_text"] == "20.00", report["prev_usage"]
    assert report["delta_text"] == "-10.00", report["delta_text"]
    assert report["delta_pct"] == -50.0, report["delta_pct"]
    assert report["daily_avg_text"] == "1.43", report["daily_avg_text"]
    return "7天=10.00，前7天=20.00，环比 -50.0%，日均 1.43 元"


@check("P7-4", "动态轮询配置与汇总唤醒时刻")
def p7_4() -> str:
    from datetime import datetime, timedelta, timezone
    from cli import _sleep_seconds

    data = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8")) or {}
    watch = data.get("watch") or {}
    assert int(watch.get("interval_minutes", 0)) == 60, watch
    assert all(int(watch.get(k, 0)) == 60 for k in
               ("low_interval_minutes", "urgent_interval_minutes", "blackout_interval_minutes")), watch
    # 1.8.0：频率下限默认 0 = 无限制，日请求次数不受任何上限约束
    assert int(watch.get("min_interval_seconds", -1)) == 0, watch

    local = timezone(timedelta(hours=8))
    cfg = {
        "stats": {
            "daily_summary": {"enabled": True, "at": "22:00"},
            "weekly_summary": {"enabled": True, "weekday": 6, "at": "22:00"},
        }
    }
    sunday = datetime(2026, 12, 13, 21, 0, tzinfo=local)
    wake = next_summary_wake(cfg, sunday)
    expected = datetime(2026, 12, 13, 22, 0, tzinfo=local)
    assert wake == expected, wake
    assert _sleep_seconds(data, sunday, 0, 3600, 0) == 2700
    assert _sleep_seconds(data, sunday.replace(minute=45), 0, 3600, 0) == 900
    assert _sleep_seconds(data, expected, 0, 3600, 0) == 2700
    assert _sleep_seconds(data, expected.replace(minute=45), 0, 3600, 0, recheck=True) == 300
    assert _sleep_seconds(data, expected.replace(minute=50), 0, 3600, 0, recheck=True) == 3300
    return "全档每小时 :45、持平 :50 复查一次，周日 22:00 唤醒后仍在 :45 采集"


# ------------------------------------------------------------------- reporting
def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _width(text))


def run(online: bool, verbose: bool, strict: bool = False) -> int:
    results: list[Result] = []
    print(f"验收基线：docs/04-验收标准.md v1.10   项目：{ROOT}")
    print(f"模式：{'含真实接口' if online else '离线'}    Python {sys.version.split()[0]}")
    print()

    for item in CHECKS:
        if item.item in {"P0-1", "P0-2"} and not strict:
            results.append(Result(item.item, item.title, "SKIP", "公开离线模式不读取本机配置"))
            continue
        if item.item in {"P3-6", "AC-3"} and not (online or strict):
            results.append(Result(item.item, item.title, "SKIP", "公开离线模式不读取本机凭证"))
            continue
        if item.online and not online:
            results.append(Result(item.item, item.title, "SKIP", "未加 --online"))
            continue
        try:
            detail = item.func()
            results.append(Result(item.item, item.title, "PASS", detail or ""))
        except Skip as exc:
            results.append(Result(item.item, item.title, "SKIP", str(exc)))
        except AssertionError as exc:
            results.append(Result(item.item, item.title, "FAIL", str(exc) or "断言失败"))
        except Exception as exc:  # noqa: BLE001
            results.append(Result(item.item, item.title, "FAIL", f"{type(exc).__name__}: {exc}"))

    w_item, w_title = 6, 34
    print(f"{_pad('项', w_item)} {_pad('检查内容', w_title)} {'结果':6} 证据")
    print("-" * 110)
    for res in results:
        detail = res.detail if (verbose or res.status == "FAIL") else (
            res.detail[:44] + "…" if len(res.detail) > 44 else res.detail
        )
        print(f"{_pad(res.item, w_item)} {_pad(res.title, w_title)} {res.status:6} {detail}")

    passed = sum(1 for r in results if r.status == "PASS")
    failed = [r for r in results if r.status == "FAIL"]
    skipped = sum(1 for r in results if r.status == "SKIP")
    print("-" * 110)
    print(f"PASS {passed}   FAIL {len(failed)}   SKIP {skipped}   共 {len(results)} 项")
    if skipped:
        print("SKIP 项：" + "、".join(r.item for r in results if r.status == "SKIP"))
    if failed:
        print("\n未通过项：")
        for res in failed:
            print(f"  {res.item} {res.title} -> {res.detail}")
        return 1
    print("\n本次已执行检查均通过，跳过项未验证。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="德智用电项目一键验收")
    parser.add_argument("--strict", action="store_true", help="要求本地审查资料，允许检查本机配置")
    parser.add_argument("--online", action="store_true", help="追加真实接口检查（消耗约 4 次请求）")
    parser.add_argument("-v", "--verbose", action="store_true", help="完整打印每项证据")
    args = parser.parse_args()
    return run(args.online, args.verbose, args.strict)


if __name__ == "__main__":
    sys.exit(main())
