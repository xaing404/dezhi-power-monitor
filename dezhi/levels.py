"""四级余额预警：阈值定义、等级判定与通知状态机。

等级表（余额从高到低，命中即止）：

    ====  ==========  =========  ==========================================
    等级  名称        触发条件    通知标题
    ====  ==========  =========  ==========================================
    1     低余额提醒  ≤ 3.00 元  电费余额偏低提醒
    2     紧急提醒    ≤ 1.00 元  电费余额紧急预警
    3     即将断电    ≤ 0.30 元  电费即将耗尽，请立即充值
    4     余额耗尽    ≤ 0.00 元  电费余额已耗尽
    ====  ==========  =========  ==========================================

状态机规则：

1. 一次读数只命中**最高**等级：阈值从低到高扫描，第一个满足即返回；
2. 同档余额不变时不重复发邮件。连续命中 1 级或 2 级还受间隔限制（默认 6 小时、1 小时）；
   首次进档及 3–4 级金额变化不等待。
   已通知等级与最近触发时间仍落 ``meta`` 表，供冷却与恢复判定；
3. 余额从正常直接跌到 0.30 以下时，命中的就是 3/4 级，不会补发 1、2 级；
4. 等级升高（余额继续下降）立即发送升级通知；
5. 余额回到 ``recovery_threshold`` 以上才发恢复通知，并重置状态；
6. 余额离开预警区但未到恢复线时保留原等级；回到预警区按当前等级判定；
7. 静默时段默认不拦截（停电风险优先），可用 ``ignore_quiet_hours=false`` 改回拦截。

本模块只做「算等级 + 读写状态」，发不发邮件由 :class:`dezhi.alert.AlertPolicy` 决定。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any

from .errors import ConfigError
from .store import ReadingStore

KIND_PREFIX = "balance_level_"
KIND_RECOVERED = "balance_recovered"

LEVEL_STATE_KEY = "alert:level:{room}"


@dataclass(frozen=True)
class LevelSpec:
    """一个预警等级的静态定义（文案与配色都集中在这里，模板不再散落字符串）。"""

    level: int
    key: str
    name: str          # 等级名，如「低余额提醒」
    title: str         # 邮件标题主体
    advice: str        # 邮件底部提醒
    color: str         # 主色
    background: str    # 浅色底

    @property
    def kind(self) -> str:
        return kind_for(self.level)


LEVEL_SPECS: tuple[LevelSpec, ...] = (
    LevelSpec(
        level=1,
        key="low",
        name="低余额提醒",
        title="电费余额偏低提醒",
        advice="当前电费余额较低，请及时充值，避免影响正常用电。",
        color="#d97706",
        background="#fffbeb",
    ),
    LevelSpec(
        level=2,
        key="urgent",
        name="紧急提醒",
        title="电费余额紧急预警",
        advice="当前电费余额已经不足，请尽快完成充值。",
        color="#ea580c",
        background="#fff7ed",
    ),
    LevelSpec(
        level=3,
        key="blackout",
        name="即将断电",
        title="电费即将耗尽，请立即充值",
        advice="当前电费余额即将耗尽，请立即充值，以免影响正常用电。",
        color="#dc2626",
        background="#fef2f2",
    ),
    LevelSpec(
        level=4,
        key="exhausted",
        name="余额耗尽",
        title="电费余额已耗尽",
        advice="当前电费余额已耗尽，请立即处理电费充值。",
        color="#991b1b",
        background="#fef2f2",
    ),
)

LEVEL_BY_NUMBER: dict[int, LevelSpec] = {spec.level: spec for spec in LEVEL_SPECS}


def kind_for(level: int) -> str:
    return f"{KIND_PREFIX}{int(level)}"


def level_of_kind(kind: str | None) -> int | None:
    """``balance_level_3`` -> 3；其它 kind 返回 None。"""
    text = str(kind or "")
    if not text.startswith(KIND_PREFIX):
        return None
    try:
        level = int(text[len(KIND_PREFIX):])
    except ValueError:
        return None
    return level if level in LEVEL_BY_NUMBER else None


def is_level_kind(kind: str | None) -> bool:
    return level_of_kind(kind) is not None


def _decimal(value: Any, *, field: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ConfigError(f"alert.levels.{field} 不是合法数字：{value!r}") from exc


@dataclass(frozen=True)
class LevelConfig:
    """校验后的四级配置。"""

    enabled: bool = False
    ignore_quiet_hours: bool = True
    recovery_enabled: bool = True
    recovery_threshold: Decimal = Decimal("5.00")
    stale_after_minutes: float = 180.0
    thresholds: tuple[Decimal, Decimal, Decimal, Decimal] = (
        Decimal("3.00"), Decimal("1.00"), Decimal("0.30"), Decimal("0.00"),
    )
    low_repeat_interval_minutes: float = 360.0
    urgent_repeat_interval_minutes: float = 60.0

    def repeat_interval_of(self, level: int) -> float:
        if level == 1:
            return self.low_repeat_interval_minutes
        if level == 2:
            return self.urgent_repeat_interval_minutes
        return 0.0

    def threshold_of(self, level: int) -> Decimal:
        return self.thresholds[int(level) - 1]

    def hit(self, amount: Decimal | None) -> LevelSpec | None:
        """返回命中的最高等级；余额高于 1 级阈值返回 None。

        从 4 级（最低余额）往上扫，第一个 ``amount <= threshold`` 即命中，
        所以 0.20 元只会得到 3 级，不会同时得到 1、2 级。
        """
        if amount is None:
            return None
        for spec in reversed(LEVEL_SPECS):
            if amount <= self.threshold_of(spec.level):
                return spec
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "ignore_quiet_hours": self.ignore_quiet_hours,
            "recovery_enabled": self.recovery_enabled,
            "recovery_threshold": str(self.recovery_threshold),
            "stale_after_minutes": self.stale_after_minutes,
            "low_repeat_interval_minutes": self.low_repeat_interval_minutes,
            "urgent_repeat_interval_minutes": self.urgent_repeat_interval_minutes,
            "low": str(self.thresholds[0]),
            "urgent": str(self.thresholds[1]),
            "blackout": str(self.thresholds[2]),
            "exhausted": str(self.thresholds[3]),
        }


def load_level_config(alert_cfg: dict[str, Any] | None) -> LevelConfig:
    """从 ``alert.levels`` 读取并校验；关系不合法直接抛 :class:`ConfigError`。

    校验项：
        * ``0 ≤ exhausted < blackout < urgent < low``（严格递增，否则等级会重叠）；
        * ``recovery_threshold ≥ low``（低于 1 级阈值会让恢复与预警互相打架）；
        * ``stale_after_minutes > 0``。两个独立重复间隔均为非负有限数；0 表示每次都发。

    1 级和 2 级各用独立重复间隔；旧的 ``repeat_interval_minutes`` 不再读取、
    不再校验，配置里残留该键会被静默忽略（不会抛 ConfigError）。
    """
    section = ((alert_cfg or {}).get("levels") or {})
    if not isinstance(section, dict):
        raise ConfigError("alert.levels 必须是映射（key: value）")

    low = _decimal(section.get("low", 3.0), field="low")
    urgent = _decimal(section.get("urgent", 1.0), field="urgent")
    blackout = _decimal(section.get("blackout", 0.3), field="blackout")
    exhausted = _decimal(section.get("exhausted", 0.0), field="exhausted")

    if not (exhausted < blackout < urgent < low):
        raise ConfigError(
            "alert.levels 阈值必须满足 exhausted < blackout < urgent < low，"
            f"当前为 {exhausted} / {blackout} / {urgent} / {low}"
        )
    if exhausted < 0:
        raise ConfigError("alert.levels.exhausted 不能为负数（余额可能为负，但阈值下限是 0）")

    recovery = _decimal(section.get("recovery_threshold", max(low, Decimal("5.00"))),
                        field="recovery_threshold")
    if recovery < low:
        raise ConfigError(
            f"alert.levels.recovery_threshold={recovery} 不能低于 low={low}，"
            "否则会在预警阈值附近反复发送「恢复/预警」"
        )

    stale = float(section.get("stale_after_minutes", 180) or 180)
    if stale <= 0:
        raise ConfigError("alert.levels.stale_after_minutes 必须为正数")

    def load_interval(field: str, default: int) -> float:
        interval = float(_decimal(section.get(field, default), field=field))
        if not isfinite(interval) or interval < 0:
            raise ConfigError(f"alert.levels.{field} 必须是非负有限数")
        return interval

    return LevelConfig(
        low_repeat_interval_minutes=load_interval("low_repeat_interval_minutes", 360),
        urgent_repeat_interval_minutes=load_interval("urgent_repeat_interval_minutes", 60),
        enabled=bool(section.get("enabled", False)),
        ignore_quiet_hours=bool(section.get("ignore_quiet_hours", True)),
        recovery_enabled=bool(section.get("recovery_enabled", True)),
        recovery_threshold=recovery,
        stale_after_minutes=stale,
        thresholds=(low, urgent, blackout, exhausted),
    )


# --------------------------------------------------------------------- 状态
def _state_key(room_code: str) -> str:
    return LEVEL_STATE_KEY.format(room=room_code)


def notified_level(store: ReadingStore, room_code: str) -> int | None:
    """该房间最近一次已通知的等级；0 表示已发过恢复通知，None 表示从未通知。

    优先读 ``meta``（精确、不受告警清理影响），没有再回落到 ``alerts`` 表，
    这样从旧版本升级上来的库也能接上状态。
    """
    if not room_code:
        return None
    raw = store.meta_get(_state_key(room_code))
    if raw not in (None, ""):
        try:
            level = int(raw)
        except (TypeError, ValueError):
            level = 0
        return level if level >= 0 else None

    rows = store.alerts(room_code, limit=20)
    for row in rows:
        if row.get("status") != "sent":
            continue
        level = level_of_kind(row.get("kind"))
        if level is not None:
            return level
        if row.get("kind") == KIND_RECOVERED:
            return 0
    return None


def set_notified_level(
    store: ReadingStore, room_code: str, level: int, *, now: datetime | None = None
) -> None:
    if not room_code:
        return
    store.meta_set(_state_key(room_code), int(level), now=now)


def reset_notified_level(store: ReadingStore, room_code: str) -> None:
    """清空状态（维护/换房间时用）。"""
    if room_code:
        store.meta_set(_state_key(room_code), None)
