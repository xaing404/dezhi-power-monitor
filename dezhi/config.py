"""配置加载：YAML 覆盖内置默认值，环境变量优先级最高。

所有可变量（端点路径、参数名、解析路径、告警阈值、通知邮箱、统计周期）都在这里，
平台接口或使用偏好变化时只需要改 config.yaml / .env，不用改代码。

加载顺序（后者覆盖前者）：
    1. DEFAULTS
    2. config.yaml（或 DEZHI_CONFIG 指定的文件）
    3. .env 文件（KEY=VALUE，不覆盖已存在的真实环境变量）
    4. 进程环境变量
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "gateway": {
        # C 端与 B 端同一主机，路径前缀不同：/api/applet/** 与 /api/web/**
        # 占位主机：开源仓库不内置真实网关，请在 config.yaml 的
        # gateway.base_url 或环境变量 DEZHI_BASE_URL 填入你自己的主机根（不带 /api）
        "base_url": "https://dm.example-electric.com",
        "timeout": 10,
        "verify_tls": True,
        "min_interval": 0.4,
        "max_retries": 3,
        "user_agent": "dezhi-probe/1.0",
    },
    "auth": {
        "mode": "token",                 # token | password
        "header_name": "token",
        "login_path": "api/web/account/login",   # B 端账号密码；C 端仅短信+wx.login
        "username": "",
        "password": "",
        "token": "",
        "token_file": ".state/token.json",
        "token_ttl_hours": 12,
        "extra_login_params": {},
    },
    "room": {
        # 填了 id/type 就能跳过 overview 请求（每次查询从 2 次降到 1 次）
        "code": "",                      # 页面「编码」= communicationCode
        "id": "",                        # roomId
        "type": "",                      # roomType，如 PROPERTY / DORM
        "name": "",                      # 展示名，如 YOUR_ROOM_NAME
        # 电表编号：走快路径时接口不会返回，只能由配置提供（邮件「电表」字段用）
        "device_id": "",
    },
    "endpoints": {
        "room_list": "api/applet/user/bill/overview",
        "room_detail": "api/applet/user/bill/roomOverviewDetail",
        "balance": "api/applet/user/bill/roomOverviewDetail",
        "balance_candidates": [
            "api/applet/user/bill/roomOverviewDetail",
            "api/applet/user/bill/deviceBalance",
        ],
        "unit_price": "api/applet/user/bill/getElectricUnitPrice",
        "trend": "api/applet/user/bill/deviceElectricTrending",
    },
    "params": {
        "room_id": "roomId",
        "room_type": "roomType",
        "device_id": "deviceId",
        "room_code": "",                 # C 端不作为请求参数，仅用于本地匹配
        "page_num": "pageNum",
        "page_size": "pageSize",
        "page_size_value": 50,
        "time_granularity": "timeGranularity",
    },
    "parse": {
        "amount_paths": [
            "chargeTypeDetail.balance",
            "chargeTypeDetail.balanceFen",
            "balance", "balanceFen", "remainingAmount",
            "surplusMoney", "surplusAmount", "remainMoney", "remainAmount", "remainingMoney",
            "room.surplusMoney", "data.balance", "data.balanceFen",
            "data.dataList[0].remainingAmount",
        ],
        "today_kwh_paths": [
            "chargeTypeDetail.todayElectricUsed",
        ],
        "status_paths": ["state", "status", "meterState", "roomState", "deviceState"],
        "unit": "CNY",
    },
    "alert": {
        "threshold": 10.0,               # 预警线：低于即写 ALERT（仅日志）
        "mail_threshold": 5.0,           # 告警线：低于即发邮件（同时写 ALERT）
        "webhook": "",
        "webhook_kind": "generic",       # generic | wecom | dingtalk | serverchan
        "quiet_hours": "23:00-07:00",    # 空字符串表示不设静默
        "defer_in_quiet": True,          # 静默期命中则顺延到结束时刻补记一次
        # 只有四级模式的 1–2 级同级提醒有独立间隔，不恢复旧的全局限频项。
        # min_interval_hours、auth_failure.min_interval_hours、
        # repeat.interval_minutes、spike.cooldown_hours、
        # levels.repeat_interval_minutes 均已移除；配置里即使残留这些键也会被忽略。
        "auth_failure": {
            "enabled": True,             # token 失效（103）时发提醒
        },
        "repeat": {
            "enabled": True,
            "threshold": 3.0,            # 余额 ≤ 此值进入高频提醒
            "ignore_quiet_hours": True,  # 停电风险优先，默认突破静默
        },
        "spike": {
            "enabled": True,
            "threshold": 4.0,            # 元/小时，超过即告警
            "window_minutes": 60,        # 目标窗口：最近一小时
            "min_gap_minutes": 20,       # 间隔太短，噪声大
            "max_gap_minutes": 90,       # 间隔太长，数据过期
            "ignore_quiet_hours": True,  # 安全告警，默认突破静默
        },
        # 四级余额预警（默认关闭：老配置不加这一段，行为与升级前完全一致；
        # config.example.yaml 与仓库自带 config.yaml 已开启）
        "levels": {
            "enabled": False,
            "low": 3.0,                  # 1 级：低余额提醒
            "low_repeat_interval_minutes": 360,  # 仅 1 级重复提醒；0 = 每次命中都发
            "urgent": 1.0,               # 2 级：紧急提醒
            "urgent_repeat_interval_minutes": 60,  # 仅 2 级重复提醒；0 = 每次命中都发
            "blackout": 0.3,             # 3 级：即将断电
            "exhausted": 0.0,            # 4 级：余额耗尽
            "recovery_threshold": 5.0,   # 高于此值才发恢复通知，防止阈值抖动
            "recovery_enabled": True,
            "ignore_quiet_hours": True,    # 停电风险优先，默认突破静默
            "stale_after_minutes": 180,    # 相邻读数超过此时长视为过期，不做预测
        },
    },
    "notify": {
        "channels": ["log", "email"],
        "email": {
            "enabled": True,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "use_ssl": True,             # 465 走 SSL；587 自动 STARTTLS
            "username": "",              # 发件 QQ 邮箱
            "auth_code": "",             # QQ 邮箱授权码（不是登录密码）
            "sender": "",                # 留空 = username
            "recipients": [],            # 收件人列表（未分组时全部视为管理员）
            # 收件人分组：admin 收全部，member 默认只收周报/月报；见 dezhi/groups.py
            "groups": {},
            "groups_file": ".state/mail_groups.json",
            "subject_prefix": "[德智用电]",
            "timeout": 15,
            "max_retries": 2,            # 网络类失败重试次数（认证失败不重试）
            "retry_delay_seconds": 1.0,  # 退避基数：第 n 次重试等待 n 倍
        },
    },
    "stats": {
        "timezone": "Asia/Shanghai",
        "unit_price": None,              # 固定电价（元/kWh）；为空则调用接口并缓存
        "meter_evidence_verified": False, # 独立核实累计电量、结算时间和电价后才用于预测
        "trend_days": 7,                 # report 默认展示天数
        "unit_price_ttl_hours": 24,      # 电价缓存时长（仅未固定电价时生效）
        "charts": {
            "enabled": True,             # 邮件内嵌 PNG 图表（需要 matplotlib）
            # 图宽按邮件正文显示宽度（552px）设计：5.5in × 110dpi ≈ 605px，
            # 客户端几乎 1:1 展示，8pt 轴标签不会被缩成 8px 的蚂蚁字。
            "width": 5.5,
            "height": 2.2,
            "dpi": 110,
        },
        "morning_summary": {"enabled": True, "at": "09:30"},
        "daily_summary": {
            "enabled": True,
            "at": "22:00",
        },
        "weekly_summary": {
            "enabled": True,
            "weekday": 6,                # 0=周一 … 6=周日
            "at": "22:00",
        },
    },
    "watch": {
        "hourly_meter": False,           # 旧配置保持原间隔，模板及本机使用小时表
        "interval_minutes": 30,          # 未启用小时表时的正常间隔
        "low_interval_minutes": 30,      # 四级预警 1 级或传统高频档
        "urgent_interval_minutes": 20,   # 四级模式，余额 ≤ 紧急线
        "blackout_interval_minutes": 10, # 四级模式，余额严格低于断电线
        # 频率下限：0 = 不限制（日请求次数无上限）。设成正数可恢复自我保护，
        # 例如 300（5 分钟）或 1800（30 分钟）。
        "min_interval_seconds": 0,
    },
    "storage": {"sqlite": ".state/readings.db", "failed_dir": ".state/failed"},
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_dotenv(path: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """极简 .env 读取：只认 KEY=VALUE，跳过注释与无法解析的行。

    不覆盖已存在的环境变量（真实环境变量优先），避免容器里注入的值被文件覆盖。
    """
    env_path = Path(path or os.environ.get("DEZHI_ENV_FILE", ".env"))
    if not env_path.exists():
        return {}
    loaded: dict[str, str] = {}
    try:
        text = env_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or not value:
            continue
        loaded[key] = value
        os.environ.setdefault(key, value)
    return loaded


def _as_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str):
        return [x.strip() for x in value.replace(";", ",").split(",") if x.strip()]
    return []


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    load_dotenv()
    cfg = copy.deepcopy(DEFAULTS)
    if path is None:
        env_path = os.environ.get("DEZHI_CONFIG")
        candidate = Path(env_path) if env_path else Path("config.yaml")
        path = candidate if candidate.exists() else None
    if path is not None and Path(path).exists():
        with open(path, "r", encoding="utf-8") as fh:
            user_cfg = yaml.safe_load(fh) or {}
        cfg = _deep_merge(cfg, user_cfg)

    # 环境变量优先级最高，便于 CI / 容器 / 定时任务注入凭证
    env_token = os.environ.get("DEZHI_TOKEN")
    if env_token:
        cfg["auth"]["token"] = env_token
        cfg["auth"]["mode"] = "token"
    if os.environ.get("DEZHI_USERNAME"):
        cfg["auth"]["username"] = os.environ["DEZHI_USERNAME"]
    if os.environ.get("DEZHI_PASSWORD"):
        cfg["auth"]["password"] = os.environ["DEZHI_PASSWORD"]
    if os.environ.get("DEZHI_BASE_URL"):
        cfg["gateway"]["base_url"] = os.environ["DEZHI_BASE_URL"]

    if os.environ.get("DEZHI_ROOM_CODE"):
        cfg["room"]["code"] = os.environ["DEZHI_ROOM_CODE"]
    if os.environ.get("DEZHI_ROOM_ID"):
        cfg["room"]["id"] = os.environ["DEZHI_ROOM_ID"]
    if os.environ.get("DEZHI_ROOM_TYPE"):
        cfg["room"]["type"] = os.environ["DEZHI_ROOM_TYPE"]
    if os.environ.get("DEZHI_ROOM_NAME"):
        cfg["room"]["name"] = os.environ["DEZHI_ROOM_NAME"]

    email_cfg = cfg["notify"]["email"]
    if os.environ.get("DEZHI_SMTP_HOST"):
        email_cfg["smtp_host"] = os.environ["DEZHI_SMTP_HOST"]
    if os.environ.get("DEZHI_SMTP_PORT"):
        try:
            email_cfg["smtp_port"] = int(os.environ["DEZHI_SMTP_PORT"])
        except ValueError:
            pass
    if os.environ.get("DEZHI_SMTP_USE_SSL"):
        email_cfg["use_ssl"] = os.environ["DEZHI_SMTP_USE_SSL"].strip().lower() in {
            "1", "true", "yes", "on",
        }
    if os.environ.get("DEZHI_SMTP_USER"):
        email_cfg["username"] = os.environ["DEZHI_SMTP_USER"]
    if os.environ.get("DEZHI_SMTP_AUTH_CODE"):
        email_cfg["auth_code"] = os.environ["DEZHI_SMTP_AUTH_CODE"]
    if os.environ.get("DEZHI_MAIL_FROM"):
        email_cfg["sender"] = os.environ["DEZHI_MAIL_FROM"]
    if os.environ.get("DEZHI_MAIL_TO"):
        admins = _as_list(os.environ["DEZHI_MAIL_TO"])
        email_cfg["recipients"] = admins
        # 环境变量优先级最高：即使 config.yaml 写了 groups.admin.recipients，也以这里为准。
        groups_cfg = email_cfg.get("groups")
        if not isinstance(groups_cfg, dict):
            groups_cfg = email_cfg["groups"] = {}
        admin = groups_cfg.get("admin")
        if not isinstance(admin, dict):
            admin = groups_cfg["admin"] = {}
        admin["recipients"] = admins
    if os.environ.get("DEZHI_MAIL_TO_MEMBER"):
        groups_cfg = email_cfg.get("groups")
        if not isinstance(groups_cfg, dict):
            groups_cfg = email_cfg["groups"] = {}
        member = groups_cfg.get("member")
        if not isinstance(member, dict):
            member = groups_cfg["member"] = {}
        member["recipients"] = _as_list(os.environ["DEZHI_MAIL_TO_MEMBER"])
    if os.environ.get("DEZHI_ALERT_THRESHOLD"):
        try:
            cfg["alert"]["threshold"] = float(os.environ["DEZHI_ALERT_THRESHOLD"])
        except ValueError:
            pass
    if os.environ.get("DEZHI_MAIL_THRESHOLD"):
        try:
            cfg["alert"]["mail_threshold"] = float(os.environ["DEZHI_MAIL_THRESHOLD"])
        except ValueError:
            pass
    if os.environ.get("DEZHI_SPIKE_THRESHOLD"):
        try:
            cfg["alert"]["spike"]["threshold"] = float(os.environ["DEZHI_SPIKE_THRESHOLD"])
        except ValueError:
            pass

    # 收件人允许写成字符串（YAML 里用逗号分隔）
    email_cfg["recipients"] = _as_list(email_cfg.get("recipients"))
    groups_cfg = email_cfg.get("groups")
    if isinstance(groups_cfg, dict):
        for group in ("admin", "member"):
            block = groups_cfg.get(group)
            if isinstance(block, dict):
                block["recipients"] = _as_list(block.get("recipients"))
                if "events" in block:
                    block["events"] = _as_list(block["events"])
    return cfg


def get(cfg: dict[str, Any], dotted: str, default: Any = None) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node
