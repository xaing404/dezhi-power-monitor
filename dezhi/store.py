"""读数与告警落库：SQLite，三表，够用且零依赖。

用途：
    1. 余额趋势 / 日均消耗估算（剩余可用天数）
    2. 告警去重（同一余额不重复推送，跨进程重启仍生效）
    3. 静默期挂起与次日补记（alerts.status = deferred）
    4. 按类型告警：余额预警 / 余额告警 / 短时高耗（alerts.kind）
    5. 缓存会变但不常变的值：电价、上次趋势拉取时间（meta 表）
    6. 90 天数据清理（purge）
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator

from .models import BalanceReading

SCHEMA_TABLES = """
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_code   TEXT,
    room_name   TEXT,
    amount      TEXT,
    unit        TEXT,
    status      TEXT,
    endpoint    TEXT,
    source_path TEXT,
    fetched_at  TEXT NOT NULL,
    UNIQUE(room_code, fetched_at)
);

CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room_code   TEXT,
    amount      TEXT,
    status      TEXT NOT NULL,      -- sent | deferred | cancelled
    reason      TEXT,
    kind        TEXT DEFAULT 'balance_low',  -- balance_low | balance_critical | hourly_spike
    detail      TEXT,               -- JSON：速率、间隔、窗口等附加证据
    created_at  TEXT NOT NULL,
    sent_at     TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT NOT NULL
);
"""

# 索引必须在补列（MIGRATIONS）之后建，否则老库上 CREATE INDEX ... ON alerts(kind)
# 会直接报 no such column，把整个初始化炸掉
SCHEMA_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_readings_room_time ON readings(room_code, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_room_time ON alerts(room_code, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status);
CREATE INDEX IF NOT EXISTS idx_alerts_kind ON alerts(kind, created_at DESC);
"""

# 老库升级：CREATE TABLE IF NOT EXISTS 不会补列，必须显式 ALTER
MIGRATIONS = (
    ("alerts", "kind", "ALTER TABLE alerts ADD COLUMN kind TEXT DEFAULT 'balance_low'"),
    ("alerts", "detail", "ALTER TABLE alerts ADD COLUMN detail TEXT"),
)


def _iso(value: datetime | None) -> str | None:
    """统一时间戳格式（带本地时区，秒级），保证字符串比较与范围查询可用。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value.isoformat(timespec="seconds")


def _amount_text(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return str(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return str(value)


def parse_ts(value: Any) -> datetime | None:
    """把库里的 ISO 字符串还原成带时区的 datetime；解析失败返回 None。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.astimezone()
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.astimezone()
    return None


class ReadingStore:
    def __init__(self, path: str | Path = ".state/readings.db"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA_TABLES)
            self._migrate(conn)
            conn.executescript(SCHEMA_INDEXES)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """给老库补列。CREATE TABLE IF NOT EXISTS 不会修改已存在的表。"""
        for table, column, ddl in MIGRATIONS:
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(ddl)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """每次操作独立连接，正常结束提交、异常回滚，用完立即关闭。

        不用 ``with sqlite3.connect(...)``：它只提交不关闭，Windows 上会一直占着
        文件句柄（临时目录删不掉、备份也拷不走）。
        """
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ 读数
    def save(self, reading: BalanceReading) -> None:
        room_code = reading.room.room_code if reading.room else None
        room_name = reading.room.name if reading.room else None
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO readings
                   (room_code, room_name, amount, unit, status, endpoint, source_path, fetched_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    room_code,
                    room_name,
                    str(reading.amount) if reading.amount is not None else None,
                    reading.unit,
                    reading.status,
                    reading.endpoint,
                    reading.source_path,
                    reading.fetched_at.isoformat(timespec="seconds"),
                ),
            )

    def history(self, room_code: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM readings WHERE room_code=? ORDER BY fetched_at DESC LIMIT ?",
                (room_code, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def readings_between(
        self,
        room_code: str,
        start: datetime,
        end: datetime,
        *,
        limit: int = 50000,
    ) -> list[dict[str, Any]]:
        """按时间升序取窗口内读数，``_ts`` 已解析为 datetime。

        供 runtime 画像使用：``history(limit=2000)`` 在高频采样（如 1 分钟一次）
        时会把 7 天窗口截断到前几小时，这里直接按时间范围查询，默认上限 5 万条。
        """
        if end <= start:
            raise ValueError("end 必须晚于 start")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT room_code, room_name, amount, unit, status, endpoint,
                          source_path, fetched_at
                   FROM readings
                   WHERE room_code=? AND fetched_at>=? AND fetched_at<=?
                   ORDER BY fetched_at ASC LIMIT ?""",
                (room_code, _iso(start), _iso(end), int(limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["_ts"] = parse_ts(item.get("fetched_at"))
            out.append(item)
        return out

    def last(self, room_code: str) -> dict[str, Any] | None:
        rows = self.history(room_code, limit=1)
        return rows[0] if rows else None

    def previous(self, room_code: str, before: datetime) -> dict[str, Any] | None:
        """严格早于 ``before`` 的最近一条**有效**读数（amount 非空）。

        用于「上一次余额 / 本次余额变化」：当前读数通常已经落库，
        按 ``fetched_at`` 回退一条即可，不能简单取 ``history[1]``——
        同一秒可能有重复写入（INSERT OR REPLACE 只保留一条，但跨房间/重试仍可能乱序）。
        """
        if not room_code:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """SELECT * FROM readings
                   WHERE room_code=? AND fetched_at<? AND amount IS NOT NULL AND amount!=''
                   ORDER BY fetched_at DESC, id DESC LIMIT 1""",
                (room_code, _iso(before)),
            ).fetchone()
        return dict(row) if row else None

    def daily_burn(
        self,
        room_code: str,
        days: int = 7,
        *,
        now: datetime | None = None,
    ) -> Decimal | None:
        """用最近 N 天首尾读数估算日均消耗（元/天）。样本不足返回 None。

        只统计窗口内的读数：更早的记录留在库里（趋势图、月度对比还要用），
        但不参与本次平均，否则用上一个月后，「可用天数」会被上个月的用电习惯
        稀释，越用越不准。
        """
        if days <= 0:
            raise ValueError("days 必须为正数")
        end = now or datetime.now().astimezone()
        start = end - timedelta(days=days)
        rows = [
            row
            for row in self.history(room_code, limit=2000)
            if (stamp := parse_ts(row.get("fetched_at"))) is not None
            and start <= stamp <= end
        ]
        if len(rows) < 2:
            return None
        try:
            newest = Decimal(rows[0]["amount"])
            oldest = Decimal(rows[-1]["amount"])
        except (TypeError, ArithmeticError):
            return None
        t_new = parse_ts(rows[0]["fetched_at"])
        t_old = parse_ts(rows[-1]["fetched_at"])
        if t_new is None or t_old is None:
            return None
        # 时间跨度按天算，至少 1 小时，避免同日多次读数除零
        span_days = max((t_new - t_old).total_seconds() / 86400.0, 1.0 / 24)
        burn = (oldest - newest) / Decimal(str(span_days))
        return burn if burn > 0 else Decimal("0")

    def window_usage(
        self,
        room_code: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """窗口内消费估算：只累加相邻读数中余额下降的部分。

        充值造成的余额上升不会被当成负消费；若两次读数之间「先充值后消费」，
        该区间会被低估，这是本地稀疏采样的固有限制。

        返回 ``{"spend", "samples", "coverage_hours", "max_gap_minutes",
        "first_at", "last_at", "prev_at"}``；有效读数少于 2 条时 ``spend`` 为 None。

        ``coverage_hours`` 是「窗口内首尾有效读数的时间跨度」，不是窗口被填满的比例：
        窗口边界到首尾读数之间的空档、窗口内部的断档都不会被计入。
        ``max_gap_minutes`` 是窗口内最大相邻间隔，用于识别采集断档。
        ``prev_at`` 是窗口起点之前最近一条读数的时间，用于在窗口内读数不足时
        说明「上一条读数离现在多久」，把「采集断档」和「覆盖率不够」区分开。
        """
        if end <= start:
            raise ValueError("end 必须晚于 start")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT amount, fetched_at FROM readings
                   WHERE room_code=? AND fetched_at>=? AND fetched_at<=?
                   ORDER BY fetched_at ASC""",
                (room_code, _iso(start), _iso(end)),
            ).fetchall()
            prev_row = conn.execute(
                """SELECT fetched_at FROM readings
                   WHERE room_code=? AND fetched_at<?
                   ORDER BY fetched_at DESC LIMIT 1""",
                (room_code, _iso(start)),
            ).fetchone()
        prev_at = parse_ts(prev_row["fetched_at"]) if prev_row else None

        spend = Decimal("0")
        samples = 0
        first_at: datetime | None = None
        last_at: datetime | None = None
        max_gap_minutes = 0.0
        prev: tuple[Decimal, datetime] | None = None
        for row in rows:
            try:
                amount = Decimal(str(row["amount"]))
            except (InvalidOperation, TypeError, ValueError):
                continue
            stamp = parse_ts(row["fetched_at"])
            if stamp is None:
                continue
            if prev is not None:
                gap = (stamp - prev[1]).total_seconds() / 60.0
                if gap > max_gap_minutes:
                    max_gap_minutes = gap
                if prev[0] > amount:
                    spend += prev[0] - amount
            prev = (amount, stamp)
            samples += 1
            if first_at is None:
                first_at = stamp
            last_at = stamp

        if samples < 2 or first_at is None or last_at is None:
            return {
                "spend": None,
                "samples": samples,
                "coverage_hours": 0.0,
                "max_gap_minutes": round(max_gap_minutes, 1) if samples else None,
                "first_at": first_at,
                "last_at": last_at,
                "prev_at": prev_at,
            }
        coverage = (last_at - first_at).total_seconds() / 3600.0
        return {
            "spend": spend,
            "samples": samples,
            "coverage_hours": round(coverage, 3),
            "max_gap_minutes": round(max_gap_minutes, 1),
            "first_at": first_at,
            "last_at": last_at,
            "prev_at": prev_at,
        }

    # ------------------------------------------------------------------ 告警
    def add_alert(
        self,
        room_code: str | None,
        amount: Any,
        *,
        status: str = "sent",
        reason: str = "",
        kind: str = "balance_low",
        detail: dict[str, Any] | None = None,
        created_at: datetime | None = None,
        sent_at: datetime | None = None,
    ) -> int:
        """写一条告警记录，返回主键。

        status: sent | deferred | cancelled
        kind:   balance_low | balance_critical | hourly_spike
        """
        created = _iso(created_at) or _iso(datetime.now().astimezone())
        sent = _iso(sent_at)
        detail_text = json.dumps(detail, ensure_ascii=False, default=str) if detail else None
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO alerts
                   (room_code, amount, status, reason, kind, detail, created_at, sent_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (room_code, _amount_text(amount), status, reason, kind, detail_text, created, sent),
            )
            return int(cur.lastrowid or 0)

    def mark_alert_sent(
        self,
        alert_id: int,
        *,
        sent_at: datetime | None = None,
        amount: Any = None,
    ) -> bool:
        """把挂起记录标记为已发送；amount 不为 None 时同步刷新金额（补记用当前余额）。"""
        stamp = _iso(sent_at) or _iso(datetime.now().astimezone())
        with self._conn() as conn:
            if amount is None:
                cur = conn.execute(
                    "UPDATE alerts SET status='sent', sent_at=? WHERE id=?",
                    (stamp, alert_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE alerts SET status='sent', sent_at=?, amount=? WHERE id=?",
                    (stamp, _amount_text(amount), alert_id),
                )
            return cur.rowcount > 0

    def cancel_alert(self, alert_id: int, reason: str = "") -> bool:
        """撤销挂起记录（补记时发现余额已恢复，或金额被更新的读数取代）。"""
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE alerts SET status='cancelled', reason=? WHERE id=? AND status='deferred'",
                (reason, alert_id),
            )
            return cur.rowcount > 0

    def last_sent_alert(
        self, room_code: str | None, kind: str | None = None
    ) -> dict[str, Any] | None:
        """最近一条已发送告警，去重与最小间隔判断都用它。

        kind 为 None 时不限类型（兼容旧调用）；告警策略按 kind 分别去重，
        这样「10 元预警」不会挡住「5 元告警」。
        """
        sql = ("SELECT * FROM alerts WHERE room_code=? AND status='sent'")
        args: list[Any] = [room_code]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        sql += " ORDER BY COALESCE(sent_at, created_at) DESC, id DESC LIMIT 1"
        with self._conn() as conn:
            row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def pending_alert(
        self, room_code: str | None, kind: str | None = None
    ) -> dict[str, Any] | None:
        """静默期挂起、尚未补记的告警（同一房间同一类型只保留最新一条）。"""
        sql = "SELECT * FROM alerts WHERE room_code=? AND status='deferred'"
        args: list[Any] = [room_code]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        sql += " ORDER BY created_at DESC, id DESC LIMIT 1"
        with self._conn() as conn:
            row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def alerts(
        self,
        room_code: str | None = None,
        *,
        limit: int = 50,
        status: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM alerts"
        where: list[str] = []
        args: list[Any] = []
        if room_code:
            where.append("room_code=?")
            args.append(room_code)
        if status:
            where.append("status=?")
            args.append(status)
        if kind:
            where.append("kind=?")
            args.append(kind)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ 缓存
    def meta_get(self, key: str) -> str | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row and row["value"] is not None else None

    def meta_set(self, key: str, value: Any, *, now: datetime | None = None) -> None:
        stamp = _iso(now or datetime.now().astimezone())
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO meta (key, value, updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                  updated_at=excluded.updated_at""",
                (key, None if value is None else str(value), stamp),
            )

    def meta_updated_at(self, key: str) -> datetime | None:
        with self._conn() as conn:
            row = conn.execute("SELECT updated_at FROM meta WHERE key=?", (key,)).fetchone()
        return parse_ts(row["updated_at"]) if row else None

    # ------------------------------------------------------------------ 清理
    def purge(
        self,
        days: int = 90,
        *,
        now: datetime | None = None,
        vacuum: bool = True,
    ) -> dict[str, int]:
        """删除 days 天前的读数与已结束的告警；挂起中的告警保留（仍是待办）。

        返回 {"readings": n, "alerts": m}。时间戳统一为本地时区秒级 ISO 字符串，
        同机同时区下可直接做字符串比较。
        """
        if days < 0:
            raise ValueError("days 不能为负数")
        cutoff = (now or datetime.now().astimezone()) - timedelta(days=days)
        cutoff_text = _iso(cutoff)
        with self._conn() as conn:
            readings = conn.execute(
                "DELETE FROM readings WHERE fetched_at < ?", (cutoff_text,)
            ).rowcount
            alerts = conn.execute(
                "DELETE FROM alerts WHERE created_at < ? AND status != 'deferred'",
                (cutoff_text,),
            ).rowcount
        if vacuum:
            with self._conn() as conn:
                conn.execute("VACUUM")
        return {"readings": int(readings), "alerts": int(alerts)}
