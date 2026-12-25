"""邮件收件人分组：管理员收全部，普通成员不收早晚报，保留每轮各档一次余额提醒。

分组是「谁收哪类邮件」的唯一判定点，收件人本身仍来自配置或环境变量：

* ``admin``  ：全部事件（余额告警、高耗、token 失效、晨报、日报、周报、月报）。
* ``member`` ：不收 ``morning`` / ``daily``，默认 ``weekly`` / ``monthly``，
  可用 ``events`` 改写；四级余额提醒独立按档去重。

配置写在 ``notify.email.groups``；运行时把某个地址分配到某组，落在
``notify.email.groups_file``（默认 ``.state/mail_groups.json``），可用
``python cli.py mail-groups assign <邮箱> member`` 修改。

兼容性：没有配置 ``groups`` 时，旧的 ``recipients`` 全部视为管理员，
行为与升级前完全一致；此时也不会去读分配文件。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError

log = logging.getLogger("dezhi.groups")

GROUP_ADMIN = "admin"
GROUP_MEMBER = "member"
GROUPS: tuple[str, ...] = (GROUP_ADMIN, GROUP_MEMBER)
GROUP_LABELS = {GROUP_ADMIN: "管理员", GROUP_MEMBER: "普通成员"}

EVENT_ALERT = "alert"        # 余额 / 高耗 / token 失效等即时告警
EVENT_MORNING = "morning"    # 09:30 晨报
EVENT_DAILY = "daily"        # 22:00 日报
EVENT_WEEKLY = "weekly"      # 周报
EVENT_MONTHLY = "monthly"    # 月报（预留：当前没有月报发送方）
EVENTS: tuple[str, ...] = (
    EVENT_ALERT, EVENT_MORNING, EVENT_DAILY, EVENT_WEEKLY, EVENT_MONTHLY,
)

ALL_EVENTS = "*"
DEFAULT_EVENT_SCOPES: dict[str, tuple[str, ...]] = {
    GROUP_ADMIN: (ALL_EVENTS,),
    GROUP_MEMBER: (EVENT_WEEKLY, EVENT_MONTHLY),
}
DEFAULT_GROUPS_FILE = ".state/mail_groups.json"


def normalize(address: Any) -> str:
    """地址规范化：去空白、转小写；空值返回空串。"""
    return str(address or "").strip().lower()


def _as_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str):
        return [x.strip() for x in value.replace(";", ",").split(",") if x.strip()]
    return []


def _section(cfg: dict[str, Any] | None) -> dict[str, Any]:
    return ((cfg or {}).get("notify") or {}).get("email") or {}


def _group_block(groups_cfg: dict[str, Any], group: str) -> dict[str, Any]:
    block = groups_cfg.get(group) if isinstance(groups_cfg, dict) else None
    return block if isinstance(block, dict) else {}


def _scopes_for(group: str, block: dict[str, Any]) -> tuple[str, ...]:
    if group == GROUP_ADMIN:
        # 管理员始终收全部：需求是「管理员收到全部信息」，不提供收窄开关。
        return DEFAULT_EVENT_SCOPES[GROUP_ADMIN]
    raw = [x.lower() for x in _as_list(block.get("events"))]
    if not raw:
        return DEFAULT_EVENT_SCOPES[group]
    # 早晚报仅管理员接收，包括旧配置显式订阅及通配订阅。
    selected = EVENTS if ALL_EVENTS in raw else raw
    return tuple(dict.fromkeys(
        x for x in selected if x in EVENTS and x not in (EVENT_MORNING, EVENT_DAILY)
    ))


def _read_store(path: Path) -> dict[str, list[str]]:
    """读分配文件。容忍旧格式（顶层直接是组名）与损坏文件。"""
    empty = {group: [] for group in GROUPS}
    if not path or not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("邮件分组文件无法解析，按空分配处理：%s", path.name)
        return empty
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, dict):
        groups = data if isinstance(data, dict) else {}
    result = {group: [] for group in GROUPS}
    for group in GROUPS:
        for address in _as_list(groups.get(group)):
            address = normalize(address)
            if address and address not in result[group]:
                result[group].append(address)
    return result


def _write_store(path: Path, groups: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "groups": {group: list(groups.get(group) or []) for group in GROUPS},
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class GroupRegistry:
    """收件人分组的只读视图 + 分配接口。"""

    events: dict[str, tuple[str, ...]]
    configured: dict[str, list[str]]
    assigned: dict[str, list[str]] = field(default_factory=dict)
    path: Path | None = None

    # ------------------------------------------------------------- 查询
    def scopes(self, group: str) -> tuple[str, ...]:
        return self.events.get(group, DEFAULT_EVENT_SCOPES.get(group, ()))

    def group_of(self, address: Any) -> str | None:
        target = normalize(address)
        if not target:
            return None
        for group in GROUPS:
            if target in self.assigned.get(group, []):
                return group
        for group in GROUPS:
            if target in self.configured.get(group, []):
                return group
        return None

    def members(self, group: str) -> list[str]:
        """配置顺序优先，显式分配到本组但配置里没有的地址追加在后。"""
        out: list[str] = []
        for address in self.configured.get(group, []):
            if address and address not in out and self.group_of(address) == group:
                out.append(address)
        for address in self.assigned.get(group, []):
            if address and address not in out:
                out.append(address)
        return out

    def recipients_for(self, event: str) -> list[str]:
        """某类邮件应投递的地址；保留管理员在前、成员在后的顺序。"""
        name = str(event or EVENT_ALERT).strip().lower()
        if name not in EVENTS:
            raise ConfigError(f"未知邮件类别 {event!r}，可选：{', '.join(EVENTS)}")
        out: list[str] = []
        for group in GROUPS:
            scopes = self.scopes(group)
            if ALL_EVENTS not in scopes and name not in scopes:
                continue
            for address in self.members(group):
                if address not in out:
                    out.append(address)
        return out

    def balance_alert_recipients(self) -> tuple[list[str], list[str]]:
        """四级余额提醒按角色投递。分配优先，同一地址只属一组。"""
        admin = [addr for addr in self.members(GROUP_ADMIN) if self.group_of(addr) == GROUP_ADMIN]
        member = [addr for addr in self.members(GROUP_MEMBER) if self.group_of(addr) == GROUP_MEMBER]
        return admin, member

    def all_recipients(self) -> list[str]:
        out: list[str] = []
        for group in GROUPS:
            for address in self.members(group):
                if address not in out:
                    out.append(address)
        return out

    # ------------------------------------------------------------- 分配
    def assign(self, address: Any, group: str) -> str | None:
        """把地址分到指定组，返回原组名（未分配时为 None）。不自动落盘。"""
        target = normalize(address)
        if not target or "@" not in target:
            raise ConfigError(f"邮箱地址无效：{address!r}")
        if group not in GROUPS:
            raise ConfigError(f"未知分组 {group!r}，可选：{', '.join(GROUPS)}")
        previous = self.group_of(target)
        for name in GROUPS:
            if target in self.assigned.get(name, []):
                self.assigned[name].remove(target)
        self.assigned.setdefault(group, []).append(target)
        return previous

    def unassign(self, address: Any) -> bool:
        """取消显式分配；返回是否真的删除了一条记录。不自动落盘。"""
        target = normalize(address)
        removed = False
        for name in GROUPS:
            entries = self.assigned.get(name, [])
            if target in entries:
                entries.remove(target)
                removed = True
        return removed

    def save(self) -> Path:
        if self.path is None:
            raise ConfigError("未配置 notify.email.groups_file，无法保存分组")
        _write_store(self.path, self.assigned)
        return self.path

    # ------------------------------------------------------------- 展示
    def summary(self) -> dict[str, Any]:
        return {
            "file": str(self.path) if self.path else None,
            "groups": {group: self.members(group) for group in GROUPS},
            "events": {group: list(self.scopes(group)) for group in GROUPS},
        }


def load_registry(
    cfg: dict[str, Any] | None,
    *,
    path: str | os.PathLike[str] | None = None,
) -> GroupRegistry:
    """按配置组装分组。未配置 ``groups`` 时退回「recipients 全是管理员」。"""
    section = _section(cfg)
    groups_cfg = section.get("groups") or {}
    if not isinstance(groups_cfg, dict):
        groups_cfg = {}

    configured: dict[str, list[str]] = {group: [] for group in GROUPS}
    for group in GROUPS:
        block = _group_block(groups_cfg, group)
        configured[group] = [normalize(x) for x in _as_list(block.get("recipients"))]
        configured[group] = [x for x in configured[group] if x]

    legacy = [normalize(x) for x in _as_list(section.get("recipients"))]
    if not configured[GROUP_ADMIN]:
        # 旧配置只有 recipients：全部视为管理员，保证升级后行为不变。
        configured[GROUP_ADMIN] = [x for x in legacy if x]

    events = {group: _scopes_for(group, _group_block(groups_cfg, group)) for group in GROUPS}

    store = Path(path) if path is not None else Path(
        str(section.get("groups_file") or DEFAULT_GROUPS_FILE)
    )
    # 只有显式启用分组（或调用方指定文件）才读分配记录，避免旧部署被遗留文件影响。
    assigned = _read_store(store) if (path is not None or groups_cfg) else {group: [] for group in GROUPS}
    return GroupRegistry(events=events, configured=configured, assigned=assigned, path=store)
