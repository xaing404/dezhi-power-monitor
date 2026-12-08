"""余额查询与字段解析。

现实约束：C 端接口路径要等抓包确认，且不同学校/不同版本的返回结构不一致。
因此解析器分三层：
    L1  显式路径（config.parse.amount_paths）——精确、可回归；
    L2  语义匹配（键名命中 balance/surplus/remain/余额 等）——容错；
    L3  数值启发（最大候选 + 单位/分角判断）——兜底，需人工确认。
命中哪一层都会写进 BalanceReading.source_path，方便一眼看出是否降级。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping

from .client import GatewayClient
from .errors import AuthError, CircuitOpenError, EndpointNotFound, ParseError
from .models import BalanceReading, Room

log = logging.getLogger("dezhi.balance")

AMOUNT_KEY = re.compile(
    r"(balance|surplus|remain|remaining|left|money|amount|fee|charge|余额|剩余)", re.I
)
EXCLUDE_KEY = re.compile(r"(total|history|sum|count|id|time|date|rate|price|unit|type)", re.I)
CENT_KEY = re.compile(r"(fen|cent|分)$", re.I)
STATUS_KEY = re.compile(r"(state|status|switch|relay|online)", re.I)

ID_KEYS = ("roomId", "id", "roomID", "room_id")
# 注意：页面上的「编码」是 communicationCode，不是 electricNumber
CODE_KEYS = ("communicationCode", "electricNumber", "electricityNumber", "roomCode", "code", "meterNo")
NAME_KEYS = ("deviceName", "roomName", "name", "roomNo", "nickName")
FULL_KEYS = ("address", "fullName", "pathName", "roomFullName", "allName")
TYPE_KEYS = ("roomType", "type")
DEVICE_KEYS = ("deviceId", "deviceID", "meterId")
LIST_KEYS = ("roomInfoList", "records", "list", "rows", "content", "items", "data", "result")


# --------------------------------------------------------------------- utils
def dig(obj: Any, dotted: str) -> Any:
    """按 a.b[0].c 取值，取不到返回 None。"""
    node = obj
    for part in re.split(r"\.(?![^\[]*\])", dotted):
        if not part:
            continue
        m = re.match(r"^([^\[]*)((?:\[\d+\])*)$", part)
        if not m:
            return None
        key, idx = m.group(1), m.group(2)
        if key:
            if not isinstance(node, Mapping) or key not in node:
                return None
            node = node[key]
        for i in re.findall(r"\[(\d+)\]", idx):
            if not isinstance(node, (list, tuple)):
                return None
            pos = int(i)
            if pos >= len(node):
                return None
            node = node[pos]
    return node


def to_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    if isinstance(value, str):
        cleaned = re.sub(r"[^\d.\-]", "", value.replace(",", ""))
        if cleaned in ("", "-", ".", "-."):
            return None
        try:
            return Decimal(cleaned)
        except InvalidOperation:
            return None
    return None


def first_present(mapping: Mapping[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return None


def find_list(data: Any, depth: int = 0) -> list[Any] | None:
    """在返回体里找第一条「看起来像房间列表」的数组。"""
    if isinstance(data, list):
        return data
    if depth > 4 or not isinstance(data, Mapping):
        return None
    for key in LIST_KEYS:
        value = data.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, Mapping):
            found = find_list(value, depth + 1)
            if found is not None:
                return found
    for value in data.values():
        if isinstance(value, Mapping):
            found = find_list(value, depth + 1)
            if found is not None:
                return found
    return None


# ------------------------------------------------------------------ service
class BalanceService:
    def __init__(self, client: GatewayClient, cfg: dict[str, Any]):
        self.client = client
        self.cfg = cfg
        self._resolved_endpoint: str | None = cfg["endpoints"].get("balance") or None

    # ------------------------------------------------------------- 房间列表
    def rooms(self) -> list[Room]:
        path = self.cfg["endpoints"]["room_list"]
        params: dict[str, Any] = {}
        if "web/" in path:  # B 端分页接口才需要分页参数
            params = {
                self.cfg["params"]["page_num"]: 1,
                self.cfg["params"]["page_size"]: self.cfg["params"].get("page_size_value", 50),
            }
        data = self.client.get(path, params=params or None)
        # C 端 overview 返回 {roomDetail: {...}, roomInfoList: [{id,address,roomType}]}
        # roomDetail 是当前选中房间的完整对象，字段最全，优先使用。
        items: list[Mapping[str, Any]] = []
        if isinstance(data, Mapping):
            detail = data.get("roomDetail")
            if isinstance(detail, Mapping):
                items.append(detail)
            extra = data.get("roomInfoList")
            if isinstance(extra, list):
                items.extend(x for x in extra if isinstance(x, Mapping))
        if not items:
            items = [x for x in (find_list(data) or []) if isinstance(x, Mapping)]

        rooms: list[Room] = []
        seen: set[str] = set()
        # roomDetail 不含 address，用 roomInfoList 的 address 回填
        addr_map: dict[str, str] = {}
        if isinstance(data, Mapping) and isinstance(data.get("roomInfoList"), list):
            for x in data["roomInfoList"]:
                if isinstance(x, Mapping) and x.get("id") and x.get("address"):
                    addr_map[str(x["id"])] = str(x["address"])

        for item in items:
            room_id = str(first_present(item, ID_KEYS) or "") or None
            if room_id and room_id in seen:
                continue
            if room_id:
                seen.add(room_id)
            rooms.append(
                Room(
                    room_id=room_id,
                    room_code=str(first_present(item, CODE_KEYS) or "") or None,
                    name=str(first_present(item, NAME_KEYS) or "") or None,
                    full_name=str(first_present(item, FULL_KEYS) or addr_map.get(room_id or "", "")) or None,
                    room_type=str(first_present(item, TYPE_KEYS) or "") or None,
                    device_id=str(first_present(item, DEVICE_KEYS) or "") or None,
                    enable_charge=item.get("enableCharge"),
                    raw=dict(item),
                )
            )
        return rooms

    def resolve(self, target: Room) -> Room | None:
        """用 roomCode / roomId / 名称，在房间列表里补全 roomId + roomType。"""
        try:
            rooms = self.rooms()
        except Exception as exc:  # noqa: BLE001
            log.debug("resolve failed: %s", exc)
            return None
        if not rooms:
            return None
        for room in rooms:
            if target.room_id and room.room_id == target.room_id:
                return room
        if target.room_code:
            for room in rooms:
                if room.room_code == target.room_code:
                    return room
                if room.raw.get("electricNumber") == target.room_code:
                    return room
        if target.name:
            for room in rooms:
                if room.name == target.name or (room.full_name and target.name in room.full_name):
                    return room
        return rooms[0]

    # ----------------------------------------------------------------- 余额
    def balance(self, room: Room | None = None, *, room_code: str | None = None,
                room_id: str | None = None, room_type: str | None = None) -> BalanceReading:
        target = room or Room(room_code=room_code, room_id=room_id, room_type=room_type)
        if not target.room_id or not target.room_type:
            resolved = self.resolve(target)
            if resolved is not None:
                target = resolved
        params = self._build_params(target)
        candidates = self._candidates()

        last_error: Exception | None = None
        for path in candidates:
            try:
                data = self.client.request("GET", path, params=params)
            except AuthError:
                raise  # 登录态问题，换端点没有意义
            except CircuitOpenError:
                raise  # 熔断中，换端点只会加重负担
            except EndpointNotFound as exc:
                last_error = exc
                log.debug("endpoint not mapped: %s", path)
                continue
            except Exception as exc:  # 业务错误也换下一个候选
                last_error = exc
                log.debug("candidate %s failed: %s", path, exc)
                continue

            reading = self.parse(data, target)
            reading.endpoint = path
            self._resolved_endpoint = path
            return reading

        raise ParseError(f"所有候选端点均失败，最后一个错误：{last_error}")

    def _candidates(self) -> list[str]:
        out: list[str] = []
        if self._resolved_endpoint:
            out.append(self._resolved_endpoint)   # 上次成功的优先，减少无效请求
        explicit = self.cfg["endpoints"].get("balance") or ""
        if explicit and explicit not in out:
            out.append(explicit)
        for path in self.cfg["endpoints"].get("balance_candidates", []):
            if path and path not in out:
                out.append(path)
        return out

    def _build_params(self, room: Room) -> dict[str, Any]:
        p = self.cfg["params"]
        params: dict[str, Any] = {}
        pairs = (
            (p.get("room_id"), room.room_id),
            (p.get("room_type"), room.room_type),
            (p.get("device_id"), room.device_id),
            (p.get("room_code"), room.room_code),
        )
        for key, value in pairs:
            if key and value:
                params[key] = value
        return params

    # ----------------------------------------------------------------- 解析
    def parse(self, data: Any, room: Room | None = None) -> BalanceReading:
        # L1 显式路径
        for path in self.cfg["parse"].get("amount_paths", []):
            value = dig(data, path)
            amount = to_decimal(value)
            if amount is not None:
                return self._make(amount, path, value, data, room)

        # L2/L3 语义 + 数值
        hits: list[tuple[float, str, Any, Decimal]] = []
        self._walk(data, "", hits, depth=0)
        if not hits:
            dump_path = self._dump_failed(data, "parse")
            hint = f"，原始响应已存 {dump_path}" if dump_path else ""
            raise ParseError(f"未能从返回体中定位余额字段：{str(data)[:300]}{hint}")

        hits.sort(key=lambda x: x[0], reverse=True)
        _, path, value, amount = hits[0]
        if CENT_KEY.search(path.split(".")[-1] or ""):
            amount = amount / Decimal(100)
        return self._make(amount, path, value, data, room)

    def _make(self, amount: Decimal, path: str, value: Any, data: Any,
              room: Room | None) -> BalanceReading:
        status = None
        for sp in self.cfg["parse"].get("status_paths", []):
            raw = dig(data, sp)
            if isinstance(raw, str) and raw:
                status = raw
                break
        if status is None:
            status = self._find_status(data)
        # 今日用电量随余额响应免费带回，用于「今日已花费」统计
        today_kwh = None
        for tp in self.cfg["parse"].get("today_kwh_paths", []):
            today_kwh = to_decimal(dig(data, tp))
            if today_kwh is not None:
                break
        return BalanceReading(
            amount=amount,
            unit=self.cfg["parse"].get("unit", "CNY"),
            room=room,
            status=status,
            source_path=path,
            raw_value=value,
            today_kwh=today_kwh,
            raw=data if isinstance(data, dict) else {"data": data},
        )

    def _dump_failed(self, data: Any, reason: str) -> str | None:
        """解析失败时把原始响应落盘，便于事后补规则；脱敏交给上层目录权限。"""
        try:
            target = Path(self.cfg["storage"].get("failed_dir", ".state/failed"))
            target.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = target / f"{stamp}-{reason}.json"
            text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
            path.write_text(text[:500_000], encoding="utf-8")
            log.warning("parse failed, raw saved to %s", path)
            return str(path)
        except (OSError, TypeError) as exc:
            log.debug("dump failed: %s", exc)
            return None

    def _find_status(self, node: Any, depth: int = 0) -> str | None:
        """在嵌套结构里找第一个像状态码的短字符串（NORMAL / 正常 / ONLINE…）。"""
        if depth > 3:
            return None
        if isinstance(node, Mapping):
            for key, value in node.items():
                if STATUS_KEY.search(str(key)) and isinstance(value, str) and 0 < len(value) < 24:
                    return value
                if isinstance(value, (Mapping, list)):
                    found = self._find_status(value, depth + 1)
                    if found:
                        return found
        elif isinstance(node, list):
            for value in node[:10]:
                found = self._find_status(value, depth + 1)
                if found:
                    return found
        return None

    def _walk(self, node: Any, prefix: str, out: list, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(node, Mapping):
            for key, value in node.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                if isinstance(value, (Mapping, list)):
                    self._walk(value, path, out, depth + 1)
                    continue
                if not AMOUNT_KEY.search(str(key)) or EXCLUDE_KEY.search(str(key)):
                    continue
                amount = to_decimal(value)
                if amount is None:
                    continue
                score = 1.0
                key_l = str(key).lower()
                if "balance" in key_l or "surplus" in key_l or "remain" in key_l:
                    score += 2.0
                if "money" in key_l or "amount" in key_l:
                    score += 0.5
                if isinstance(value, float):
                    score += 0.2
                out.append((score, path, value, amount))
        elif isinstance(node, list):
            for idx, value in enumerate(node[:20]):
                self._walk(value, f"{prefix}[{idx}]", out, depth + 1)
