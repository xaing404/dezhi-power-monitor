"""对外统一入口：把 client / auth / balance / stats / store 串起来。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from .auth import Authenticator
from .balance import BalanceService
from .client import GatewayClient
from .config import load_config
from .models import BalanceReading, Room
from .notify import EmailNotifier
from .stats import build_report, fetch_unit_price
from .store import ReadingStore
from .summary import build_summary, estimate_runtime, format_runtime

log = logging.getLogger("dezhi")


class DezhiService:
    def __init__(self, cfg: dict[str, Any] | None = None):
        self.cfg = cfg or load_config()
        gw = self.cfg["gateway"]
        self.client = GatewayClient(
            gw["base_url"],
            header_name=self.cfg["auth"].get("header_name", "token"),
            timeout=float(gw.get("timeout", 10)),
            verify_tls=bool(gw.get("verify_tls", True)),
            min_interval=float(gw.get("min_interval", 0.4)),
            max_retries=int(gw.get("max_retries", 3)),
            user_agent=gw.get("user_agent", "dezhi-probe/1.0"),
        )
        self.auth = Authenticator(self.client, self.cfg)
        self.client.on_unauthorized = self.auth.refresh
        self.balance_api = BalanceService(self.client, self.cfg)
        self.store = ReadingStore(self.cfg["storage"].get("sqlite", ".state/readings.db"))

    # ------------------------------------------------------------------ auth
    def login(self) -> str:
        return self.auth.login()

    def ensure_token(self) -> str:
        return self.auth.ensure()

    @property
    def notifier(self) -> EmailNotifier:
        return EmailNotifier(self.cfg)

    # ------------------------------------------------------------------ data
    def rooms(self) -> list[Room]:
        self.ensure_token()
        return self.balance_api.rooms()

    def default_room(self) -> tuple[str | None, str | None, str | None]:
        """配置里的房间三要素，CLI 未显式传参时用它。"""
        room = self.cfg.get("room", {})
        return (
            room.get("code") or None,
            room.get("id") or None,
            room.get("type") or None,
        )

    def balance(
        self,
        *,
        room_code: str | None = None,
        room_id: str | None = None,
        room_type: str | None = None,
        save: bool = True,
        with_price: bool = True,
    ) -> BalanceReading:
        self.ensure_token()
        cfg_code, cfg_id, cfg_type = self.default_room()
        room_code = room_code or cfg_code
        room_id = room_id or cfg_id
        room_type = room_type or cfg_type

        reading = self.balance_api.balance(
            room_code=room_code, room_id=room_id, room_type=room_type
        )
        # 走了「缓存 roomId」的快路径时不会请求 overview，房间名从配置补
        if reading.room is not None and not reading.room.name:
            reading.room.name = self.cfg.get("room", {}).get("name") or None
        if with_price:
            # 电价有 24h 缓存，正常情况下不产生额外请求
            reading.unit_price = fetch_unit_price(
                self.client, self.cfg, self.store, now=reading.fetched_at
            )
        if save and reading.amount is not None:
            self.store.save(reading)
        return reading

    def report(
        self,
        *,
        room_code: str | None = None,
        days: int | None = None,
        save: bool = True,
    ) -> dict[str, Any]:
        """完整报表：余额、今日花费、最近一小时速率、每日趋势。"""
        reading = self.balance(room_code=room_code, save=save)
        return build_report(self.client, self.cfg, self.store, reading, days=days)

    def summary(self, kind: str, *, room_code: str | None = None) -> dict[str, Any]:
        """查询一次余额并组装日报/周报数据（不发送）。"""
        reading = self.balance(room_code=room_code)
        return build_summary(kind, self.store, reading)

    def trend(self, room_code: str, days: int = 7, now: datetime | None = None) -> dict[str, Any]:
        """余额趋势：日均消耗按最近 days 天估算，可用天数 = 最新余额 / 日均。

        ``now`` 用于测试注入固定时钟；不传时用当前时间。
        """
        burn = self.store.daily_burn(room_code, days=days, now=now)
        last = self.store.last(room_code)
        days_left = None
        hours_left = None
        runtime_text = "-"
        if burn and burn > 0 and last and last.get("amount"):
            from decimal import Decimal
            balance = Decimal(last["amount"])
            days_left, hours_left = estimate_runtime(balance, burn)
            runtime_text = format_runtime(balance, days_left, hours_left)
        return {
            "last": last,
            "window_days": days,
            "daily_burn": str(burn) if burn is not None else None,
            "daily_burn_text": f"{float(burn):.2f}" if burn is not None else None,
            "days_left": days_left,
            "hours_left": hours_left,
            "runtime_text": runtime_text,
            "samples": len(self.store.history(room_code, limit=500)),
        }
