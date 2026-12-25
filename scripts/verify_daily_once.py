"""验证共用 SQLite 库的 watch 进程每个周期只投递一次日报和周报。"""

from __future__ import annotations

import multiprocessing as mp
import sys
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from queue import Empty
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cli import _maybe_summaries  # noqa: E402
from dezhi.errors import NotifyError  # noqa: E402
from dezhi.models import BalanceReading, Room  # noqa: E402
from dezhi.store import ReadingStore  # noqa: E402

LOCAL = timezone(timedelta(hours=8))
# 2027 年的第一个周日仍属于 2026-W53，下一周是 2027-W01。
NOW = datetime(2027, 1, 3, 22, 0, tzinfo=LOCAL)
CFG = {
    "watch": {"hourly_meter": True, "interval_minutes": 60},
    "stats": {
        "daily_summary": {"enabled": True, "at": "22:00"},
        "weekly_summary": {"enabled": True, "weekday": 6, "at": "22:00"},
        "charts": {"enabled": False},
    },
}
WORKERS = 8
ROUNDS = 5
TIMEOUT = 30


class _RecordingNotifier:
    def __init__(self, *, barrier=None, fail_daily_once: bool = False):
        self.barrier = barrier
        self.fail_daily_once = fail_daily_once
        self.sent: list[str] = []

    def readiness(self) -> tuple[bool, str]:
        if self.barrier is not None:
            # 此时每个进程已经通过调度检查，尚未尝试写入任何占位。
            self.barrier.wait(timeout=TIMEOUT)
        return True, "ok"

    def send(self, subject, body, html, *, images) -> None:
        if "每日用电报告" in subject:
            if self.fail_daily_once:
                self.fail_daily_once = False
                raise NotifyError("模拟日报投递失败")
            self.sent.append("daily")
        elif "每周用电分析" in subject:
            self.sent.append("weekly")
        else:
            raise ValueError(f"意外的汇总标题：{subject}")


def _reading(now: datetime) -> BalanceReading:
    return BalanceReading(
        amount=Decimal("18.79"),
        room=Room(room_code="TEST000000001", name="测试房间"),
        fetched_at=now,
    )


def _worker(db: Path, barrier, result) -> None:
    notifier = _RecordingNotifier(barrier=barrier)
    svc = SimpleNamespace(store=ReadingStore(db), notifier_for=lambda kind: notifier)
    _maybe_summaries(svc, CFG, _reading(NOW))
    result.put(notifier.sent)


def _verify_retry_and_schedule(store: ReadingStore) -> None:
    notifier = _RecordingNotifier(fail_daily_once=True)
    svc = SimpleNamespace(store=store, notifier_for=lambda kind: notifier)
    checks = (
        (NOW - timedelta(minutes=1), []),
        (NOW, ["weekly"]),
        (NOW + timedelta(minutes=1), ["daily"]),
        (NOW + timedelta(hours=1), []),
        (NOW + timedelta(days=1), ["daily"]),
        (NOW + timedelta(days=7), ["daily", "weekly"]),
    )
    for moment, expected in checks:
        reading = _reading(moment)
        store.save(reading)
        notifier.sent.clear()
        _maybe_summaries(svc, CFG, reading)
        if notifier.sent != expected:
            raise RuntimeError(
                f"{moment.isoformat()} 实际投递 {notifier.sent}，预期 {expected}"
            )


def _race(db: Path) -> Counter[str]:
    ReadingStore(db).save(_reading(NOW))
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(WORKERS)
    result = ctx.Queue()
    workers = []
    try:
        for _ in range(WORKERS):
            worker = ctx.Process(target=_worker, args=(db, barrier, result))
            worker.start()
            workers.append(worker)
        sent: Counter[str] = Counter()
        for _ in workers:
            sent.update(result.get(timeout=TIMEOUT))
        for worker in workers:
            worker.join(timeout=TIMEOUT)
            if worker.exitcode != 0:
                raise RuntimeError(f"并发子进程未正常退出，退出码={worker.exitcode}")
        return sent
    except Empty as exc:
        raise RuntimeError("等待并发子进程结果超时") from exc
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        result.close()
        result.join_thread()


def main() -> int:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _verify_retry_and_schedule(ReadingStore(root / "schedule.db"))
            print("PASS  到点发送、失败重试、同周期去重及跨周期恢复")
            for round_no in range(1, ROUNDS + 1):
                sent = _race(root / f"race{round_no}.db")
                if sent != Counter(daily=1, weekly=1):
                    raise RuntimeError(f"第 {round_no} 轮实际投递 {dict(sent)}，预期日报、周报各一封")
                print(f"PASS  第 {round_no} 轮，{WORKERS} 个进程竞争，日报和周报各投递一次")
    except RuntimeError as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
