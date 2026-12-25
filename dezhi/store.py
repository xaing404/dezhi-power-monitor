"""SQLite 读数、告警与投递记录。

用途：
    1. 余额趋势 / 日均消耗估算（剩余可用天数）
    2. 汇总按周期去重，告警按事件和渠道记录结果
    3. 静默期挂起与次日补记（alerts.status = deferred）
    4. 按类型告警：余额预警 / 余额告警 / 短时高耗（alerts.kind）
    5. 缓存会变但不常变的值：电价、上次趋势拉取时间（meta 表）
    6. 90 天数据清理（purge）
"""

from __future__ import annotations

import json
import random
import sqlite3
import time
from uuid import uuid4
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator

from .models import BalanceReading, money_text, number, row_amount
from .errors import ParseError
from .consumption import consumption_intervals, meter_hour

DB_ZONE = timezone(timedelta(hours=8))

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
    today_kwh   TEXT,
    unit_price  TEXT,
    meter_verified INTEGER NOT NULL DEFAULT 0,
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

CREATE TABLE IF NOT EXISTS reading_conflicts (
    reading_id INTEGER NOT NULL, old_amount TEXT, new_amount TEXT,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS alert_delivery (
    alert_id INTEGER NOT NULL, channel TEXT NOT NULL, state TEXT NOT NULL,
    result TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY(alert_id,channel)
);
CREATE TABLE IF NOT EXISTS blackout_member_delivery (
    room_code TEXT NOT NULL, recipient_key TEXT NOT NULL,
    event_id INTEGER NOT NULL, sampled_at TEXT NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(room_code, recipient_key)
);
CREATE TABLE IF NOT EXISTS balance_member_delivery (
    room_code TEXT NOT NULL, kind TEXT NOT NULL, recipient_key TEXT NOT NULL,
    event_id INTEGER NOT NULL, sampled_at TEXT NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(room_code, kind, recipient_key)
);
CREATE TABLE IF NOT EXISTS summary_delivery (
    period TEXT PRIMARY KEY, owner TEXT NOT NULL, stage TEXT NOT NULL, message_id TEXT NOT NULL,
    updated_at TEXT NOT NULL, result TEXT
);
CREATE TABLE IF NOT EXISTS poll_cycles (
    room_code TEXT NOT NULL, slot_at TEXT NOT NULL,
    primary_at TEXT NOT NULL, primary_result TEXT NOT NULL, primary_amount TEXT,
    recheck_at TEXT, recheck_result TEXT,
    PRIMARY KEY(room_code, slot_at)
);
CREATE TABLE IF NOT EXISTS forecast_log (
    room_code TEXT NOT NULL, sampled_at TEXT NOT NULL, anchor_at TEXT NOT NULL,
    balance TEXT NOT NULL, reason TEXT NOT NULL,
    base_minutes TEXT NOT NULL, minutes TEXT NOT NULL,
    factor TEXT NOT NULL, expected_cost TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    actual_cost TEXT, error TEXT, matched_at TEXT,
    depletion_error TEXT, depletion_matched_at TEXT,
    PRIMARY KEY(room_code, sampled_at)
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
CREATE INDEX IF NOT EXISTS idx_readings_instant ON readings(room_code, julianday(fetched_at));
CREATE INDEX IF NOT EXISTS idx_alerts_room_time ON alerts(room_code, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status);
CREATE INDEX IF NOT EXISTS idx_alerts_kind ON alerts(kind, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_forecast_anchor ON forecast_log(room_code, anchor_at);
"""

# 老库升级：CREATE TABLE IF NOT EXISTS 不会补列，必须显式 ALTER
MIGRATIONS = (
    ("readings", "today_kwh", "ALTER TABLE readings ADD COLUMN today_kwh TEXT"),
    ("readings", "unit_price", "ALTER TABLE readings ADD COLUMN unit_price TEXT"),
    ("readings", "meter_verified", "ALTER TABLE readings ADD COLUMN meter_verified INTEGER NOT NULL DEFAULT 0"),
    ("alerts", "kind", "ALTER TABLE alerts ADD COLUMN kind TEXT DEFAULT 'balance_low'"),
    ("alerts", "detail", "ALTER TABLE alerts ADD COLUMN detail TEXT"),
)


def _iso(value: datetime | None) -> str | None:
    """新写入统一到东八区。旧数据通过 julianday 按实际时间比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=DB_ZONE)
    return value.astimezone(DB_ZONE).isoformat(timespec="seconds")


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
        return value if value.tzinfo else value.replace(tzinfo=DB_ZONE)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=DB_ZONE)
    return None


class ReadingStore:
    def __init__(self, path: str | Path = ".state/readings.db", *, readonly: bool = False):
        self.path = Path(path)
        self.readonly = readonly
        if readonly:
            if not self.path.is_file():
                raise FileNotFoundError("找不到指定数据库")
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA_TABLES)
            conn.execute("BEGIN IMMEDIATE")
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
    def _conn(self, *, timeout: float = 10) -> Iterator[sqlite3.Connection]:
        """每次操作独立连接，正常结束提交、异常回滚，用完立即关闭。

        不用 ``with sqlite3.connect(...)``：它只提交不关闭，Windows 上会一直占着
        文件句柄（临时目录删不掉、备份也拷不走）。
        """
        uri = self.path.resolve().as_uri() + "?mode=ro" if self.readonly else self.path
        conn = sqlite3.connect(uri, uri=self.readonly, timeout=timeout)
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
        # 仅重试可幂等的读数事务，包含告警或外部投递的整轮不能重放。
        try:
            self._save_once(reading)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorname", "") not in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
                raise
            time.sleep(random.uniform(0.05, 0.25))
            self._save_once(reading)

    def _save_once(self, reading: BalanceReading) -> None:
        room_code = reading.room.room_code if reading.room else None
        if not room_code or not room_code.strip() or number(reading.amount) is None:
            raise ParseError("拒绝保存空房间或无效读数")
        stamp = _iso(reading.fetched_at)
        with self._conn(timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute(
                "SELECT id,amount,fetched_at FROM readings WHERE room_code=? "
                "AND julianday(fetched_at)=julianday(?) ORDER BY id DESC LIMIT 1",
                (room_code, stamp),
            ).fetchone()
            if old:
                # 同秒异值保留证据及原主键，兼容旧偏移，禁止 REPLACE 删除历史行。
                stamp = old["fetched_at"]
                if number(old["amount"]) != reading.amount:
                    conn.execute("INSERT INTO reading_conflicts(reading_id,old_amount,new_amount) VALUES (?,?,?)",
                                 (old["id"], old["amount"], str(reading.amount)))
                    # 更正某个周期会同时改变前后两笔扣费，也会打断跨过该点的耗尽记录。
                    when = parse_ts(stamp)
                    edge = meter_hour(when)
                    conn.execute(
                        "UPDATE forecast_log SET status='conflict', actual_cost=NULL, error=NULL, "
                        "matched_at=NULL WHERE room_code=? AND (anchor_at IN (?,?) OR sampled_at=?)",
                        (room_code, _iso(edge - timedelta(hours=1)), _iso(edge), _iso(when)),
                    )
                    conn.execute(
                        "UPDATE forecast_log SET depletion_error=NULL, depletion_matched_at=NULL "
                        "WHERE room_code=? AND sampled_at<=? AND depletion_matched_at>=?",
                        (room_code, _iso(when), _iso(when)),
                    )
            conn.execute(
                """INSERT INTO readings
                   (room_code, room_name, amount, unit, status, endpoint, source_path, fetched_at,
                    today_kwh, unit_price, meter_verified)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(room_code,fetched_at) DO UPDATE SET
                   room_name=excluded.room_name, amount=excluded.amount, unit=excluded.unit,
                   status=excluded.status, endpoint=excluded.endpoint, source_path=excluded.source_path,
                   today_kwh=excluded.today_kwh, unit_price=excluded.unit_price,
                   meter_verified=excluded.meter_verified""",
                (room_code, reading.room.name, str(reading.amount), reading.unit, reading.status,
                 reading.endpoint, reading.source_path, stamp, _amount_text(reading.today_kwh),
                 _amount_text(reading.unit_price), int(reading.meter_verified)),
            )

    def history(self, room_code: str, limit: int = 50, *, through: datetime | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM readings WHERE room_code=?"
        params = [room_code]
        if through is not None:
            sql += " AND julianday(fetched_at)<=julianday(?)"
            params.append(_iso(through))
        with self._conn() as conn:
            rows = conn.execute(sql + " ORDER BY julianday(fetched_at) DESC LIMIT ?",
                                (*params, limit)).fetchall()
        return [dict(r) for r in rows]

    def readings_between(
        self,
        room_code: str,
        start: datetime,
        end: datetime,
        *,
        limit: int = -1,
    ) -> list[dict[str, Any]]:
        """按时间升序取窗口内读数，``_ts`` 已解析为 datetime。

        供 runtime 画像使用：``history(limit=2000)`` 在高频采样（如 1 分钟一次）
        时会把 7 天窗口截断到前几小时，这里直接按时间范围查询，默认不截断。
        """
        if end <= start:
            raise ValueError("end 必须晚于 start")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT *
                   FROM readings
                   WHERE room_code=? AND julianday(fetched_at) BETWEEN julianday(?) AND julianday(?)
                   ORDER BY julianday(fetched_at) ASC LIMIT ?""",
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
        """只读紧邻前一条。同一时刻可能已落库，遇到坏点由调用方中断比较。"""
        if not room_code:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """SELECT * FROM readings
                   WHERE room_code=? AND julianday(fetched_at)<julianday(?)
                   ORDER BY julianday(fetched_at) DESC LIMIT 1""",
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
        rows = self.readings_between(room_code, start, end)
        rows.reverse()
        if len(rows) < 2:
            return None
        newest, oldest = row_amount(rows[0]), row_amount(rows[-1])
        if newest is None or oldest is None:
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
        *,
        max_gap_minutes: float | None = None,
        through: datetime | None = None,
        include_gaps: bool = False,
    ) -> dict[str, Any]:
        """按正长度交集分摊。仅历史子窗口可取截至 through 的后一条读数。

        样本数和最后读数严格限于窗口。仅消费汇总可选择计入整段核对过的断采。
        """
        if end <= start:
            raise ValueError("end 必须晚于 start")
        start, end = (d.replace(microsecond=0) for d in (start, end))
        with self._conn() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            prefix = "SELECT * FROM readings WHERE room_code=? AND julianday(fetched_at)"
            prev = conn.execute(prefix + "<julianday(?) ORDER BY julianday(fetched_at) DESC LIMIT 1",
                                (room_code, _iso(start))).fetchone()
            rows = conn.execute(prefix + " BETWEEN julianday(?) AND julianday(?) ORDER BY julianday(fetched_at)",
                                (room_code, _iso(start), _iso(end))).fetchall()
            if prev:
                rows.insert(0, prev)
            if through and through > end:
                nxt = conn.execute(prefix + ">julianday(?) AND julianday(fetched_at)<=julianday(?) "
                                   "ORDER BY julianday(fetched_at) LIMIT 1",
                                   (room_code, _iso(end), _iso(through))).fetchone()
                if nxt:
                    rows.append(nxt)

        limit = timedelta(minutes=180 if max_gap_minutes is None else max_gap_minutes)
        previous_valid = first_at = last_at = last_row = last_gap = None
        spend = visible = Decimal(0)
        samples = seconds = longest = invalid = gap_seconds = 0
        points = [dict(raw, _ts=parse_ts(raw["fetched_at"])) for raw in rows]
        for row in points:
            stamp = row["_ts"]
            if stamp is None or row_amount(row) is None:
                invalid += 1
                continue
            if start <= stamp <= end:
                first_at = first_at or stamp
                last_at, last_row = stamp, row
                samples += 1
                last_gap = (stamp - previous_valid).total_seconds() if previous_valid else None
            previous_valid = stamp
        suspect = 0
        for segment in consumption_intervals(points, limit):
            gap = int((segment.end - segment.start).total_seconds())
            overlap = int((min(end, segment.end) - max(start, segment.start)).total_seconds())
            if overlap <= 0 or gap <= 0:
                continue
            longest = max(longest, gap)
            suspect += segment.suspect
            if segment.drop >= 0:
                visible += segment.drop * overlap / gap
            if segment.spend is not None:
                spend += segment.spend * overlap / gap
                seconds += overlap
            elif include_gaps and segment.gap_spend is not None and overlap == gap:
                spend += segment.gap_spend
                seconds += gap
                gap_seconds += gap
        if last_row is not None:
            last_row = {key: value for key, value in last_row.items() if key != "_ts"}
        return {
            "spend": spend if seconds else None,
            "visible_drop": visible,
            "invalid_samples": invalid, "suspect_intervals": suspect,
            "samples": samples, "coverage_hours": round(seconds / 3600, 3),
            "coverage_seconds": seconds,
            "gap_seconds": gap_seconds,
            "max_gap_minutes": round(longest / 60, 1) if samples else None,
            "last_gap_seconds": last_gap, "first_at": first_at, "last_at": last_at,
            "last_row": last_row, "prev_at": parse_ts(prev["fetched_at"]) if prev else None,
        }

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
        level_state: tuple[str, int] | None = None,
        same_level_interval_minutes: float = 0,
    ) -> int | None:
        """写一条告警记录，返回主键；同级重复提醒尚未到期时返回 None。

        status: sent | deferred | cancelled
        kind:   balance_low | balance_critical | hourly_spike
        """
        created = _iso(created_at) or _iso(datetime.now().astimezone())
        sent = _iso(sent_at)
        detail_text = json.dumps(detail, ensure_ascii=False, default=str) if detail else None
        with self._conn() as conn:
            transition = False
            if level_state:
                # 与插入和更新等级共用事务，避免 watch 和手动查询同时发送。
                conn.execute("BEGIN IMMEDIATE")
                key, level = level_state
                state = conn.execute("SELECT value,updated_at FROM meta WHERE key=?", (key,)).fetchone()
                transition = not state or state["value"] != str(level)
                previous = parse_ts(state["updated_at"]) if not transition else None
                if (previous and same_level_interval_minutes > 0
                        and (parse_ts(created) - previous).total_seconds() < same_level_interval_minutes * 60):
                    # 全部渠道明确失败时允许下轮重试。待处理、未知或部分成功不重复投递。
                    receipts = {row["state"] for row in conn.execute(
                        """SELECT state FROM alert_delivery WHERE alert_id=(
                            SELECT id FROM alerts WHERE room_code=? AND kind=? AND status='sent'
                            ORDER BY id DESC LIMIT 1)""", (room_code, kind),
                    )}
                    failed = {"failed", "unavailable"}
                    if not (receipts & failed and receipts <= failed | {"skipped"}):
                        return None
            cur = conn.execute(
                """INSERT INTO alerts
                   (room_code, amount, status, reason, kind, detail, created_at, sent_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (room_code, _amount_text(amount), status, reason, kind, detail_text, created, sent),
            )
            event_id = int(cur.lastrowid)
            send_email = True
            if status == "sent":
                send_email = self._register_delivery(conn, event_id, sent or created, transition=transition)
            # 主查持平时不能刷新同级计时，否则补查的实际扣费可能被拦住。
            if level_state and send_email:
                key, level = level_state
                conn.execute("INSERT OR REPLACE INTO meta(key,value,updated_at) VALUES (?,?,?)",
                             (key, str(level), created))
            return event_id

    @staticmethod
    def _unchanged_balance(conn, event_id, stamp):
        """在告警写事务内判定，避免并发采集、重启或同秒重放重复发信。"""
        current = conn.execute("SELECT room_code,kind,amount FROM alerts WHERE id=?", (event_id,)).fetchone()
        room, kind, amount = current
        if kind not in ("balance_repeat", "balance_critical") and not (kind or "").startswith("balance_level_"):
            return False
        previous = conn.execute(
            """SELECT amount,COALESCE(sent_at,created_at) AS stamp FROM alerts
               WHERE room_code=? AND kind=? AND status='sent' AND id<>?
               ORDER BY julianday(COALESCE(sent_at,created_at)) DESC,id DESC LIMIT 1""",
            (room, kind, event_id),
        ).fetchone()
        if previous is None or number(amount) is None:
            return False
        # 跨进程处理同一秒的读数时，以已占位的告警为准。旧读数不倒放。
        prior = number(previous["amount"])
        if parse_ts(previous["stamp"]) > parse_ts(stamp):
            return True
        # 冷却期内可能已经变过价，比较上一次有效读数，不能只查上次邮件。
        for row in conn.execute(
            """SELECT amount,unit,status FROM readings WHERE room_code=?
               AND julianday(fetched_at)>julianday(?) AND julianday(fetched_at)<julianday(?)
               ORDER BY julianday(fetched_at) DESC""", (room, previous["stamp"], stamp),
        ):
            value = row_amount(dict(row))
            if value is not None:
                prior = value
                break
        return prior is not None and money_text(prior) == money_text(amount)

    @classmethod
    def _register_delivery(cls, conn, event_id, stamp, *, transition=False):
        # alerts.sent 表示策略触发，不能用作外部渠道回执。
        # 在写事务中确认首次进档或换档，避免真实升级被相同的显示金额遮挡。
        unchanged = not transition and cls._unchanged_balance(conn, event_id, stamp)
        conn.executemany("INSERT OR IGNORE INTO alert_delivery(alert_id,channel,state,result,updated_at) "
                         "VALUES (?,?,?,?,?)", [
                             (event_id, "email", "skipped" if unchanged else "pending",
                              "unchanged_balance" if unchanged else None, stamp),
                             (event_id, "webhook", "pending", None, stamp),
                         ])
        return not unchanged

    def begin_delivery(self, event_id, channel) -> bool:
        """只有未提交或明确失败的渠道可以开始。提交期间崩溃按未知处理。"""
        with self._conn() as conn:
            return conn.execute(
                "UPDATE alert_delivery SET state='unknown',updated_at=? WHERE alert_id=? "
                "AND channel=? AND state IN ('pending','failed','unavailable')",
                (_iso(datetime.now().astimezone()), event_id, channel),
            ).rowcount == 1

    def finish_delivery(self, event_id, channel, delivery) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE alert_delivery SET state=?,result=?,updated_at=? "
                         "WHERE alert_id=? AND channel=? AND state='unknown'",
                         (delivery.state, delivery.result, _iso(datetime.now().astimezone()), event_id, channel))

    def delivery_states(self, event_id) -> dict[str, str]:
        with self._conn() as conn:
            return dict(conn.execute("SELECT channel,state FROM alert_delivery WHERE alert_id=?", (event_id,)))

    def recover_balance_members(self, room_code: str, at: datetime) -> None:
        """到达恢复线时推进共同水位，清除其前各级普通成员的投递记录。"""
        stamp = _iso(at)
        with self._conn() as conn:
            changed = conn.execute(
                """INSERT INTO meta(key,value,updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
                   WHERE julianday(meta.value)<julianday(excluded.value)""",
                (f"alert:blackout:recovered:{room_code}", stamp, stamp),
            ).rowcount
            if changed:
                for table in ("blackout_member_delivery", "balance_member_delivery"):
                    conn.execute(
                        f"DELETE FROM {table} WHERE room_code=? "
                        "AND julianday(sampled_at)<=julianday(?)", (room_code, stamp),
                    )

    def begin_blackout_member(self, room_code: str, recipient_key: str, event_id: int) -> bool:
        """原子占位后才能发邮件；当机或结果未知不重发，明确拒绝才可用新读数再试。"""
        with self._conn() as conn:
            return conn.execute(
                """INSERT INTO blackout_member_delivery(room_code,recipient_key,event_id,sampled_at,state)
                   SELECT a.room_code,?,a.id,a.created_at,'unknown' FROM alerts a
                   WHERE a.id=? AND a.room_code=? AND a.status='sent' AND a.kind='balance_level_3'
                   AND NOT EXISTS (SELECT 1 FROM meta WHERE key=?
                                   AND julianday(value)>=julianday(a.created_at))
                   ON CONFLICT(room_code,recipient_key) DO UPDATE SET event_id=excluded.event_id,
                       sampled_at=excluded.sampled_at,state=excluded.state
                   WHERE blackout_member_delivery.state='failed'
                   AND julianday(blackout_member_delivery.sampled_at)<julianday(excluded.sampled_at)""",
                (recipient_key, event_id, room_code, f"alert:blackout:recovered:{room_code}"),
            ).rowcount == 1

    def finish_blackout_member(self, room_code: str, recipient_key: str, event_id: int, state: str) -> None:
        # 只结算自己的占位，不能覆盖恢复后下一轮的记录。
        if state not in {"accepted", "partial", "failed"}:
            return
        with self._conn() as conn:
            conn.execute(
                """UPDATE blackout_member_delivery SET state=?
                   WHERE room_code=? AND recipient_key=? AND event_id=? AND state='unknown'""",
                (state, room_code, recipient_key, event_id),
            )

    def begin_balance_member(self, room_code: str, recipient_key: str, event_id: int) -> bool:
        """为 1/2/4 档逐人占位；3 档沿用 1.10.4 的原表，升级/回退均保留去重。"""
        watermark_key = f"alert:blackout:recovered:{room_code}"
        # 回退时旧版能推进水位但不会清理新表；升级后仍以该水位为准。
        with self._conn() as conn:
            return conn.execute(
                """INSERT INTO balance_member_delivery(room_code,kind,recipient_key,event_id,sampled_at,state)
                   SELECT a.room_code,a.kind,?,a.id,a.created_at,'unknown' FROM alerts a
                   WHERE a.id=? AND a.room_code=? AND a.status='sent'
                   AND a.kind IN ('balance_level_1','balance_level_2','balance_level_4')
                   AND NOT EXISTS (SELECT 1 FROM meta WHERE key=?
                                    AND julianday(value)>=julianday(a.created_at))
                   ON CONFLICT(room_code,kind,recipient_key) DO UPDATE SET event_id=excluded.event_id,
                        sampled_at=excluded.sampled_at,state=excluded.state
                   WHERE julianday(balance_member_delivery.sampled_at)<julianday(excluded.sampled_at)
                   AND (balance_member_delivery.state='failed'
                        OR julianday(balance_member_delivery.sampled_at)<=(SELECT julianday(value)
                                                                          FROM meta WHERE key=?))""",
                (recipient_key, event_id, room_code, watermark_key, watermark_key),
            ).rowcount == 1

    def finish_balance_member(self, room_code: str, recipient_key: str, event_id: int, state: str) -> None:
        if state not in {"accepted", "partial", "failed"}:
            return
        with self._conn() as conn:
            conn.execute(
                """UPDATE balance_member_delivery SET state=?
                   WHERE room_code=? AND recipient_key=? AND event_id=? AND state='unknown'""",
                (state, room_code, recipient_key, event_id),
            )

    def last_accepted(self, room_code, kind):
        with self._conn() as conn:
            row = conn.execute(
                """SELECT a.* FROM alerts a JOIN alert_delivery d ON d.alert_id=a.id
                   WHERE a.room_code=? AND a.kind=? AND d.channel='email' AND d.state IN ('accepted','partial')
                   ORDER BY julianday(a.created_at) DESC, a.id DESC LIMIT 1""", (room_code, kind),
            ).fetchone()
            return dict(row) if row else None

    def recovery_event(self, room_code, now, *, valid: bool, retry: bool) -> int | None:
        """只重试同一恢复事件，余额回落、切换策略或超过 24 小时即作废。"""
        with self._conn() as conn:
            row = conn.execute(
                """SELECT a.id,a.created_at FROM alerts a JOIN alert_delivery d ON a.id=d.alert_id
                   WHERE a.room_code=? AND a.kind='balance_recovered'
                   AND d.state IN ('pending','failed','unavailable')
                   ORDER BY a.id DESC LIMIT 1""", (room_code,),
            ).fetchone()
            if not row:
                return None
            created = parse_ts(row["created_at"])
            if not valid or not created or now - created >= timedelta(days=1):
                conn.execute("UPDATE alert_delivery SET state='expired',updated_at=? WHERE alert_id=? "
                             "AND state IN ('pending','failed','unavailable')", (_iso(now), row["id"]))
            elif retry and now >= created:
                return row["id"]
            return None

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
            if cur.rowcount:
                self._register_delivery(conn, alert_id, stamp)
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
        sql += " ORDER BY julianday(COALESCE(sent_at, created_at)) DESC, id DESC LIMIT 1"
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
        sql += " ORDER BY julianday(created_at) DESC, id DESC LIMIT 1"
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
        sql += " ORDER BY julianday(created_at) DESC, id DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ 缓存
    def summary_available(self, key, value, now) -> bool:
        period = f"{key}:{value}"
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM summary_delivery WHERE period=?", (period,)).fetchone()
            if row and row["stage"] == "building":
                return now - parse_ts(row["updated_at"]) >= timedelta(minutes=15)
            if row and row["stage"] not in ("failed", "build_failed"):
                return False
            return not conn.execute("SELECT 1 FROM meta WHERE key=? OR (key=? AND value=?)",
                                    (period, key, value)).fetchone()

    def start_summary(self, key, value, now):
        """BEGIN IMMEDIATE 下同时维护旧版占位与构建租约。仅构建阶段可超时接管。"""
        period = f"{key}:{value}"
        owner = uuid4().hex
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM meta WHERE key=? AND value=?", (key, value)).fetchone():
                return None
            row = conn.execute("SELECT * FROM summary_delivery WHERE period=?", (period,)).fetchone()
            if row and row["stage"] == "building":
                if now - parse_ts(row["updated_at"]) < timedelta(minutes=15):
                    return None
            elif row and row["stage"] not in ("failed", "build_failed"):
                return None
            elif conn.execute("SELECT 1 FROM meta WHERE key=?", (period,)).fetchone():
                return None
            message_id = row["message_id"] if row else f"<{uuid4().hex}@dezhi.local>"
            conn.execute("INSERT OR REPLACE INTO meta(key,value,updated_at) VALUES (?,?,?)",
                         (period, value, _iso(now)))
            conn.execute("INSERT OR REPLACE INTO summary_delivery(period,owner,stage,message_id,updated_at) "
                         "VALUES (?,?,'building',?,?)", (period, owner, message_id, _iso(now)))
        return period, owner, message_id

    def advance_summary(self, ticket, stage, now, result="") -> bool:
        period, owner, _ = ticket
        expected = "building" if stage in ("submitting", "build_failed") else "unknown"
        # 在 SMTP 调用前持久化未知，进程退出时禁止自动重投。
        state = "unknown" if stage == "submitting" else stage
        with self._conn() as conn:
            updated = conn.execute(
                "UPDATE summary_delivery SET stage=?,updated_at=?,result=? "
                "WHERE period=? AND owner=? AND stage=?",
                (state, _iso(now), result, period, owner, expected),
            ).rowcount
            if updated and stage in ("failed", "build_failed"):
                conn.execute("DELETE FROM meta WHERE key=?", (period,))
            return bool(updated)

    def start_poll(self, room_code, slot, at, result, amount) -> bool:
        """按计划时刻去重，同一分钟重启不覆盖已记录的主查。"""
        with self._conn() as conn:
            return conn.execute(
                "INSERT INTO poll_cycles(room_code,slot_at,primary_at,primary_result,primary_amount) "
                "VALUES(?,?,?,?,?) ON CONFLICT(room_code,slot_at) DO NOTHING",
                (room_code, _iso(slot), _iso(at), result, _amount_text(amount)),
            ).rowcount == 1

    def finish_recheck(self, room_code, slot, at, result) -> bool:
        with self._conn() as conn:
            return conn.execute(
                "UPDATE poll_cycles SET recheck_at=?,recheck_result=? WHERE room_code=? AND slot_at=? "
                "AND primary_result='unchanged' AND recheck_result IS NULL",
                (_iso(at), result, room_code, _iso(slot)),
            ).rowcount == 1

    def poll_cycles(self, room_code: str, through: datetime) -> list[dict[str, Any]]:
        """按主查计划时刻取最近 24 小时，回看历史时隐藏当时还没有发生的补查。"""
        end = _iso(through)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT slot_at, primary_at, primary_result, primary_amount, recheck_at, recheck_result "
                "FROM poll_cycles WHERE room_code=? AND slot_at>? AND slot_at<=? AND primary_at<=? "
                "ORDER BY slot_at",
                (room_code, _iso(through - timedelta(hours=24)), end, end),
            ).fetchall()
        cycles = [dict(row) for row in rows]
        for row in cycles:
            if row["recheck_at"] and row["recheck_at"] > end:
                row["recheck_at"] = row["recheck_result"] = None
        return cycles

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

    def meta_claim(self, key: str, value: Any, *, now: datetime | None = None) -> bool:
        """原子占位：仅当 ``meta[key] != value`` 时写入，返回是否抢到。

        「读—判—写」压成一条 SQL，靠 SQLite 写锁串行化。多个进程共享同一个库
        （例如两个容器挂同一个卷）时，只有一个调用方拿到 ``True``。

        ``meta_get`` + ``meta_set`` 两步走做不到这一点：两个进程可能同时读到
        「还没发」，然后各发一封——去重键在这种情况下形同虚设。

        ``ON CONFLICT ... DO UPDATE ... WHERE`` 在条件不满足时不产生更新，
        ``rowcount`` 为 0；条件满足或首次插入时为 1。
        """
        stamp = _iso(now or datetime.now().astimezone())
        text = None if value is None else str(value)
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO meta (key, value, updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                                  updated_at=excluded.updated_at
                   WHERE meta.value IS NOT excluded.value""",
                (key, text, stamp),
            )
            return cur.rowcount == 1

    def meta_release(self, key: str, value: Any) -> bool:
        """仅当 ``meta[key]`` 仍等于 ``value`` 时删除，返回是否真的删掉。

        给「抢到占位但后续动作失败」回滚用。带值比较是为了不误删别人后来写进去
        的键——那说明另一个进程已经接手，回滚它只会把它的去重标记抹掉。
        """
        text = None if value is None else str(value)
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM meta WHERE key=? AND value IS ? "
                               "AND NOT EXISTS (SELECT 1 FROM summary_delivery WHERE period=? "
                               "AND stage NOT IN ('failed','build_failed'))", (key, text, key))
            return cur.rowcount == 1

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

        返回 {"readings": n, "alerts": m}。时间戳按实际时间比较。
        """
        if days < 0:
            raise ValueError("days 不能为负数")
        cutoff = (now or datetime.now().astimezone()) - timedelta(days=days)
        cutoff_text = _iso(cutoff)
        with self._conn() as conn:
            readings = conn.execute(
                "DELETE FROM readings WHERE julianday(fetched_at) < julianday(?)", (cutoff_text,)
            ).rowcount
            alerts = conn.execute(
                "DELETE FROM alerts WHERE julianday(created_at) < julianday(?) AND status != 'deferred'",
                (cutoff_text,),
            ).rowcount
            conn.execute("DELETE FROM reading_conflicts WHERE reading_id NOT IN (SELECT id FROM readings)")
            conn.execute("DELETE FROM poll_cycles WHERE slot_at < ?", (cutoff_text,))
            conn.execute("DELETE FROM forecast_log WHERE sampled_at < ?", (cutoff_text,))
            conn.execute("DELETE FROM alert_delivery WHERE alert_id NOT IN (SELECT id FROM alerts)")
            conn.execute("DELETE FROM meta WHERE key LIKE 'alert:last_error:%' "
                         "AND key NOT IN (SELECT 'alert:last_error:' || id FROM alerts)")
        if vacuum:
            with self._conn() as conn:
                conn.execute("VACUUM")
        return {"readings": int(readings), "alerts": int(alerts)}
