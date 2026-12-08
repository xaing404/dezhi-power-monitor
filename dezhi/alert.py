"""告警策略：余额阈值（两级）+ 短时高耗 + 去重 + 静默顺延。

判定分两条独立链路：

**余额**（`process`）
    * 预警线 `alert.threshold`（默认 10 元）→ 写 ALERT，仅日志；
    * 告警线 `alert.mail_threshold`（默认 5 元）→ 写 ALERT + 发邮件；
    * 两级各自去重，10 元预警不会挡住 5 元告警；
    * 同一金额只记一次（判据落 SQLite，重启仍生效）；
    * 静默时段挂起为 `deferred`，结束后首次运行补记；夜里充值则撤销。

**低余额高频提醒**（`process` 内前置分支）
    * 余额 ≤ `alert.repeat.threshold`（默认 3 元）时接管余额判定；
    * 每 `interval_minutes`（默认 30 分钟）发一封邮件，不看金额是否变化；
    * 默认**突破静默**，余额回升到阈值以上后恢复原两级；
    * 接管期间不再单独触发 10 元 / 5 元档，避免同一读数连发多封。

**短时高耗**（`check_spike`）
    * 最近窗口（默认 1 小时）费用速率 > `alert.spike.threshold`（默认 4 元/小时）；
    * 默认**不受静默限制**——高耗可能是电器异常，属于安全告警；
    * 冷却 `cooldown_hours`，避免连续刷屏。

本模块只产出决策，不直接发邮件。日志行由 :meth:`AlertDecision.line` 生成，
CLI 负责输出与投递（邮件在 `dezhi/notify.py`）。

状态含义：

==========  ==========================================================
status      含义
==========  ==========================================================
ok          余额正常或未取到金额，无需告警
sent        已发送（含静默期补记），应输出一行 ``ALERT``
deferred    静默期命中，已挂起，输出一行 ``DEFER``
cancelled   挂起后余额恢复，撤销，不输出 ALERT
suppressed  命中阈值但被去重 / 最小间隔 / 冷却 / 静默丢弃拦下
==========  ==========================================================
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from .models import BalanceReading
from .store import ReadingStore

log = logging.getLogger("dezhi.alert")

_VERBS = {"sent": "ALERT", "deferred": "DEFER", "cancelled": "CANCEL"}

KIND_LOW = "balance_low"
KIND_CRITICAL = "balance_critical"
KIND_REPEAT = "balance_repeat"
KIND_SPIKE = "hourly_spike"
KIND_ORDER = (KIND_CRITICAL, KIND_LOW)


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _parse_hhmm(text: str) -> dtime:
    hour, _, minute = text.strip().partition(":")
    return dtime(int(hour), int(minute or 0))


def parse_quiet_hours(spec: str | None) -> tuple[dtime, dtime] | None:
    """解析 ``"23:00-07:00"``；空串或非法格式返回 None（视为不静默）。"""
    text = (spec or "").strip()
    if not text:
        return None
    left, sep, right = text.partition("-")
    if not sep:
        log.warning("quiet_hours 格式错误（缺少 '-'）：%r，已忽略", spec)
        return None
    try:
        return _parse_hhmm(left), _parse_hhmm(right)
    except ValueError:
        log.warning("quiet_hours 格式错误：%r，已忽略", spec)
        return None


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.astimezone()
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.astimezone()
    return None


@dataclass(frozen=True)
class AlertDecision:
    """一次告警判定的结果，自带可打印的日志行。"""

    status: str
    reason: str
    amount: Decimal | None = None
    threshold: float = 0.0
    room_code: str = ""
    room_name: str = ""
    at: datetime | None = None
    alert_id: int | None = None
    kind: str = KIND_LOW
    email: bool = False
    detail: dict[str, Any] | None = None

    @property
    def notify(self) -> bool:
        """是否需要立即输出 ALERT 并投递。"""
        return self.status == "sent"

    def line(self) -> str:
        """结构化日志行，字段顺序固定，便于 grep / 验收脚本解析。"""
        verb = _VERBS.get(self.status, "SKIP")
        stamp = self.at.isoformat(timespec="seconds") if self.at else "-"
        if self.kind == KIND_SPIKE:
            rate = f"{self.amount:.2f}" if self.amount is not None else "-"
            gap = "-"
            if self.detail and self.detail.get("gap_minutes") is not None:
                gap = f"{float(self.detail['gap_minutes']):.0f}m"
            return (
                f"{verb} kind={self.kind} room={self.room_name or '-'} "
                f"code={self.room_code or '-'} rate={rate} threshold={self.threshold:.2f} "
                f"gap={gap} reason={self.reason} at={stamp}"
            )
        amount = f"{self.amount:.2f}" if self.amount is not None else "-"
        return (
            f"{verb} kind={self.kind} room={self.room_name or '-'} "
            f"code={self.room_code or '-'} amount={amount} threshold={self.threshold:.2f} "
            f"reason={self.reason} at={stamp}"
        )

    def message(self) -> str:
        """给邮件 / 控制台看的中文文案。"""
        name = self.room_name or self.room_code or "房间"
        if self.kind == KIND_SPIKE:
            rate = f"{self.amount:.2f}" if self.amount is not None else "-"
            gap = float((self.detail or {}).get("gap_minutes") or 60)
            return (
                f"【德智用电】{name} 短时用电异常：最近约 {gap:.0f} 分钟 "
                f"{rate} 元/小时，超过阈值 {self.threshold:.2f} 元/小时"
            )
        amount = f"{self.amount:.2f}" if self.amount is not None else "-"
        if self.kind == KIND_REPEAT:
            return (
                f"【德智用电】{name} 余额 {amount} 元，已低于 "
                f"{self.threshold:.2f} 元，请尽快充值"
            )
        return f"【德智用电】{name} 余额 {amount} 元，已低于阈值 {self.threshold:.2f} 元"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "kind": self.kind,
            "email": self.email,
            "amount": str(self.amount) if self.amount is not None else None,
            "threshold": self.threshold,
            "room_code": self.room_code,
            "room_name": self.room_name,
            "at": self.at.isoformat(timespec="seconds") if self.at else None,
            "alert_id": self.alert_id,
            "detail": self.detail or {},
        }


class AlertPolicy:
    """把「读数」翻译成「要不要告警」，并把状态持久化到 alerts 表。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        store: ReadingStore,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        section = (cfg or {}).get("alert", {}) if isinstance(cfg, dict) else {}
        self.cfg = section
        self.store = store
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.threshold = float(section.get("threshold", 10.0))
        self.mail_threshold = float(section.get("mail_threshold", 5.0))
        self.quiet = parse_quiet_hours(str(section.get("quiet_hours", "") or ""))
        self.defer_in_quiet = bool(section.get("defer_in_quiet", True))
        self.min_interval_hours = float(section.get("min_interval_hours", 6) or 0)
        repeat = section.get("repeat", {}) or {}
        self.repeat_enabled = bool(repeat.get("enabled", False))
        self.repeat_threshold = float(repeat.get("threshold", 3.0))
        self.repeat_interval = float(repeat.get("interval_minutes", 30) or 0)
        self.repeat_ignore_quiet = bool(repeat.get("ignore_quiet_hours", True))
        spike = section.get("spike", {}) or {}
        self.spike_enabled = bool(spike.get("enabled", False))
        self.spike_threshold = float(spike.get("threshold", 4.0))
        self.spike_cooldown = float(spike.get("cooldown_hours", 2) or 0)
        self.spike_ignore_quiet = bool(spike.get("ignore_quiet_hours", True))

    # ------------------------------------------------------------- 时间判定
    def in_quiet_hours(self, moment: datetime) -> bool:
        if self.quiet is None:
            return False
        start, end = self.quiet
        now = moment.timetz().replace(tzinfo=None)
        if start == end:
            return False
        if start < end:
            return start <= now < end
        # 跨零点，如 23:00-07:00
        return now >= start or now < end

    # --------------------------------------------------------------- 主流程
    def process(self, reading: BalanceReading) -> list[AlertDecision]:
        """处理一条读数：先结算静默期挂起项，再判断本次余额是否需要告警。"""
        at = reading.fetched_at or self._clock()
        room = reading.room
        room_code = (room.room_code if room else "") or ""
        room_name = (room.name if room else "") or ""
        decisions: list[AlertDecision] = []

        # ≤3 元时由高频提醒接管，原两级挂起项直接作废，避免补发旧提醒
        if self._repeat_active(reading.amount):
            self._supersede_pending(room_code)
            decisions.append(self._evaluate_repeat(reading, at, room_code, room_name))
            return decisions

        flushed = self._flush_pending(reading, at, room_code, room_name)
        if flushed is not None:
            decisions.append(flushed)
        decisions.append(self._evaluate_balance(reading, at, room_code, room_name))
        return decisions

    # --------------------------------------------------------- 低余额高频提醒
    def _repeat_active(self, amount) -> bool:
        if not self.repeat_enabled or amount is None:
            return False
        try:
            return amount <= Decimal(str(self.repeat_threshold))
        except (InvalidOperation, ValueError):
            return False

    def _supersede_pending(self, room_code: str) -> None:
        """高频提醒接管后，原两级的静默挂起项不再补发。"""
        if not room_code:
            return
        for kind in KIND_ORDER:
            row = self.store.pending_alert(room_code, kind)
            if row:
                self.store.cancel_alert(
                    int(row["id"]), reason="superseded_by_repeat"
                )

    def _evaluate_repeat(
        self,
        reading: BalanceReading,
        at: datetime,
        room_code: str,
        room_name: str,
    ) -> AlertDecision:
        amount = reading.amount
        base = dict(
            threshold=self.repeat_threshold,
            room_code=room_code,
            room_name=room_name,
            at=at,
            kind=KIND_REPEAT,
        )
        if amount is None:
            return AlertDecision(status="ok", reason="no_amount", amount=None, **base)
        if not room_code:
            return AlertDecision(status="ok", reason="no_room", amount=amount, **base)

        if not self.repeat_ignore_quiet and self.in_quiet_hours(at):
            return AlertDecision(status="suppressed", reason="quiet_hours",
                                 amount=amount, **base)

        # 只看时间间隔：金额变化不重置，也不受 min_interval_hours 约束
        last = self.store.last_sent_alert(room_code, KIND_REPEAT)
        if last and self.repeat_interval > 0:
            sent_at = _parse_dt(last.get("sent_at")) or _parse_dt(last.get("created_at"))
            if sent_at is not None and at - sent_at < timedelta(minutes=self.repeat_interval):
                return AlertDecision(status="suppressed", reason="repeat_interval",
                                     amount=amount, **base)

        detail = {"interval_minutes": self.repeat_interval}
        alert_id = self.store.add_alert(
            room_code, amount, status="sent", reason="repeat_low",
            kind=KIND_REPEAT, detail=detail, created_at=at, sent_at=at,
        )
        return AlertDecision(
            status="sent", reason="repeat_low", amount=amount, email=True,
            alert_id=alert_id, detail=detail, **base,
        )

    # ----------------------------------------------------------- 静默期结算
    def _flush_pending(
        self,
        reading: BalanceReading,
        at: datetime,
        room_code: str,
        room_name: str,
    ) -> AlertDecision | None:
        if not room_code:
            return None
        pending = [
            row for kind in KIND_ORDER
            if (row := self.store.pending_alert(room_code, kind))
        ]
        if not pending:
            return None
        if self.in_quiet_hours(at):
            return None  # 仍在静默期，继续挂着
        amount = reading.amount
        if amount is None:
            return None  # 读不到余额就先不动，等下一次

        chosen: tuple[str, dict[str, Any]] | None = None
        for kind in KIND_ORDER:
            row = next((r for r in pending if (r.get("kind") or KIND_LOW) == kind), None)
            if row is None:
                continue
            limit = self.mail_threshold if kind == KIND_CRITICAL else self.threshold
            if amount <= Decimal(str(limit)):
                chosen = (kind, row)
                break

        base = dict(room_code=room_code, room_name=room_name, at=at)
        if chosen is None:
            for row in pending:
                self.store.cancel_alert(int(row["id"]), reason="recharged")
            log.info("静默期告警已撤销（余额已恢复）：%s", room_code)
            return AlertDecision(status="cancelled", reason="recharged", amount=amount,
                                 kind=KIND_LOW, **base)

        kind, row = chosen
        for other in pending:
            if other["id"] != row["id"]:
                self.store.cancel_alert(int(other["id"]), reason="superseded")
        limit = self.mail_threshold if kind == KIND_CRITICAL else self.threshold
        self.store.mark_alert_sent(int(row["id"]), sent_at=at, amount=amount)
        return AlertDecision(
            status="sent", reason="deferred_flushed", amount=amount,
            threshold=limit, kind=kind, email=(kind == KIND_CRITICAL),
            alert_id=int(row["id"]), **base,
        )

    # --------------------------------------------------------------- 余额判定
    def _evaluate_balance(
        self,
        reading: BalanceReading,
        at: datetime,
        room_code: str,
        room_name: str,
    ) -> AlertDecision:
        amount = reading.amount
        base = dict(threshold=self.threshold, room_code=room_code,
                    room_name=room_name, at=at)

        if amount is None:
            return AlertDecision(status="ok", reason="no_amount", amount=None, **base)
        if not room_code:
            return AlertDecision(status="ok", reason="no_room", amount=amount, **base)

        if amount <= Decimal(str(self.mail_threshold)):
            kind, limit, reason = KIND_CRITICAL, self.mail_threshold, "below_mail_threshold"
        elif amount <= Decimal(str(self.threshold)):
            kind, limit, reason = KIND_LOW, self.threshold, "below_threshold"
        else:
            return AlertDecision(status="ok", reason="above_threshold",
                                 amount=amount, **base)

        base["threshold"] = limit
        # 去重：同一级别、同一金额只记一次，跨进程重启依然生效
        last = self.store.last_sent_alert(room_code, kind)
        if last and self._same_amount(last.get("amount"), amount):
            return AlertDecision(status="suppressed", reason="same_amount",
                                 amount=amount, kind=kind, **base)

        # 最小间隔：金额变了也不许刷屏（按级别独立计算）
        if last and self.min_interval_hours > 0:
            sent_at = _parse_dt(last.get("sent_at")) or _parse_dt(last.get("created_at"))
            if sent_at is not None and at - sent_at < timedelta(hours=self.min_interval_hours):
                return AlertDecision(status="suppressed", reason="min_interval",
                                     amount=amount, kind=kind, **base)

        # 静默时段：挂起或直接丢弃
        if self.in_quiet_hours(at):
            if not self.defer_in_quiet:
                return AlertDecision(status="suppressed", reason="quiet_hours",
                                     amount=amount, kind=kind, **base)
            existing = self.store.pending_alert(room_code, kind)
            if existing and self._same_amount(existing.get("amount"), amount):
                return AlertDecision(status="deferred", reason="quiet_hours", amount=amount,
                                     kind=kind, alert_id=int(existing["id"]), **base)
            if existing:
                self.store.cancel_alert(int(existing["id"]), reason="superseded")
            alert_id = self.store.add_alert(
                room_code, amount, status="deferred", reason="quiet_hours",
                kind=kind, created_at=at,
            )
            return AlertDecision(status="deferred", reason="quiet_hours", amount=amount,
                                 kind=kind, alert_id=alert_id, **base)

        alert_id = self.store.add_alert(
            room_code, amount, status="sent", reason=reason,
            kind=kind, created_at=at, sent_at=at,
        )
        return AlertDecision(status="sent", reason=reason, amount=amount,
                             kind=kind, email=(kind == KIND_CRITICAL),
                             alert_id=alert_id, **base)

    # ------------------------------------------------------------- 短时高耗
    def check_spike(self, reading: BalanceReading, rate) -> AlertDecision | None:
        """最近窗口的费用速率超过阈值时告警。rate 为 stats.HourlyRate。"""
        if not self.spike_enabled or rate is None:
            return None
        at = reading.fetched_at or self._clock()
        room = reading.room
        room_code = (room.room_code if room else "") or ""
        room_name = (room.name if room else "") or ""
        base = dict(threshold=self.spike_threshold, room_code=room_code,
                    room_name=room_name, at=at, kind=KIND_SPIKE,
                    detail=rate.as_dict())
        if not room_code or not getattr(rate, "usable", False):
            return None
        if rate.rate is None or rate.rate <= Decimal(str(self.spike_threshold)):
            return None
        if self.in_quiet_hours(at) and not self.spike_ignore_quiet:
            return AlertDecision(status="suppressed", reason="quiet_hours",
                                 amount=rate.rate, **base)

        last = self.store.last_sent_alert(room_code, KIND_SPIKE)
        if last and self.spike_cooldown > 0:
            sent_at = _parse_dt(last.get("sent_at")) or _parse_dt(last.get("created_at"))
            if sent_at is not None and at - sent_at < timedelta(hours=self.spike_cooldown):
                return AlertDecision(status="suppressed", reason="cooldown",
                                     amount=rate.rate, **base)

        alert_id = self.store.add_alert(
            room_code, rate.rate, status="sent", reason="hourly_spike",
            kind=KIND_SPIKE, detail=rate.as_dict(), created_at=at, sent_at=at,
        )
        return AlertDecision(status="sent", reason="hourly_spike", amount=rate.rate,
                             email=True, alert_id=alert_id, **base)

    @staticmethod
    def _same_amount(left: Any, right: Any) -> bool:
        a, b = _to_decimal(left), _to_decimal(right)
        return a is not None and b is not None and a == b
