"""告警策略：余额阈值（两级）+ 短时高耗 + 静默顺延。

判定分两条独立链路：

**余额**（`process`）
    * 预警线 `alert.threshold`（默认 10 元）→ 写 ALERT，仅日志；
    * 告警线 `alert.mail_threshold`（默认 5 元）→ 写 ALERT + 发邮件；
    * 告警记账与外部投递分开；同档余额未变化时跳过重复邮件。

**低余额高频提醒**（`process` 内前置分支）
    * 余额 ≤ `alert.repeat.threshold`（默认 3 元）时接管余额判定；
    * 同档金额变化后才再发邮件，不设最小间隔；
    * 默认**突破静默**，余额回升到阈值以上后恢复原两级；
    * 接管期间不再单独触发 10 元 / 5 元档，避免同一读数连发多封。

**短时高耗**（`check_spike`）
    * 最近窗口（默认 1 小时）费用速率 > `alert.spike.threshold`（默认 4 元/小时）；
    * 默认**不受静默限制**——高耗可能是电器异常，属于安全告警；
    * **无冷却**，每次判定超阈值都发。

本模块只产出决策，不直接发邮件。日志行由 :meth:`AlertDecision.line` 生成，
CLI 负责输出与投递（邮件在 `dezhi/notify.py`）。

静默时段（`alert.quiet_hours`）属于**时间窗口策略**，不是发送速率 / 数量上限，
本次改动完整保留：命中静默期仍按 `defer_in_quiet` 挂起或丢弃。

状态含义：

==========  ==========================================================
status      含义
==========  ==========================================================
ok          余额正常或未取到金额，无需告警
sent        已触发（含静默期补记），渠道结果见 alert_delivery，输出 ``ALERT``
deferred    静默期命中，已挂起，输出一行 ``DEFER``
cancelled   挂起后余额恢复，撤销，不输出 ALERT
suppressed  静默时段或四级模式的 1–2 级重复提醒未到期
==========  ==========================================================
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time as dtime
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from .models import rate_text, BalanceReading, currency_amount, money_text
from .summary import business_time
from .store import ReadingStore
from . import levels as levels_mod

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
    level: int | None = None          # 四级预警等级（1–4），旧的两级告警为 None

    @property
    def notify(self) -> bool:
        """是否需要立即输出 ALERT 并投递。"""
        return self.status == "sent"

    def line(self) -> str:
        """结构化日志行，字段顺序固定，便于 grep / 验收脚本解析。"""
        verb = _VERBS.get(self.status, "SKIP")
        stamp = self.at.isoformat(timespec="seconds") if self.at else "-"
        level_part = f" level={self.level}" if self.level is not None else ""
        if self.kind == KIND_SPIKE:
            rate = rate_text(self.amount, (self.detail or {}).get("exact_rate"), self.threshold)
            gap = "-"
            if self.detail and self.detail.get("gap_minutes") is not None:
                gap = f"{float(self.detail['gap_minutes']):.0f}m"
            return (
                f"{verb} kind={self.kind} room={self.room_name or '-'} "
                f"code={self.room_code or '-'} rate={rate} threshold={self.threshold:.2f} "
                f"gap={gap} reason={self.reason} at={stamp}"
            )
        amount = money_text(self.amount) if self.amount is not None else "-"
        return (
            f"{verb} kind={self.kind}{level_part} room={self.room_name or '-'} "
            f"code={self.room_code or '-'} amount={amount} threshold={self.threshold:.2f} "
            f"reason={self.reason} at={stamp}"
        )

    def message(self) -> str:
        """给邮件 / 控制台看的中文文案。"""
        name = self.room_name or self.room_code or "房间"
        if self.kind == KIND_SPIKE:
            rate = rate_text(self.amount, (self.detail or {}).get("exact_rate"), self.threshold)
            gap = float((self.detail or {}).get("gap_minutes") or 60)
            return (
                f"【德智用电】{name} 短时用电异常：最近约 {gap:.0f} 分钟 "
                f"{rate} 元/小时，超过阈值 {self.threshold:.2f} 元/小时"
            )
        amount = money_text(self.amount) if self.amount is not None else "-"
        if self.kind == levels_mod.KIND_RECOVERED:
            return f"【德智用电】{name} 电费已充值，余额恢复至 {amount} 元"
        if self.level:
            spec = levels_mod.LEVEL_BY_NUMBER.get(int(self.level))
            title = spec.title if spec else f"电费余额预警（{self.level} 级）"
            return f"【德智用电】{name} {title}：当前余额 {amount} 元"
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
            "level": self.level,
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
        self.settings = cfg
        self.cfg = section
        self.store = store
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.threshold = float(section.get("threshold", 10.0))
        self.mail_threshold = float(section.get("mail_threshold", 5.0))
        self.quiet = parse_quiet_hours(str(section.get("quiet_hours", "") or ""))
        self.defer_in_quiet = bool(section.get("defer_in_quiet", True))
        # 传统模式不再读取 min_interval_hours、
        # repeat.interval_minutes、spike.cooldown_hours —— 配置里即使还留着这些键
        # 也会被忽略，不会再拦截任何一次发送。
        repeat = section.get("repeat", {}) or {}
        self.repeat_enabled = bool(repeat.get("enabled", False))
        self.repeat_threshold = float(repeat.get("threshold", 3.0))
        self.repeat_ignore_quiet = bool(repeat.get("ignore_quiet_hours", True))
        spike = section.get("spike", {}) or {}
        self.spike_enabled = bool(spike.get("enabled", False))
        self.spike_threshold = float(spike.get("threshold", 4.0))
        self.spike_ignore_quiet = bool(spike.get("ignore_quiet_hours", True))
        # 四级预警配置（关系非法时直接抛 ConfigError，启动即失败，不带病运行）
        self.levels = levels_mod.load_level_config(section)

    # ------------------------------------------------------------- 时间判定
    def in_quiet_hours(self, moment: datetime) -> bool:
        if self.quiet is None:
            return False
        start, end = self.quiet
        now = business_time(self.settings, moment).timetz().replace(tzinfo=None)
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

        # 四级预警开启时接管余额链路；旧的 10/5/3 元三级逻辑保留在 else 分支，
        # 老配置（没有 alert.levels 段）行为完全不变。
        if reading.amount is not None and currency_amount(reading.amount, reading.unit, reading.status) is None:
            return [AlertDecision(status="ok", reason="invalid_reading")]
        if self.levels.enabled:
            self._supersede_pending(room_code, reason="policy_changed")
            return self._process_levels(reading, at, room_code, room_name)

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

    def _supersede_pending(self, room_code: str, reason="superseded_by_repeat") -> None:
        """高频提醒接管后，原两级的静默挂起项不再补发。"""
        if not room_code:
            return
        for kind in KIND_ORDER:
            row = self.store.pending_alert(room_code, kind)
            if row:
                self.store.cancel_alert(
                    int(row["id"]), reason=reason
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

        # 命中照常记账，邮件是否重复由写入告警时的事务判定。
        detail = {"unlimited": True}
        alert_id = self.store.add_alert(
            room_code, amount, status="sent", reason="repeat_low",
            kind=KIND_REPEAT, detail=detail, created_at=at, sent_at=at,
        )
        return AlertDecision(
            status="sent", reason="repeat_low", amount=amount,
            email=self.store.delivery_states(alert_id)["email"] == "pending",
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
            for row in pending:
                limit = self.mail_threshold if row["kind"] == KIND_CRITICAL else self.threshold
                if reading.amount is not None and reading.amount > Decimal(str(limit)):
                    self.store.cancel_alert(row["id"], reason="recharged")
            return None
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
            threshold=limit, kind=kind,
            email=kind == KIND_CRITICAL and self.store.delivery_states(row["id"])["email"] == "pending",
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
                             kind=kind, email=(kind == KIND_CRITICAL and
                                               self.store.delivery_states(alert_id)["email"] == "pending"),
                             alert_id=alert_id, **base)

    # ------------------------------------------------------------- 四级预警
    def _process_levels(
        self,
        reading: BalanceReading,
        at: datetime,
        room_code: str,
        room_name: str,
    ) -> list[AlertDecision]:
        """四级余额预警：仅连续 1–2 级限制各自的重复频率，恢复单独通知。

        状态机（``last`` = 该房间已通知等级，None 表示从未通知，0 表示已发过恢复）：

        ==============  ==================  ================================
        当前 vs last    动作                原因
        ==============  ==================  ================================
        无命中 / last 空  ok                  从未告警，或已恢复正常
        无命中 / last>0  holding_level       回升但未到恢复线，保持原等级
        无命中 / 到恢复线 sent(recovered)     充值确认，重置状态
        连续 1–2 级未到期 suppressed          仅限制各档同级提醒
        其他命中         sent(level_N)       首次、升级及 3–4 级不等待
        ==============  ==================  ================================

        沿用持久化的等级和时间，旧的 ``repeat_interval_minutes``
        不参与判定。抑制读数不刷新上次触发时间。
        """
        conf = self.levels
        amount = reading.amount
        base = dict(room_code=room_code, room_name=room_name, at=at)

        if amount is None:
            return [AlertDecision(status="ok", reason="no_amount", amount=None, **base)]
        if not room_code:
            return [AlertDecision(status="ok", reason="no_room", amount=amount, **base)]

        hit = conf.hit(amount)
        last = levels_mod.notified_level(self.store, room_code)

        if hit is None:
            if amount >= conf.recovery_threshold:
                # 普通成员的下一轮独立于恢复邮件开关、静默时段和管理员邮件回执。
                self.store.recover_balance_members(room_code, at)
            return [self._evaluate_recovery(amount, last, at, room_code, room_name)]

        threshold = conf.threshold_of(hit.level)
        level_base = dict(
            amount=amount, kind=hit.kind, level=hit.level, threshold=float(threshold), **base
        )

        if self.in_quiet_hours(at) and not conf.ignore_quiet_hours:
            return [AlertDecision(status="suppressed", reason="quiet_hours", **level_base)]

        if last is not None and last > 0 and hit.level > last:
            reason = "level_upgrade"
        elif last is not None and last > 0 and hit.level == last:
            reason = "level_repeat"
        elif last is not None and last > 0:
            reason = "level_downgrade"
        else:
            reason = f"level_{hit.level}"
        return [self._send_level(
            amount, hit, threshold, at, room_code, room_name, reason=reason, previous=last,
        )]

    def _send_level(
        self,
        amount,
        hit: levels_mod.LevelSpec,
        threshold,
        at: datetime,
        room_code: str,
        room_name: str,
        *,
        reason: str,
        previous: int | None,
    ) -> AlertDecision:
        detail = {
            "level": hit.level,
            "level_key": hit.key,
            "level_name": hit.name,
            "threshold": str(threshold),
            "previous_level": previous,
            "escalated": bool(previous and previous > 0 and hit.level > previous),
        }
        alert_id = self.store.add_alert(
            room_code, amount, status="sent", reason=reason,
            kind=hit.kind, detail=detail, created_at=at, sent_at=at,
            level_state=(levels_mod.LEVEL_STATE_KEY.format(room=room_code), hit.level),
            same_level_interval_minutes=self.levels.repeat_interval_of(hit.level),
        )
        if alert_id is None:
            return AlertDecision(
                status="suppressed", reason=f"{hit.key}_repeat_interval", amount=amount, threshold=float(threshold),
                room_code=room_code, room_name=room_name, at=at, kind=hit.kind, level=hit.level,
            )
        return AlertDecision(
            status="sent", reason=reason, amount=amount, threshold=float(threshold),
            room_code=room_code, room_name=room_name, at=at, alert_id=alert_id,
            kind=hit.kind, email=self.store.delivery_states(alert_id)["email"] == "pending",
            detail=detail, level=hit.level,
        )

    def _evaluate_recovery(
        self,
        amount,
        last: int | None,
        at: datetime,
        room_code: str,
        room_name: str,
    ) -> AlertDecision:
        """余额回到 1 级阈值以上后的收尾：确认充值 / 保持状态 / 静默重置。"""
        conf = self.levels
        base = dict(room_code=room_code, room_name=room_name, at=at, amount=amount)

        if last is None or last == 0:
            return AlertDecision(status="ok", reason="above_threshold", **base)

        # 回升但没到恢复线（如 0.8 → 1.5）：保持原等级，既不降级也不重发
        if amount < conf.recovery_threshold:
            return AlertDecision(
                status="ok", reason="holding_level",
                kind=levels_mod.kind_for(last), level=last,
                threshold=float(conf.threshold_of(last)), **base,
            )

        if self.in_quiet_hours(at) and not conf.ignore_quiet_hours:
            return AlertDecision(status="suppressed", reason="quiet_hours", **base)

        detail = {
            "previous_level": last,
            "recovery_threshold": str(conf.recovery_threshold),
        }
        if not conf.recovery_enabled:
            # 关掉恢复通知也要重置状态，否则充值后永久哑火
            levels_mod.set_notified_level(self.store, room_code, 0, now=at)
            return AlertDecision(status="ok", reason="recovered_silent", detail=detail, **base)

        alert_id = self.store.add_alert(
            room_code, amount, status="sent", reason="recharged",
            kind=levels_mod.KIND_RECOVERED, detail=detail, created_at=at, sent_at=at,
            level_state=(levels_mod.LEVEL_STATE_KEY.format(room=room_code), 0),
        )
        return AlertDecision(
            status="sent", reason="recharged", threshold=float(conf.recovery_threshold),
            room_code=room_code, room_name=room_name, at=at, alert_id=alert_id,
            kind=levels_mod.KIND_RECOVERED, email=True, detail=detail, level=0,
        )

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
        threshold = Decimal(str(self.spike_threshold))
        if rate.rate is None or not getattr(rate, "new_charge", True):
            return None
        if getattr(rate, "hourly_meter", False):
            if rate.exact_rate <= threshold:
                return None
        elif getattr(rate, "exact_rate", None) is not None:
            seconds = int((rate.at - rate.prev_at).total_seconds())
            if rate.delta * 3600 <= threshold * seconds:
                return None
        elif rate.rate <= threshold:
            return None
        if self.in_quiet_hours(at) and not self.spike_ignore_quiet:
            return AlertDecision(status="suppressed", reason="quiet_hours",
                                 amount=rate.rate, **base)

        # 无冷却：每次超阈值都发，不再查询上次发送时间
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
