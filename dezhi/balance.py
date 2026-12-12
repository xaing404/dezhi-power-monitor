"""按唯一房间身份查询，仅解析明确的预付费余额。"""

from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
import time
from uuid import uuid4
from pathlib import Path
from typing import Any, Iterable, Mapping

from .client import GatewayClient
from .errors import EndpointNotFound, ParseError
from .models import BalanceReading, Room, currency_amount, number

log = logging.getLogger("dezhi.balance")

MONEY = re.compile(r"(?:[¥￥]|CNY|RMB)?\s*([+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)\s*(?:元)?", re.I)
CENT_KEY = re.compile(r"(fen|cent|分)$", re.I)
STATUS_KEY = re.compile(r"(state|status|switch|relay|online)", re.I)

ID_KEYS = ("roomId", "id", "roomID", "room_id")
# 注意：页面上的「编码」是 communicationCode，不是 electricNumber
CODE_KEYS = ("communicationCode", "roomCode")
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
    if isinstance(value, str):
        match = MONEY.fullmatch(value.strip())
        if not match:
            return None
        value = match[1].replace(",", "")
    return number(value)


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
        seen: dict[str, Room] = {}
        # roomDetail 不含 address，用 roomInfoList 的 address 回填
        addr_map: dict[str, str] = {}
        if isinstance(data, Mapping) and isinstance(data.get("roomInfoList"), list):
            for x in data["roomInfoList"]:
                if isinstance(x, Mapping) and x.get("id") and x.get("address"):
                    addr_map[str(x["id"])] = str(x["address"])

        for item in items:
            room_id = str(first_present(item, ID_KEYS) or "").strip() or None
            if len({str(item[k]) for k in CODE_KEYS if item.get(k)}) > 1:
                raise ParseError("房间列表中的通信编码不一致")
            if room_id and room_id in seen:
                current = seen[room_id]
                for attr, keys in (("room_code", CODE_KEYS), ("room_type", TYPE_KEYS),
                                   ("device_id", DEVICE_KEYS)):
                    other = str(first_present(item, keys) or "")
                    previous = getattr(current, attr)
                    if other and previous and other != previous:
                        raise ParseError("房间列表中同一 ID 存在冲突身份")
                    if other:
                        setattr(current, attr, other)
                continue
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
            if room_id:
                seen[room_id] = rooms[-1]
        return rooms

    def resolve(self, target: Room) -> Room:
        """仅按显式身份求交集，禁止按名称、表号或位置猜测。"""
        if not (target.room_code or target.room_id):
            raise ParseError("需要指定房间通信编码或房间 ID")
        matches = [
            r for r in self.rooms()
            if (not target.room_code or target.room_code == r.room_code)
            and (not target.room_id or target.room_id == r.room_id)
            and (not target.room_type or target.room_type == r.room_type)
            and (not target.device_id or not r.device_id or target.device_id == r.device_id)
        ]
        if len(matches) != 1 or not all((matches[0].room_id, matches[0].room_type, matches[0].room_code)):
            raise ParseError("房间身份不完整、冲突或无法唯一匹配，请核对通信编码、ID 和类型")
        matches[0].device_id = matches[0].device_id or target.device_id
        return matches[0]

    def balance(self, room: Room | None = None, *, room_code: str | None = None,
                room_id: str | None = None, room_type: str | None = None) -> BalanceReading:
        target = room or Room(room_code=room_code, room_id=room_id, room_type=room_type)
        configured = self.cfg.get("room") or {}
        if target.room_code and str(configured.get("code") or "") == target.room_code:
            target.device_id = target.device_id or str(configured.get("device_id") or "") or None
        resolved = not all((target.room_code, target.room_id, target.room_type))
        if resolved:
            target = self.resolve(target)

        missing = None
        for path in self._candidates():
            if path.rstrip("/").endswith("/deviceBalance"):
                if not target.device_id or not self.cfg["params"].get("device_id"):
                    continue
                params = {self.cfg["params"]["device_id"]: target.device_id}
            else:
                params = self._build_params(target)
            try:
                data = self.client.request("GET", path, params=params)
            except EndpointNotFound as exc:
                missing = exc
                continue
            if isinstance(data, Mapping) and any(
                    k in data and str(data[k]) != str(value)
                    for k, value in (("roomId", target.room_id), ("roomType", target.room_type))):
                self._reject(data, "room_mismatch")
            if not resolved and isinstance(data, Mapping) and not first_present(data, CODE_KEYS):
                target = self.resolve(target)
            reading = self.parse(data, target)
            reading.endpoint = path
            self._resolved_endpoint = path
            return reading
        raise missing or ParseError("没有参数齐备的余额端点")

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
            (p.get("room_code"), room.room_code),
        )
        for key, value in pairs:
            if key and value:
                params[key] = value
        return params

    # ----------------------------------------------------------------- 解析
    def parse(self, data: Any, room: Room | None = None) -> BalanceReading:
        cfg = self.cfg["parse"]
        if not isinstance(data, Mapping) or data.get("roomChargeType", "CHARGE") != "CHARGE":
            self._reject(data, "unsupported_type")
        if data.get("success") is False or ("code" in data and data["code"] != 100):
            self._reject(data, "invalid_response")
        detail = data.get("chargeTypeDetail")
        if "chargeTypeDetail" in data and not isinstance(detail, Mapping):
            self._reject(data, "missing_balance")
        if data.get("online") is False:
            self._reject(data, "offline")
        for node in (data, detail or {}):
            if currency_amount(0, node.get("unit", "CNY"), node.get("deviceStatus")) is None:
                self._reject(data, "invalid_unit_or_status")
        paths = list(dict.fromkeys(cfg.get("amount_paths", [])))
        # 兼容旧模板里的分字段。存在正式详情时禁止用外层其他金额补位。
        if isinstance(detail, Mapping):
            paths = [p for p in paths if p.startswith("chargeTypeDetail.")]
            if "chargeTypeDetail.balance" in paths and "chargeTypeDetail.balanceFen" not in paths:
                paths.append("chargeTypeDetail.balanceFen")
            if "balance" in detail and detail["balance"] is None:
                self._reject(data, "missing_balance")
        items = dig(data, "data.dataList")
        if isinstance(items, list) and len(items) != 1:
            self._reject(data, "ambiguous_object")
        candidates = []
        for path in paths:
            key = path.split(".")[-1].lower()
            if (key in {"amount", "money", "electricbalance", "fee", "charge", "chargefee"}
                    or path.startswith(("billTypeDetail.", "buyElecTypeDetail."))):
                continue
            value = dig(data, path)
            if value is None:
                parent, _, field = path.rpartition(".")
                node = dig(data, parent) if parent else data
                if isinstance(node, Mapping) and field in node:
                    self._reject(data, "missing_balance")
                continue
            amount = to_decimal(value)
            if amount is None:
                self._reject(data, "invalid_amount")
            if CENT_KEY.search(key):
                if amount != amount.to_integral_value() or (isinstance(value, str) and "元" in value):
                    self._reject(data, "invalid_cents")
                amount /= 100
            candidates.append((amount, path, value))
        if len(candidates) != 1:
            self._reject(data, "ambiguous_balance" if candidates else "missing_balance")
        # 路径上的包装对象也可能携带另一房间的身份或非货币单位。
        parent = candidates[0][1].rpartition(".")[0]
        while True:
            node = dig(data, parent) if parent else data
            if isinstance(node, Mapping):
                if (node.get("online") is False or node.get("roomChargeType", "CHARGE") != "CHARGE"
                        or currency_amount(0, node.get("unit", "CNY"), node.get("status")) is None
                        or currency_amount(0, node.get("currency", "CNY"), node.get("deviceStatus")) is None):
                    self._reject(data, "invalid_unit_or_status")
                if room:
                    for key, expected in (("communicationCode", room.room_code), ("roomCode", room.room_code),
                                          ("roomId", room.room_id), ("roomType", room.room_type),
                                          ("deviceId", room.device_id)):
                        if expected and key in node and str(node[key]) != str(expected):
                            self._reject(data, "room_mismatch")
            if not parent:
                break
            parent = parent.rpartition(".")[0]
        reading = self._make(*candidates[0], data, room)
        if currency_amount(reading.amount, reading.unit, reading.status) is None:
            self._reject(data, "invalid_unit_or_status")
        reading.unit = "CNY"
        return reading

    def _reject(self, data, reason):
        ref = self._dump_failed(data, reason)
        raise ParseError(f"无法确认人民币余额（{reason}）" + (f"，诊断编号 {ref}" if ref else ""))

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
            if today_kwh is not None and today_kwh >= 0:
                break
            today_kwh = None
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
        """仅留结构摘要，最多 100 份、7 天，不保存响应中的键或值。"""
        try:
            target = Path(self.cfg["storage"].get("failed_dir", ".state/failed"))
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            ref = uuid4().hex
            path = target / f"diagnostic-{ref}.json"
            summary = {"id": ref, "reason": reason, "type": type(data).__name__,
                       "has_detail": isinstance(data, Mapping) and "chargeTypeDetail" in data}
            with path.open("x", encoding="utf8") as fh:
                json.dump(summary, fh)
            files = sorted(
                (p for p in target.glob("diagnostic-*.json")
                 if re.fullmatch(r"diagnostic-[a-f0-9]{32}\.json", p.name)),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            for i, old in enumerate(files):
                if i >= 100 or old.stat().st_mtime < time.time() - 7 * 86400:
                    old.unlink(missing_ok=True)
            return ref
        except OSError:
            log.warning("无法写入或清理解析诊断摘要")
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
