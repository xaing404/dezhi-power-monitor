"""对外统一入口：把 client / auth / balance / stats / store 串起来。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from .auth import Authenticator
from .balance import BalanceService, to_decimal
from .client import GatewayClient
from .config import load_config
from .consumption import hourly_meter
from .forecast_log import record_forecast
from .models import BalanceReading, Room, money_text
from .errors import ConfigError
from .notify import EmailNotifier
from .stats import build_report, fetch_unit_price
from .store import ReadingStore
from .summary import build_summary, runtime_forecast, runtime_max_gap_minutes, runtime_window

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
        """即时告警用：只投递管理员分组。"""
        return EmailNotifier(self.cfg)

    def notifier_for(self, category: str) -> EmailNotifier:
        """按邮件类别取通知器（morning/daily/weekly 等），成员分组规则在 groups.py。"""
        return EmailNotifier(self.cfg, category=category)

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
        defaults = tuple(str(v).strip() if v else None for v in self.default_room())
        given = tuple(str(v).strip() if v is not None else None for v in (room_code, room_id, room_type))
        if "" in given or any(a and b and a != b for a, b in zip(given, defaults)):
            raise ConfigError("指定的房间身份为空或与配置冲突，请核对同一房间的编码、ID 和类型")
        code, rid, kind = (a or b for a, b in zip(given, defaults))
        reading = self.balance_api.balance(room_code=code, room_id=rid, room_type=kind)
        if reading.room is not None and not reading.room.name:
            reading.room.name = self.cfg.get("room", {}).get("name") or None
        reading.meter_verified = self.cfg.get("stats", {}).get("meter_evidence_verified") is True
        if with_price or reading.meter_verified:
            # 电价有 24h 缓存，正常情况下不产生额外请求
            reading.unit_price = fetch_unit_price(
                self.client, self.cfg, self.store, now=reading.fetched_at, room=reading.room
            )
        if save and reading.amount is not None:
            self.store.save(reading)
            if hourly_meter(self.cfg) and reading.room:
                code = reading.room.room_code
                try:
                    forecast = runtime_forecast(self.store, code, reading.amount, reading.fetched_at,
                                                cfg=self.cfg)
                    record_forecast(self.store, code, reading.amount, reading.fetched_at, forecast,
                                    max_gap=timedelta(minutes=runtime_max_gap_minutes(self.cfg)))
                except Exception as exc:
                    # 余额已落库。校准日志异常不能触发重复取数或阻塞低余额告警。
                    log.warning("预测核对记录失败（%s）", type(exc).__name__)
        return reading

    def report(
        self,
        *,
        room_code: str | None = None,
        days: int | None = None,
        save: bool = True,
    ) -> dict[str, Any]:
        """完整报表：余额、今日花费、最近一小时速率、每日趋势。"""
        reading = self.balance(room_code=room_code, save=save, with_price=False)
        return build_report(self.client, self.cfg, self.store, reading, days=days)

    def summary(self, kind: str, *, room_code: str | None = None) -> dict[str, Any]:
        """查询一次余额并组装日报/周报数据（不发送）。"""
        reading = self.balance(room_code=room_code)
        return build_summary(kind, self.store, reading, cfg=self.cfg)

    def trend(self, room_code: str, days: int = 7, now: datetime | None = None) -> dict[str, Any]:
        """余额趋势：日均消耗按最近 days 天估算，可用天数 = 最新余额 / 日均。

        ``now`` 用于测试注入固定时钟；不传时用当前时间。
        """
        moment = now or datetime.now().astimezone()
        usage = runtime_window(self.store, room_code, days, moment, cfg=self.cfg)
        last = usage.last_row
        balance = to_decimal(last["amount"]) if last else None
        forecast = runtime_forecast(self.store, room_code, balance, usage.last_at or moment,
                                    now=moment, cfg=self.cfg, days=days)
        burn = forecast.average
        days_left, hours_left = forecast.time_left
        return {
            "last": last,
            "window_days": days,
            "daily_burn": str(burn) if burn is not None else None,
            "daily_burn_text": money_text(burn) if burn is not None else None,
            "days_left": days_left,
            "hours_left": hours_left,
            "runtime_text": forecast.text(),
            "runtime_basis": forecast.as_dict(),
            "samples": usage.samples,
        }
