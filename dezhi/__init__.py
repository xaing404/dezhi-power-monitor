"""德智用电余额查询工具包。

用法::

    from dezhi import DezhiService
    svc = DezhiService()
    reading = svc.balance(room_code="YOUR_ROOM_CODE")
    print(reading.amount, reading.today_spend)
"""

from .alert import AlertDecision, AlertPolicy, parse_quiet_hours
from .balance import BalanceService, dig, to_decimal
from .client import GatewayClient, redact
from .config import load_config, load_dotenv
from .errors import (
    ApiError,
    AuthError,
    CircuitOpenError,
    ConfigError,
    DezhiError,
    EndpointNotFound,
    NotifyError,
    ParamError,
    ParseError,
)
from .groups import GROUP_ADMIN, GROUP_MEMBER, GroupRegistry, load_registry
from .levels import LEVEL_SPECS, LevelConfig, LevelSpec, load_level_config
from .models import BalanceReading, Room
from .notify import EmailNotifier
from .service import DezhiService
from .stats import (
    BalanceChange,
    DayUsage,
    HourlyRate,
    balance_change,
    build_report,
    daily_series,
    fetch_trend,
    fetch_unit_price,
    hourly_rate,
    summarize_days,
)
from .store import ReadingStore
from .summary import (
    WindowUsage,
    build_daily_summary,
    build_summary,
    build_weekly_summary,
    estimate_runtime,
    format_runtime,
)

__version__ = "1.14.0"

__all__ = [
    "DezhiService",
    "GatewayClient",
    "BalanceService",
    "BalanceReading",
    "Room",
    "ReadingStore",
    "AlertPolicy",
    "AlertDecision",
    "parse_quiet_hours",
    "EmailNotifier",
    "HourlyRate",
    "hourly_rate",
    "fetch_unit_price",
    "fetch_trend",
    "build_report",
    "BalanceChange",
    "DayUsage",
    "balance_change",
    "daily_series",
    "summarize_days",
    "LevelSpec",
    "LevelConfig",
    "LEVEL_SPECS",
    "load_level_config",
    "GroupRegistry",
    "GROUP_ADMIN",
    "GROUP_MEMBER",
    "load_registry",
    "WindowUsage",
    "build_summary",
    "build_daily_summary",
    "build_weekly_summary",
    "estimate_runtime",
    "format_runtime",
    "load_config",
    "load_dotenv",
    "redact",
    "dig",
    "to_decimal",
    "DezhiError",
    "ApiError",
    "AuthError",
    "ParamError",
    "EndpointNotFound",
    "ParseError",
    "CircuitOpenError",
    "NotifyError",
    "ConfigError",
]
