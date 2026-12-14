# AGENTS.md

> 面向接手本项目的开发者与 AI Agent。  
> 先读本文件，再读 `README.md` 与 `docs/00-交接文档.md`；所有命令都在仓库根目录执行。

---

## 0. 快速事实

| 项 | 值 |
|---|---|
| 项目 | 德智用电小程序宿舍电费余额监控与告警 |
| 入口 | `cli.py` |
| Python | 3.10+（本机验证 3.13） |
| 版本 | `dezhi.__version__ = "1.8.3"`（2026-12-13 修复充值后的时长预测） |
| 测试 | `python -m pytest -q`，最新实测见 [本轮验收](docs/19-审查修复与验收.md) |
| 验收 | `python scripts/acceptance.py` → 公开离线模式缺私有资料时跳过；`python scripts/verify_daily_once.py` → 并发只放行 1 个 |
| 镜像 | 当前运行 `dezhi-electricity:1.8.3-dashboard-private` 和 `dezhi-electricity-web:1.8.3-dashboard`。切换记录与回滚标签见 `dist/IMAGE-MANIFEST.md`。公开镜像见 GitHub Release `v1.2.2`。 |
| Docker | Docker Desktop 4.102.0 / Engine 29.10.1，linux/amd64（2026-12-08 实测） |
| 数据 | SQLite `.state/readings.db`（readings / alerts / meta） |
| 配置 | `config.yaml` + `.env` + 环境变量；后两者优先级更高 |
| 敏感文件 | `config.yaml`、`.env`、`.state/`、`dist/`、`*.tar` 均已 gitignore |
| 仓库状态 | 已脱敏并公开；不要提交真实房间编码、token、邮箱或地址 |

---

## 0.1 上传红线（最高优先级 · 不可协商）

**以下内容永远不得提交、推送或以任何形式上传到 GitHub 仓库，或任何公开/私有远程仓库。**
这条规矩对所有 AI Agent 与开发者生效，不因任务需要、用户口头同意或"只是临时"而放宽。

**一、抓包与逆向获取数据相关内容**

- 抓包工具、MITM 代理、证书签发与安装脚本、系统代理开关；
- 小程序解包、代码解密、接口情报提取、HAR 转换等任何逆向脚本；
- 抓取步骤、教程、操作手册、绕过 SSL Pinning 的方法；
- 具体的抓取实现细节，以及依赖抓包产物的配置说明。

仓库只保留一条提示：合法授权场景下需自行确认网关主机、余额端点路径、房间标识参数名、
鉴权请求头名称与余额字段路径。**不写怎么抓。**

**二、用户个人隐私与凭证**

- 真实房间编码、roomId、deviceId、电表号、房间名称与地址；
- 姓名、手机号、邮箱地址、SMTP 授权码；
- token、账号密码、CA 私钥、任何可用于身份认证的凭据。

**三、运行产物与本机数据**

- `.state/`（readings.db、token.json、failed/）、`config.yaml`、`.env`；
- `dist/`、`*.tar`、镜像构建上下文、日志、抓包产物。

**推送前必须执行**

1. 扫描待提交内容：`git diff --cached` 与 `git status --short` 逐项核对上述三类；
2. 检索关键词：`抓包|mitmproxy|wxapkg|r0capture|frida|pc_capture|capture_addon|token|授权码`；
3. 公开仓库只保留脱敏示例（`YOUR_ROOM_CODE`、`dm.example-electric.com` 这类占位符）。

**发现历史提交已含上述内容时**：不要用一次普通提交"删掉了事"就认为干净——
`git log -p` 仍可翻出。必须明确告知用户，由用户决定是否 rewrite history + force push。
**不得自行执行 force push。**

---

## 1. 项目概述与用途

本项目查询微信小程序「德智用电」中**本人账号有权访问的单个宿舍房间**的剩余电费，
并提供余额监控、三级阈值告警（10 元日志 / 5 元邮件 / 3 元高频）、动态轮询、
短时高耗检测、今日花费、每日趋势、每日/每周汇总和 QQ 邮箱通知。

核心约束：

- C 端小程序只有「短信验证码 + `wx.login()` code」，**没有密码登录**；
  token 需要自行获取，无法自动续期；本仓库不包含任何抓取工具、教程或步骤；
- 只查询本人账号有权限的房间，**不遍历 `roomCode`、不使用他人 token**；
- 日请求次数与**告警类**邮件发送条数**均不受任何上限约束**（1.8.0 起；轮询下限由 `watch.min_interval_seconds` 控制，默认 0 = 不限制）；
- 日报 / 周报是**定时任务**，按自然日 / ISO 周**各发一封**（1.8.1 修复 1.5.0 误删去重导致的重复发送；
  自动调度靠 `store.start_summary` 原子占位，提交前持久化未知状态，明确失败才释放重试）；
- 提供单房间、可信内网免登录的只读 Web 看板，独立容器中读取 `dezhi-state`。部署见 [实施方案](docs/15-Web看板实施方案.md)。
- 不做自动充值、代充、套现、对外查询 API。

---

## 2. 目录结构

```text
.
├── cli.py                      命令行入口（所有子命令）
├── config.example.yaml         配置模板（复制为 config.yaml）
├── .env.example                环境变量模板（复制为 .env）
├── requirements.txt
├── Dockerfile                  公开镜像（不含本机配置）
├── Dockerfile.private          私有镜像（内置 config.yaml / .env）
├── .dockerignore
├── docker-compose.yaml
├── scripts/
│   ├── acceptance.py           一键验收（PASS/FAIL/SKIP）
│   ├── build-image.ps1         公开镜像构建
│   ├── build-private-image.ps1 私有镜像构建 + 导出 tar + SHA256
│   ├── verify-upgrade.py       升级后自检（容器/卷/版本/完整性/新鲜度/邮件字段）
│   ├── backtest_runtime.py     可用时长新旧口径滚动回测（MAE/MAPE/保守覆盖率）
│   ├── eval_runtime_estimators.py 估算器仿真评估
│   └── compare_eval.py         评估结果对比
├── dezhi/
│   ├── __init__.py             对外导出与 __version__
│   ├── client.py               HTTP 传输层
│   ├── auth.py                 token 生命周期与 DPAPI 存储
│   ├── secure.py               Windows DPAPI 封装
│   ├── balance.py              房间核验与明确余额路径解析
│   ├── stats.py                统计口径与报表
│   ├── summary.py              日报/周报口径、可用时间、22:00 调度
│   ├── notify.py               SMTP 邮件与告警/日报/周报模板
│   ├── alert.py                余额/高耗告警策略（含 3 元高频）
│   ├── levels.py               四级余额预警：阈值、等级判定与通知状态
│   ├── digest.py               告警邮件汇总数据块（变化量/今日/均值/窗口/可用时长）
│   ├── charts.py               邮件内嵌 PNG 图表（matplotlib + CID）
│   ├── mailui.py               邮件 HTML 配色与版式常量
│   ├── runtime.py              可用时长优化估算（shadow/on/off）
│   ├── store.py                SQLite 存储
│   ├── models.py               Room / BalanceReading
│   ├── probe.py                端点探测
│   ├── service.py              统一服务入口
│   ├── config.py               默认配置与加载
│   └── errors.py               异常体系
├── tests/                      回归测试与 fixtures
└── docs/                       00–20 项目文档
```

运行时会生成（均不入库）：

```text
.state/token.json      DPAPI 加密 token（Windows）
.state/readings.db     SQLite 业务库
.state/failed/         解析失败的结构诊断（不含原文）
config.yaml            本机配置
.env                   本机凭证
```

---

## 3. 安装与运行环境

### 3.1 依赖

`requirements.txt`：

```text
requests>=2.31
PyYAML>=6.0
pytest>=8.0
```

安装：

```bash
python -m pip install -r requirements.txt
```

### 3.2 首次运行

```bash
cp config.example.yaml config.yaml      # Windows: copy
cp .env.example .env                    # Windows: copy

python cli.py doctor
python -m pytest -q
python cli.py balance --room YOUR_ROOM_CODE
```

### 3.3 Docker

2026-12-13 已在 Docker Desktop 实际构建并验证：

```powershell
# 公开镜像（不含本机配置），默认标签 dezhi-electricity:1.8.3
.\scripts\build-image.ps1

# 私有镜像（打入 config.yaml / .env，导出 tar），默认标签 1.8.3-dashboard-private
# 注意：.env 已含 DEZHI_TOKEN 时不要加 -IncludeToken（DPAPI 密文解不出会让构建中断）
.\scripts\build-private-image.ps1
```

- 本机运行私有镜像 `dezhi-electricity:1.8.3-dashboard-private` 和 Web 镜像 `dezhi-electricity-web:1.8.3-dashboard`。两个容器继续使用原 `dezhi-state`。
- 本次构建的私有 tar、`.sha256` 和 `IMAGE-MANIFEST.md` 位于 `dist/`（gitignore）。
- 跨机安装：`docker load -i ...` 后按 `docs/09` 运行。

---

## 4. 配置系统

### 4.1 优先级

```text
进程环境变量 > .env > config.yaml > dezhi/config.py 的 DEFAULTS
```

`load_config(path=None)` 的行为：

- `path` 为空时读 `DEZHI_CONFIG`，否则读 `./config.yaml`；
- 文件不存在时只使用 DEFAULTS；
- 会调用 `load_dotenv()`，默认读 `./.env`，可用 `DEZHI_ENV_FILE` 指定；
- `.env` 只认 `KEY=VALUE`，**不支持行内注释**，空值会被跳过；
- YAML 是深合并，但列表整体替换，不追加。

### 4.2 关键配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `gateway.base_url` | `https://dm.example-electric.com` | 主机根，不带 `/api` |
| `gateway.timeout` | `10` | HTTP 超时秒 |
| `gateway.min_interval` | `0.4` | 两次请求最小间隔 |
| `gateway.max_retries` | `3` | 网络/5xx 最大重试次数 |
| `auth.mode` | `token` | C 端只能用 token |
| `auth.token_file` | `.state/token.json` | token 缓存 |
| `auth.token_ttl_hours` | `12` | 本地启发值，不代表服务端有效期 |
| `room.code` | 空 | 页面「编码」= `communicationCode` |
| `room.id` | 空 | `roomId` |
| `room.type` | 空 | `roomType`，如 `PROPERTY` |
| `room.name` | 空 | 展示名 |
| `alert.threshold` | `10.0` | 预警线，仅日志 |
| `alert.mail_threshold` | `5.0` | 告警线，写日志 + 邮件 |
| `alert.quiet_hours` | `23:00-07:00` | 空串表示不静默 |
| `alert.defer_in_quiet` | `true` | 静默期挂起，结束后补记 |
| `alert.auth_failure.enabled` | `true` | token 失效（103）时发提醒 |
| `alert.repeat.enabled` | `true` | 3 元高频提醒开关 |
| `alert.repeat.threshold` | `3.0` | 余额 ≤ 此值进入高频提醒 |
| `alert.repeat.ignore_quiet_hours` | `true` | 3 元档夜间照发 |
| `alert.spike.enabled` | `true` | 是否启用短时高耗 |
| `alert.spike.threshold` | `4.0` | 元/小时，**严格大于**才触发 |
| `alert.spike.window_minutes` | `60` | 目标窗口（当前实现主要用最近两条读数） |
| `alert.spike.min_gap_minutes` | `20` | 间隔过短不判 |
| `alert.spike.max_gap_minutes` | `90` | 间隔过长不判 |
| `alert.spike.ignore_quiet_hours` | `true` | 高耗默认突破静默 |
| `notify.email.enabled` | `true` | 邮件开关 |
| `notify.email.smtp_host` | `smtp.qq.com` | SMTP 主机 |
| `notify.email.smtp_port` | `465` | 465 SSL；587 需 `use_ssl: false` |
| `notify.email.use_ssl` | `true` | 是否 SMTPS |
| `notify.email.username` | 空 | 发件 QQ 邮箱 |
| `notify.email.auth_code` | 空 | QQ 邮箱授权码，不是登录密码 |
| `notify.email.recipients` | `[]` | 收件人列表 |
| `stats.unit_price` | `None` | 固定电价；留空则调用接口并缓存 |
| `stats.trend_days` | `7` | `report` 默认天数 |
| `stats.unit_price_ttl_hours` | `24` | 仅未固定电价时生效 |
| `stats.daily_summary.enabled` | `true` | 每日汇总开关 |
| `stats.daily_summary.at` | `22:00` | 日报发送时间 |
| `stats.weekly_summary.enabled` | `true` | 每周汇总开关 |
| `stats.weekly_summary.weekday` | `6` | 0=周一 … 6=周日 |
| `stats.weekly_summary.at` | `22:00` | 周报发送时间 |
| `watch.interval_minutes` | `30` | 余额正常时的轮询间隔 |
| `watch.low_interval_minutes` | `30` | ≤3 元时的轮询间隔（与正常档同值） |
| `watch.min_interval_seconds` | `0` | 频率下限（秒）；**0 = 不限制**，设正值恢复保护 |
| `storage.sqlite` | `.state/readings.db` | SQLite 路径 |
| `storage.failed_dir` | `.state/failed` | 解析失败落盘目录 |

> 本机 `config.yaml` 当前固定 `stats.unit_price: "0.5500"`；模板默认留空。

### 4.3 支持的环境变量

```text
DEZHI_CONFIG
DEZHI_ENV_FILE
DEZHI_TOKEN
DEZHI_USERNAME / DEZHI_PASSWORD
DEZHI_BASE_URL
DEZHI_ROOM_CODE / DEZHI_ROOM_ID / DEZHI_ROOM_TYPE / DEZHI_ROOM_NAME
DEZHI_ALERT_THRESHOLD / DEZHI_MAIL_THRESHOLD / DEZHI_SPIKE_THRESHOLD
DEZHI_SMTP_HOST / DEZHI_SMTP_PORT / DEZHI_SMTP_USE_SSL
DEZHI_SMTP_USER / DEZHI_SMTP_AUTH_CODE
DEZHI_MAIL_FROM / DEZHI_MAIL_TO
```

### 4.4 token 获取

C 端没有密码登录，token 需要自行获取后填入 `.env` 的 `DEZHI_TOKEN`。
本仓库不提供获取工具、教程或步骤。token 过期返回 `103`，需要重新获取；
`doctor` 只显示年龄提示，不代表 token 已失效。

---

## 5. CLI 命令与典型调用

```text
python cli.py doctor
python cli.py login --username ... --password ...     # 仅 B 端，C 端不可用
python cli.py rooms
python cli.py balance [--room CODE] [--room-id ID] [--room-type TYPE]
                      [--threshold N] [--mail-threshold N]
python cli.py report [--days N] [--json] [--room CODE]
python cli.py trend [--days N] [--room CODE]
python cli.py alerts [--room CODE] [--limit N] [--status sent|deferred|cancelled]
                      [--kind balance_low|balance_critical|balance_repeat|hourly_spike]
python cli.py summary daily|weekly [--json] [--send]
python cli.py maintenance [--days N]
python cli.py notify-test
python cli.py probe [--file PATH] [--method GET] [--room CODE] [--json FILE]
python cli.py watch [--interval N] [--low-interval N] [--room CODE]
                     [--threshold N] [--mail-threshold N] [--repeat-threshold N]
                     [--webhook URL] [--webhook-kind ...]
```

### 5.1 常用示例

```bash
# 自检
python cli.py doctor

# 房间与余额
python cli.py rooms
python cli.py balance --room YOUR_ROOM_CODE

# 临时压低阈值，触发一次真实告警（谨慎）
python cli.py balance --mail-threshold 8

# 一页报表
python cli.py report --days 5
python cli.py report --days 5 --json

# 趋势（只读本地库）
python cli.py trend --days 7

# 告警记录
python cli.py alerts --kind hourly_spike
python cli.py alerts --kind balance_repeat
python cli.py alerts --status deferred

# 日报 / 周报（不带 --send 只打印）
python cli.py summary daily --json
python cli.py summary weekly --send

# 邮件自检
python cli.py notify-test

# 常驻监控（正常 30 分钟，低余额 30 分钟）
python cli.py watch
python cli.py watch --interval 1800 --low-interval 1800

# 清理 90 天前数据
python cli.py maintenance --days 90
```

### 5.2 请求量参考

| 命令 | HTTP 请求 |
|---|---|
| `doctor` | 1（ping） |
| `rooms` | 1 |
| `balance` | 房间 id/type 已缓存 1；未缓存先 overview 再 detail，通常 2 |
| `report` | 通常 2（余额 + 趋势）；未固定电价时可能多 1 |
| `trend` / `alerts` / `maintenance` | 0 |
| `summary` | 1（查询余额后本地统计） |
| `notify-test` | 0（SMTP） |
| `probe` | 7（PRESETS） |
| `watch` | 默认两档均约 48 轮/天，实际请求量另计身份核对、电价和退避 |
| 日报 / 周报调度 | 0 额外（把下一次轮询提前到 22:00） |

---

## 6. 架构与调用链

```text
cli.py
  ├─ DezhiService (service.py)
  │    ├─ GatewayClient (client.py)          # HTTP / 重试 / 熔断 / 信封
  │    │    └─ Authenticator (auth.py)       # token 加载 / 103 刷新
  │    ├─ BalanceService (balance.py)        # 房间、余额、todayElectricUsed
  │    │    └─ stats.fetch_unit_price        # 固定电价或 24h 缓存
  │    ├─ ReadingStore (store.py)            # readings / alerts / meta / window_usage
  │    ├─ summary.py                         # 日报/周报口径与 22:00 调度
  │    └─ EmailNotifier (notify.py)
  ├─ AlertPolicy (alert.py)
  │    ├─ process(reading)                   # 两级余额 + 静默结算
  │    └─ check_spike(reading, rate)         # 短时高耗
  └─ stats.hourly_rate(store, ...)           # 本地两条读数差分
```

数据流：CLI → 服务 → HTTP 查询 → 解析为 `BalanceReading` → 落库 → 告警策略 →
输出 `ALERT/DEFER/CANCEL` → 按需发邮件 / webhook。

---

## 7. 核心模块与接口

### 7.1 `dezhi/config.py`

- `DEFAULTS`：全部默认值；
- `load_config(path=None)`：YAML + `.env` + 环境变量合并；
- `load_dotenv(path=None)`：极简 `.env` 解析；
- `get(cfg, "a.b", default)`：点路径取值。

### 7.2 `dezhi/client.py`

- `GatewayClient.request(method, path, *, params, data, json_body, need_auth=True, retries=None, raw=False)`；
- `get/post/ping`；
- `redact(token)`：只显示前 6 位；
- `RateLimiter`：进程内最小间隔；
- `CircuitBreaker`：连续 3 次基础设施失败 → 冷却 600s；
- 信封：`{"code":100,"msg":...,"data":...}`；`103` 未登录、`999` 参数错误；
- 业务错误不重试；`103` 只刷新/重放一次；429 退避 ≥60s 且只重试一次。

### 7.3 `dezhi/auth.py`

- `TokenStore`：Windows DPAPI；非 Windows 回退 0600 明文；
- `Authenticator.bootstrap()`：配置/env token > 本地缓存；
- `ensure()`：无 token 且无密码时抛出提示补充 token 的 `ApiError`；
- `login()`：仅 B 端账号密码；C 端不可用；
- `refresh()`：失败返回 `None`，由客户端抛 `AuthError`。

### 7.4 `dezhi/balance.py`

- `BalanceService.rooms()`：解析 `roomDetail` + `roomInfoList`，按 roomId 去重，
  用 address 回填 `full_name`；
- `BalanceService.resolve(target)` 要求通信编码、ID、类型唯一一致。缺少身份或出现冲突时直接失败。
- `BalanceService.balance(...)` 核对详情，必要时校验 overview。只有确认端点缺失时才尝试下一个参数齐备的端点。
- `BalanceService.parse(data)` 仅接受明确且唯一的人民币余额字段，拒绝离线、歧义、非有限值、应缴费用或电量。
  命中写入 `source_path`；失败抛 `ParseError` 并落盘；
- `to_decimal` / `dig` 工具函数。

### 7.5 `dezhi/stats.py`

- `fetch_unit_price(client, cfg, store, *, now=None)`：
  `stats.unit_price` 固定值优先（量化 4 位小数）；否则 `meta` 缓存 24h，再调接口；
- `hourly_rate(store, room_code, *, window_minutes=60, min_gap_minutes=20, max_gap_minutes=90)`：
  用最近两条读数计算 `(prev - curr) / gap_hours`，返回 `HourlyRate`；
- `fetch_trend(client, cfg, *, granularity="MONTH")`：返回按时间正序的
  `[{label, raw, kwh, fee}]`；
- `build_report(...)`：组装房间、余额、今日花费、速率、日均、可用天数、趋势；
- `format_trend(rows)`：终端表格 + 条形图。

### 7.6 `dezhi/alert.py`

- `AlertPolicy.process(reading) -> list[AlertDecision]`：
  ≤3 元时先接管（作废原两级挂起项），否则先结算静默挂起再判断余额；
- `AlertPolicy.check_spike(reading, rate) -> AlertDecision | None`；
- `AlertDecision` 字段：`status / reason / amount / threshold / kind / email / detail`；
- `status`：`ok / sent / deferred / cancelled / suppressed`；
- `kind`：`balance_low / balance_critical / balance_repeat / hourly_spike`；
- 3 元档每次命中即发，不受静默约束（**已无同金额去重与 `min_interval_hours`**）；
- `line()` 生成固定格式日志行，`message()` 生成中文文案。

### 7.7 `dezhi/store.py`

- 表：`readings`、`alerts`、`meta`；
- `save/history/last`；
- `daily_burn(room_code, days=7, *, now=None)`；
- `window_usage(room_code, start, end)`：相邻读数只累加余额下降部分，
  返回消费/样本数/覆盖时长，充值不产生负消费；
- `add_alert / mark_alert_sent / cancel_alert / last_sent_alert / pending_alert / alerts`；
- `meta_get / meta_set / meta_updated_at`；
- `purge(days=90, *, now=None, vacuum=True)`。

### 7.8 `dezhi/notify.py` / `dezhi/mailui.py`

- `EmailNotifier.readiness()`：检查 enabled / username / auth_code / recipients；
- `EmailNotifier.mask()`：日志脱敏（`1234***@qq.com`）；
- `EmailNotifier.send(subject, body, html=None, images=None)`：465 SMTPS 或 587 STARTTLS，
  `images` 为 `[(cid, png_bytes)]`，挂成 multipart/related；
- 模板（全部返回 `(subject, body, html)`，四级预警多一个 `images`）：
  `render_level_alert`（1–4 级 + 恢复）、`render_repeat`（≤3 元）、`render_spike`、
  `render_daily_summary`、`render_weekly_summary`、`render_auth_failure`、
  `render_self_test`、`render_alert`（旧两级兜底）；
- **视觉层只有 `mailui.py`**：设计令牌 + table 组件。改颜色 / 圆角 / 字号只改这里，
  不要在模板里写死色值；`_td()` 必须返回 `<tr><td>…</td></tr>`（裸 `<td>` 会被浏览器
  并进同一隐式行，整封邮件横向塌陷）；
- 纯文本与 HTML 由**同一份 rows** 渲染；只改 HTML 不改 rows 会让纯文本丢字段，
  `scripts/check_email_compat.py` 会逐封比对可见数值；
- 预览与截图：`python scripts/preview_emails.py` → `dist/preview/*.preview.html`；
  `python scripts/screenshot_emails.py` → `dist/shots/*-desktop.png|*-mobile.png`；
  `python scripts/check_email_compat.py dist/preview` 做静态兼容性检查；
- `notify-test` 是唯一显示完整收发地址的命令。

### 7.9 `dezhi/service.py`

- `DezhiService(cfg=None)`：组装 client / auth / balance / store；
- `balance(...)`：查询余额，按需取电价并落库；
- `report(...)`：查询 + 组装报表；
- `trend(room_code, days=7)`：本地日均、可用天数、`daily_burn_text`；
- `default_room()` / `notifier`。

### 7.10 `dezhi/probe.py`

- `PRESETS`：7 个已知 C/B 端点；
- `probe_one / probe_many / summarize`；
- verdict：`mapped / auth_required / missing / error / transport`；
- `103` 不具备路径判别力，`999` 反而说明端点存在。

### 7.11 `dezhi/summary.py`

- `window(store, room_code, start, end)`：包装 `store.window_usage`，按 75% 覆盖率
  判定 `sufficient`；
- `build_daily_summary(...)`：最近 24h、前 24h、近 7 天日均（JSON 保留）与
  可用小时（天数）；邮件正文只展示最近/前 24h 与可用时长；
- `build_weekly_summary(...)`：滚动 7 天 vs 前 7 天、环比、每日平均；
- `estimate_runtime(balance, avg_daily)`：返回 `(days, hours)`，两者由同一
  未舍入比值换算；`format_runtime(...)` 统一输出 `16.8 小时（0.7 天）`；
- `daily_due / weekly_due / due_summaries / next_summary_wake / mark_sent`：
  22:00 调度、按天 / ISO 周去重；
- `repeat_context(...)`：3 元提醒邮件需要的自适应采样窗口（30 分钟轮询 → 65 分钟窗口）与可用时间。

### 7.12 `dezhi/models.py` / `errors.py`

- `Room`、`BalanceReading`（`today_spend` 属性）；
- `BalanceReading.is_low` 硬编码 10 元，**不要用它替代告警策略**；
- 异常：`DezhiError / TransportError / ApiError / AuthError / ParamError /
  EndpointNotFound / ParseError / CircuitOpenError / NotifyError`。

---

## 8. SQLite 数据模型

```sql
readings(
  id, room_code, room_name, amount, unit, status, endpoint, source_path,
  fetched_at, UNIQUE(room_code, fetched_at)
)

alerts(
  id, room_code, amount, status, reason, kind, detail, created_at, sent_at
)

meta(
  key PRIMARY KEY, value, updated_at
)
```

约定：

- 新写入统一东八区、秒级 ISO 字符串，旧库带偏移的时间按 `julianday` 比较；
- 同房间同秒原位更新，保留 ID，异值另存 `reading_conflicts`；
- `alerts.status` 为 `sent | deferred | cancelled`。`sent` 表示已触发，`alert_delivery` 记录渠道结果，`summary_delivery` 记录汇总提交状态；
- `alerts.kind`：`balance_low | balance_critical | balance_repeat | hourly_spike`；
- `alerts.detail` 为 JSON（高耗速率、间隔、窗口）；
- 老库迁移顺序必须是：建表 → `PRAGMA` 补列 → 建索引；
- `purge` 保留 `deferred`，删除后执行 `VACUUM`。

---

## 9. 告警与统计口径

内置默认使用下述传统规则。复制配置模板时 `alert.levels.enabled=true`，四级预警接管传统规则，触发线为 3、1、0.30、0 元，恢复线 5 元。高耗独立，`notify.channels: ["log"]` 时不投递外部通道。


### 9.1 余额两级

| 条件 | kind | 行为 |
|---|---|---|
| `amount > threshold` | — | 不告警 |
| `amount <= threshold` | `balance_low` | 写 `ALERT`，仅日志 |
| `amount <= mail_threshold` | `balance_critical` | 写 `ALERT` + 邮件 |
| `amount <= repeat.threshold` | `balance_repeat` | 写 `ALERT` + 邮件，每次命中即发 |

- **邮件发送的速率 / 数量上限已全部取消**（1.5.0）：不做同金额去重、不设最小间隔、
  不设冷却；配置里残留 `min_interval_hours` / `repeat.interval_minutes` /
  `spike.cooldown_hours` / `levels.repeat_interval_minutes` 会被静默忽略，不再抛错；
- 每次读数命中阈值就记一条、发一封；10 元预警不会挡住 5 元邮件（按 `kind` 独立）；
- ≤3 元时由 `balance_repeat` 接管，不再单独触发 5 元/10 元档；
  原两级挂起项标记 `cancelled(reason=superseded_by_repeat)`；
- 3 元档默认突破静默；回升到 >3 元后恢复原两级；
- 静默期余额告警写 `deferred`，结束后首次运行补记；
- 补记时余额已恢复 → `cancelled(reason=recharged)`；
- 补记优先 `balance_critical`，其余挂起项 `superseded`。

### 9.2 短时高耗

- 速率 `rate > threshold`（严格大于）才触发；
- **无冷却**（原 `cooldown_hours` 已移除），每次超阈值都发；
- 默认 `ignore_quiet_hours: true`；
- `rate.usable` 为 false（`too_close / stale / recharge / insufficient_data`）时不告警；
- 与余额告警按 `kind` 独立，不互相遮挡。

### 9.3 统计口径

| 指标 | 公式 | 来源 |
|---|---|---|
| 今日已花费 | `todayElectricUsed × 电价` | 平台字段 + 固定/缓存电价 |
| 最近一小时 | `(上条余额 − 当前余额) / 实际间隔小时数` | 本地两条读数 |
| 每日趋势 | `deviceElectricTrending(MONTH)` | 平台按日 |
| 日均消耗 | 有效区间消费 / 实际覆盖天数（历史回测另保留首尾对照） | `readings` 表 |
| 窗口消费 | 有效相邻读数按窗口重合秒数分摊，充值、断档、坏点两侧不计覆盖 | `store.window_usage()` |
| 日报 | 最近 24h、前 24h、可用小时（天数）；JSON 另含近 7 天日均 | 本地读数，22:00 |
| 周报 | 滚动 7 天 vs 前 7 天、环比、每日平均 | 本地读数，周日 22:00 |

`hourly_rate` 的边界：

- `gap < min_gap_minutes` → `too_close`；
- `gap > max_gap_minutes` → `stale`；
- `delta <= 0` → `recharge`（余额持平也归入此状态，属于展示语义偏宽）；
- 其余 → `ok`，速率量化到 0.01。

`daily_burn`：

- 只统计 `now - days` 窗口内读数；
- 少于 2 条 → `None`；
- 充值/余额上升 → 返回 `0`；
- `days <= 0` 抛 `ValueError`。

### 9.4 Token 失效提醒

- 仅 `watch` 主动通知：捕获 `AuthError`（103）后调用
  `cli.notify_auth_failure()`，发邮件 + 配置的 webhook；
- 不写 `alerts` 表，不参与余额告警去重；
- 每次失效均可提醒。`alert:auth_failure:last_notified` 仅记录最近通道受理时间，查询恢复后清除。
- 邮件未就绪且无 webhook 时只写日志，`watch` 不退出；
- 一次性命令遇到 103 仍由 `main()` 输出提示并以退出码 1 结束。

---

## 10. 接口与端点

网关：

```text
base_url = https://dm.example-electric.com    # 主机根，不带 /api
C 端前缀 = /api/applet/**
B 端前缀 = /api/web/**
鉴权头 = token: <token>
信封 = {"code":100,"msg":"请求成功","data":...,"success":true}
```

| 用途 | Method | Path | 参数 |
|---|---|---|---|
| 房间列表 | GET | `api/applet/user/bill/overview` | 无 |
| 余额卡片 | GET | `api/applet/user/bill/roomOverviewDetail` | `roomId`, `roomType` |
| 设备余额 | GET | `api/applet/user/bill/deviceBalance` | `deviceId` |
| 电价 | GET | `api/applet/user/bill/getElectricUnitPrice` | `roomId`, `roomType` |
| 趋势 | GET | `api/applet/user/bill/deviceElectricTrending` | `roomId`, `roomType`, `timeGranularity=DAY/MONTH/YEAR` |

关键字段：

- 页面「编码」= `communicationCode`，**不是** `electricNumber`；
- 名称 = `deviceName`；
- 余额 = `chargeTypeDetail.balance`；
- 今日用电 = `chargeTypeDetail.todayElectricUsed`。

错误码：`100` 成功、`103` 未登录、`999` 参数错误。

---

## 11. 测试与验收

```bash
python -m pytest -q
python scripts/acceptance.py
python scripts/acceptance.py --online
```

- 单测覆盖解析、告警、3 元高频、日报/周报、静默、邮件、统计、
  可用时长边界（含 docs/14 九项缺陷回归）、邮件字段完整性、429、熔断、迁移、清理；
- `acceptance.py` 公开离线模式跳过缺失的私有资料，`--strict` 要求两份资料均存在；
- `acceptance.py --online`：在离线项之外追加 4 项真实接口检查（需 token；P1-2 需要配置房间编码）；
- `P0-4` 为人工比对项，`P4-6` 为 24h 观察项；
- 公开仓库没有真实 token 时，在线项会 SKIP，不是失败。

---

## 12. Docker

### 12.1 镜像与产物（2026-12-13 实际状态）

采集服务与 Web 看板独立部署，共用 `dezhi-state`。

| 服务 | 镜像:标签 | 构建来源 | 状态 | 产物 |
|---|---|---|---|---|
| dezhi | `dezhi-electricity:1.8.3-dashboard-private` | `Dockerfile.private` | **当前运行** | `dist/dezhi-electricity-1.8.3-dashboard-private.tar` |
| dezhi | `dezhi-electricity:1.8.2-dashboard-private` | `Dockerfile.private` | 上一版 | 本地镜像 |
| dezhi-web | `dezhi-electricity-web:1.8.3-dashboard` | `Dockerfile.web` | **当前运行**，只读挂载数据卷 | 本地镜像 |
| dezhi | `dezhi-electricity:1.2.2` | `Dockerfile` | 最新公开版（Release `v1.2.2`） | `dist/dezhi-electricity-1.2.2.tar` |

> 具体镜像 ID、tar 大小、SHA256 一律以 `dist/IMAGE-MANIFEST.md` 的「本机运行镜像」节为准，
> 不要在本文件里抄写哈希——每次构建都会变，抄一次就过期一次。

- 采集服务的公开和私有镜像均为 `linux/amd64`、运行用户 `dezhi`（UID 1000）、入口 `python cli.py`、
  默认 `watch --interval 1800`；
- `docker save` 产物为 OCI 归档（顶层 `index.json` + `blobs/`），目标机建议 Docker 25+；
  本机用 Docker 29.10.1 验证过 `docker load`；
- 公开镜像 `1.2.2` 已作为 GitHub Release `v1.2.2` 的资产发布（tar + `.sha256`）；
- 旧 `1.3.3-private` / `1.3.2-private` / `1.3.1-private` / `1.3.0-private` / `1.2.2-private`
  / `1.2.1` / `1.2.1-private` / `1.2.0` / `1.2.0-private` / `1.1.0-private` 仅保留在本机用于回滚，不再更新；
- 本机清单：`dist/IMAGE-MANIFEST.md`（含镜像 ID、哈希、构建参数；`dist/` 已 gitignore）；
- **公开镜像只含代码与 `config.example.yaml`，不含任何真实配置/凭证**；
- **私有镜像含真实房间、QQ 邮箱授权码、收件人与 token**：仅限本人离线使用，
  严禁 `docker push`、上传 GitHub/Gitee/镜像仓库/公开网盘链接。

### 12.2 构建

```powershell
# 公开镜像：不含本机配置，默认标签 dezhi-electricity:1.8.3
.\scripts\build-image.ps1 -Tag dezhi-electricity:1.8.3

# 私有镜像：白名单打入 config.yaml / .env，可选解密 token，自动导出 tar
# .env 已含 DEZHI_TOKEN 时不要加 -IncludeToken（DPAPI 密文解不出会让构建中断）
.\scripts\build-private-image.ps1 -Tag dezhi-electricity:1.8.3-dashboard-private

# Web 看板独立构建
docker build -f Dockerfile.web -t dezhi-electricity-web:1.8.3-dashboard .
```

构建参数与依赖：

- 构建机：Docker Desktop 4.102.0 / Engine 29.10.1，Linux 容器模式，`linux/amd64`；
- **必须用 PowerShell 7（`pwsh`）执行脚本**：Windows PowerShell 5.1 按 ANSI 读取
  UTF-8 无 BOM 脚本，中文会变乱码并报解析错误；
- **`docker` 可能不在 PATH**：先执行
  `$env:PATH = "$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin;$env:PATH"`；
- 基础镜像：`python:3.12-slim`
  （digest `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`）；
- 公开镜像：上下文为仓库根目录，`--build-arg` 无，`.dockerignore` 排除本机配置；
- 私有镜像：上下文为 `dist/private-context-<随机值>`，白名单 `cli.py` / `dezhi/` /
  `requirements.txt` / `config.yaml` / `.env`，构建后自动删除暂存目录；
- `-IncludeToken`：从 `.state/token.json` 解出明文 token 写入镜像内 `.env`；
- Python 依赖：`requirements.txt`，`pip install --no-cache-dir`；私有 Dockerfile
  默认 `PIP_INDEX_URL=https://pypi.org/simple`，可用 `-PipIndexUrl` 覆盖；
- 交叉架构：`-Platform linux/arm64`；构建机缺少 QEMU 时自检会告警，但仍会导出 tar。

### 12.3 跨机导入与运行

公开镜像（从 GitHub Release 下载，只有代码与示例配置，必须用环境变量注入个人配置）：

```powershell
docker load -i .\dezhi-electricity-1.2.2.tar
docker run -d --name dezhi-electricity --restart unless-stopped `
  -e TZ=Asia/Shanghai `
  -e DEZHI_TOKEN="<你的 token>" `
  -e DEZHI_ROOM_CODE="<房间编码>" `
  -e DEZHI_ROOM_ID="<roomId>" `
  -e DEZHI_ROOM_TYPE=PROPERTY `
  -e DEZHI_SMTP_USER="<发件 QQ 邮箱>" `
  -e DEZHI_SMTP_AUTH_CODE="<QQ 授权码>" `
  -e DEZHI_MAIL_TO="<收件人>" `
  -v dezhi-state:/app/.state `
  dezhi-electricity:1.2.2
```

私有镜像（内置本机配置）：

```powershell
# 版本号换成实际构建的标签：当前运行为 1.3.3-private
docker load -i .\dist\dezhi-electricity-1.3.3-private.tar
docker run --rm dezhi-electricity:1.3.3-private doctor

docker run -d --name dezhi-electricity --restart unless-stopped `
  -e TZ=Asia/Shanghai `
  -v dezhi-state:/app/.state `
  dezhi-electricity:1.3.3-private

docker logs -f --tail 100 dezhi-electricity
```

- `watch` 启动后会立即查询一次，随后每 30 分钟一次（默认值，可通过 `--interval` 任意调低，
  1.8.0 起不设下限）；
- `doctor` 的「本地 token」显示 `(无缓存)` 属正常：token 来自镜像内 `.env` 或 `-e`；
- token 过期（`AuthError [103]`）时：`docker rm -f dezhi-electricity`，
  重新 `docker run` 并加 `-e DEZHI_TOKEN=...`，或重新构建私有镜像；
- `.state` 必须挂载命名卷 `dezhi-state`；镜像本身不含 `readings.db`；
- 从旧版本升级时复用原卷，按 `docs/09-私有镜像打包与导入.md` 第 7.4 节操作，
  不要删除 `dezhi-state`。

---

## 13. 已知的坑与规避建议

1. **token 不能自动续期**  
   C 端没有密码登录。`AuthError [103]` 时只能重新获取 token；`doctor` 的年龄提示不是失效判据。

2. **`login` 不是 C 端登录**  
   `login` 走 B 端账号密码，C 端不可用；不要把它当作 token 失效的修复手段。

3. **103 只刷新一次**  
   `refresh()` 失败返回 `None`，客户端抛 `AuthError`；不要改成循环重登，否则会触发风控。

4. **业务错误不要重试**  
   `999` 等业务错误直接抛出；只有网络异常、5xx、429 才退避。

5. **平台的 2 小时桶是累计值**  
   不能把平台 2h 桶当完整窗口算速率；「最近一小时」必须用本地两条读数差分。

6. **间隔边界**  
   两条读数间隔 <20 或 >90 分钟时返回 `too_close/stale`，不要降级成 0；
   `window_minutes` 当前主要是配置说明，实际计算用最近两条与 gap 边界。

7. **余额持平显示 `recharge`**  
   `delta <= 0` 都归 `recharge`；这是展示语义偏宽，不影响告警。不要据此判断「发生了充值」。

8. **`is_low` 不是告警判据**  
   `BalanceReading.is_low` 硬编码 10 元；实际阈值以 `AlertPolicy` 和配置为准。

9. **房间身份须唯一一致**
   `resolve()` 不允许按房间名称或电表号代替通信编码。目标不唯一、冲突或缺失时拒绝入库。

10. **`communicationCode` ≠ `electricNumber`**  
    页面「编码」是 `communicationCode`；`electricNumber` 是电表号。不要互换。

11. **SQLite 迁移顺序**  
    老库必须先 `ALTER TABLE` 补 `kind/detail`，再建 `idx_alerts_kind`；顺序反了会启动失败。

12. **同秒读数保留冲突证据**
    同一房间同秒的主记录保留原 ID 和最后一次读数，差异记入 `reading_conflicts`。
    高耗速率依赖两条不同时间的读数，测试/巡检时不要连续快速查询。

13. **`daily_burn` 窗口**  
    只统计最近 N 天；样本不足返回 `None`；充值返回 0；`days <= 0` 抛错。

14. **`maintenance --days 0` 是清空**  
    会删除所有早于当前时刻的读数和已结束告警；不要在生产库随手执行。

15. **静默时段解析失败会降级为「不静默」**  
    `"25:00-07:00"` 之类非法值只记 warning，不阻断运行；跨零点写法需要 `start > end`。

16. **高耗与余额告警按 `kind` 独立**  
    不要用一个全局 `last_sent` 做去重，否则 10 元预警会挡住 5 元邮件。

17. **邮件 587 要显式关闭 SSL**  
    `smtp_port: 587` 时必须 `use_ssl: false`（或 `DEZHI_SMTP_USE_SSL=false`），
    否则会尝试 SMTPS 连接失败。

18. **QQ 邮箱用授权码，不是登录密码**  
    `DEZHI_SMTP_AUTH_CODE` 是授权码；认证失败会单独提示，不要改成密码。

19. **`.env` 不支持行内注释**  
    值后面的 `# 注释` 会被当成值的一部分；注释必须单独占一行。

20. **邮件地址日志脱敏**  
    `doctor` / `watch` / 发送日志只显示 `1234***@qq.com`；只有 `notify-test` 显示完整地址。

21. **`report` 紧跟 `balance` 会显示 `too_close`**  
    两条读数间隔太短，属预期；稍后再测即可。

22. **固定电价与接口电价**  
    `stats.unit_price` 非空时完全不请求电价接口，并量化为 4 位小数；留空才走 24h 缓存。
    电价接口失败只让今日花费为 `None`，不阻断余额查询。

23. **`today_spend` 可能为 `None`**  
    `today_kwh` 或 `unit_price` 任一缺失就返回 `None`；不要当成 0 元。

24. **请求次数无上限**（1.8.0）  
    房间 id/type 缓存后 `balance` 1 请求；轮询间隔由 `watch.interval_minutes` / `--interval`
    决定，**不设下限**（`watch.min_interval_seconds` 默认 0）。日请求次数不受任何约束。
    未缓存会变 2 请求；`probe` 是 7 请求；不要并发。

25. **`watch` 下限可配置**
    `watch.min_interval_seconds` 默认 0，设置正值后，汇总唤醒也遵守这个下限。避免叠加外部调度。

26. **公开仓库已脱敏**  
    `tests` / docs 使用 `YOUR_ROOM_CODE`、`TEST000000001` 等占位符；
    不要重新写入真实房间、地址、token、邮箱。`config.yaml`、`.env`、`.state/` 已被 gitignore。

27. **`acceptance.py` 在线房间来自配置**  
    公开克隆没有真实 `room.code` 时，P1-2 会 SKIP；不要把真实编码写回脚本。

28. **导出 tar 是 OCI 归档**  
    `docker save` 产物以 `index.json` + `blobs/` 开头；目标机建议 Docker 25+。
    老版本 Docker 可能不识别，先升级再 `docker load`。

29. **私有镜像 token 是快照**  
    镜像内置 token 会过期。`AuthError [103]` 时用 `-e DEZHI_TOKEN=...` 重建容器，
    或重新执行 `build-private-image.ps1 -IncludeToken`；`doctor` 显示「(无缓存)」属正常。

30. **私有镜像默认 linux/amd64**  
    ARM 目标机会报 `exec format error`；在原电脑用 `-Platform linux/arm64` 重建，
    或换 x86_64 机器运行。

31. **`watch` 启动即查询一次**  
    启动后不要马上再跑 `balance` / `report`，否则会增加请求，并让 `report` 显示 `too_close`。

32. **3 元档突破静默**  
    `balance_repeat` 默认夜间照发，且接管期间不再单独触发 5 元/10 元档；
    原两级挂起项会被标记 `cancelled(reason=superseded_by_repeat)`，不要当成异常。

33. **日报/周报依赖 `watch` 常驻**  
    只用 WorkBuddy 定时跑 `balance` 不会发送日报/周报；轮询间隔默认 30 分钟且不设下限
    （1.8.0 起 `watch.min_interval_seconds=0`）；需要完整行为时改用 `watch`，不要与外部定时叠加。

34. **汇总覆盖率门槛 75%**  
    日报 24h 需覆盖 ≥18h，周报 7d 需覆盖 ≥126h；不足时邮件写“数据不足”，
    不会输出误导性的完整周期数字。

35. **`summary` 手动命令会新增读数**  
    紧接着跑 `report` 可能显示 `too_close`，属预期；`--send` 不写自动调度去重键。

36. **频率下限已取消**（1.8.0）  
    原 `max(300, normal)` / `max(1800, low)` 硬下限已移除，改为读 `watch.min_interval_seconds`
    （默认 0 = 无限制）。**日请求次数与 QQ 邮件发送条数均不受任何上限约束**。
    代价：高频轮询可能触发平台风控（token 返回 103），届时是「查不到」而非「查更多」。
    需要自我保护时把 `min_interval_seconds` 设成 300 / 1800 即可恢复。

37. **代码与运行镜像已同步到 1.3.3**  
    2026-12-09 15:10 构建 `dezhi-electricity:1.3.3-private` 并完成切换
    （`docker rm -f` 旧容器 → `docker compose up -d`，复用命名卷 `dezhi-state`）；
    升级前对卷内库做 `VACUUM INTO` 快照并导出到
    `dist/backup-2026-12-09-pre-1.3.3/`（含 `pre-state.json` 基线哈希）。
    升级后自检：`python scripts/verify-upgrade.py --baseline <pre-state.json>`
    （C1 容器/C3 卷/C2 版本/C4 integrity/C5 历史哈希/C6 新鲜度/C7 邮件字段）。
    回滚：把 `docker-compose.yaml` 的 image 改回 `1.3.2-private` 后 `docker compose up -d`。

38. **YAML 里的 `at` 必须加引号**  
    `at: "22:00"`；裸写 `22:00` 会被 YAML 解析成数字，`_parse_at` 会把它当非法时间忽略。

39. **构建脚本必须用 PowerShell 7**  
    Windows PowerShell 5.1 按 ANSI 读取 UTF-8 无 BOM 脚本，中文会变乱码并报
    `Unexpected token`。用 `pwsh -NoProfile -ExecutionPolicy Bypass -File ...` 执行。

40. **`docker` 可能不在 PATH**  
    Docker Desktop 安装后不一定把 `resources\bin` 加入 PATH。脚本内有回退路径；
    手动执行前先临时加入 PATH，或使用完整路径
    `%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin\docker.exe`。

41. **公开镜像不含任何配置**  
    GitHub Release 里的镜像只有 `config.example.yaml`，直接运行会缺 token/房间；
    必须用 `-e DEZHI_*` 注入。含个人配置的私有镜像只允许本地保存，绝不发布。

42. **Token 失效提醒不等于自动恢复**  
    `watch` 收到 `103` 时每次均可按 `alert.auth_failure` 发提醒。受理时间记录在 `meta` 表 `alert:auth_failure:last_notified`，
    查询成功后自动清空。邮件未就绪且未配 webhook 时只有日志，不要据此认为告警失效。

43. **日报 / 周报按天 / ISO 周去重，不要再放开**（1.8.1）
    1.5.0 为取消告警邮件上限，把 `daily_due` / `weekly_due` 的去重判定整行删了，
    属于误伤——日报是定时任务，语义本就是「到点一封」。2026-12-10 线上 60 秒轮询下
    一晚连发 120 封。自动调度现在使用 `start_summary` 与 `advance_summary`。构建租约 15 分钟，提交未知或部分受理禁止自动重投。
    **只读 `meta_get` 挡不住多进程**：两个容器挂同一个卷会同时读到「还没发」然后各发一封。
    改这块时先跑 `python scripts/verify_daily_once.py`（5 轮 × 8 进程并发断言）。
    告警类邮件（余额 / 高耗 / levels / repeat / token 失效）**仍无任何数量上限**，别顺手一起改。

44. **验收用的临时容器用完必须 `docker rm`**（1.8.1 事故来源）
    2026-12-10 发现 `suspicious_elion`（`watch --interval 60`，`restart=no`，
    Docker 随机名）与主容器共用 `dezhi-state` 卷跑了 11 小时：每轮各发一封日报，
    还把读数密度从 30 分钟拉到 1 分钟，污染 `sample_interval_minutes()` 的实测间隔
    与「数据充分」判定。1.8.0 把 `min_interval_seconds` 默认改成 0 之后 60 秒真正生效
    （原会被抬到 300 秒），    所以它不再是「无害残留」。
    已 `docker stop`——它带 `--rm`，停止即自动销毁（`docker events` 可见 `stop → die → destroy`），
    无需再 `docker rm`。**`docker ps -a` 定期看一眼**，别只查 `docker ps`。

---

## 14. 开发约定与 Agent 操作规则

- 修改前先跑 `python -m pytest -q`；修改后至少跑一次全量测试。
- 涉及用户可见行为时，同步更新 `CHANGELOG.md`、README 或 `docs/`。
- 修改 SQLite 结构时，保持「建表 → 补列 → 建索引」顺序。
- 新增告警类型时，保留 `kind` 独立去重语义，并补 `tests/test_alert.py` / `test_spike.py`。
- 新增统计指标时，先写清单测口径，再改 CLI 展示。
- 不要提交：`config.yaml`、`.env`、`.state/`、`dist/`、`*.tar`。
- 私有镜像 tar 只允许本地保存；严禁 `docker push`、上传 GitHub/Gitee/镜像仓库/公开网盘。
- 请求频率与邮件条数无上限（1.8.0）；需要自我保护时用 `watch.min_interval_seconds`。
- 不要改 `communicationCode` 的语义；不要把业务错误加入重试。
- 不要在日志中打印完整 token、授权码或邮箱地址。
- 公开仓库提交前做一次敏感信息扫描：房间编码、roomId、deviceId、地址、邮箱、
  token、本机路径、私有 IP。
- 发版流程：更新 `__version__` 与 CHANGELOG → 跑全量测试 → 构建公开镜像并
  `docker save` → 推送 `main` → `gh release create <tag>` 上传 tar 与 `.sha256`；
  私有镜像绝不进入 Release。
- 完成任务前建议执行：

```bash
python -m pytest -q
python scripts/acceptance.py
python cli.py doctor
```

---

## 15. 排障速查

| 现象 | 原因 | 处理 |
|---|---|---|
| `AuthError [103]` | token 失效 | `watch` 已发提醒；重新获取并更新 `DEZHI_TOKEN`；无法自动续期 |
| `token 失效提醒未发送：...` | 邮件未就绪且无 webhook | 补 `.env` 或配置 `alert.webhook`；节流键见 §9.4 |
| `TransportError` / `ConnectionError` | 网络/代理/网关抖动 | 恢复网络；连续 3 次失败会熔断 600s |
| `CircuitOpenError` | 熔断中 | 等冷却或重启进程（熔断是内存态） |
| `ParseError` | 接口改版 | 看 `.state/failed/`，调 `parse.amount_paths` |
| 余额低但不告警 | 模式、静默或通道不可用 | `doctor` 确认策略，`alerts` 核对各通道结果 |
| 静默期没收到提醒 | 正常行为 | 次日补记；`alerts --status deferred` |
| 早上收到「已撤销」 | 夜间充值 | 预期，不补发过期提醒 |
| 邮件未就绪 | 缺账号/授权码/收件人 | `doctor` 看 `notify.email`，补 `.env` |
| SMTP 认证失败 | 用了登录密码 | 改用 QQ 邮箱授权码 |
| 587 连接失败 | 仍走 SSL | `use_ssl: false` / `DEZHI_SMTP_USE_SSL=false` |
| `report` 最近一小时 `too_close` | 两条读数间隔 <20 分钟 | 稍后再测 |
| 高耗不触发 | 速率 ≤4、间隔越界或冷却中 | 查 `alerts --kind hourly_spike` 与配置 |

---

## 16. 明确不做

- 自动充值 / 代充 / 套现；
- 多账号、多学校、遍历 `roomCode`；
- 对外查询 API / SaaS；
- 绕过验证码、破解签名、绕过风控；
- 面向公网的 Web 服务、网页写入和房间切换；
- 系统计划任务脚本（调度由外部自动化承担）。

---

## 17. 相关文档

| 文件 | 内容 |
|---|---|
| `README.md` | 对外介绍、安装、配置、示例 |
| `docs/00-交接文档.md` | 进度、上下文、已知问题 |
| `docs/04-验收标准.md` | P0–P6 验收基线与 AC 清单 |
| `docs/05-端点结论.md` | 端点、参数、字段结论 |
| `docs/07-运维手册.md` | 告警行为、邮件、清理、排障 |
| `docs/08-验收报告.md` | 验收与冒烟记录 |
| `docs/09-私有镜像打包与导入.md` | 内置本机配置的私有镜像打包、导入、运行与验证 |
| `docs/10-电费监控增强-实施计划.md` | 3 元提醒、动态轮询、日报/周报的计划与实施结果 |
| `docs/11-计算逻辑审查报告.md` | 计算口径、告警投递与 3 元提醒的风险审查 |
| `docs/12-3元告警预计可用时长优化建议.md` | 3 元告警预计可用时长的偏差分析与优化算法 |
| `scripts/backtest_runtime.py` | 预计可用时长新旧口径滚动回测（MAE/MAPE/保守覆盖率） |
| `dist/IMAGE-MANIFEST.md` | 本机镜像清单（镜像 ID、哈希、构建参数；gitignore，不入库） |
| `CHANGELOG.md` | 版本变更 |

> 公开下载：GitHub Releases
> <https://github.com/xaing404/dezhi-power-monitor/releases>（公开镜像 tar 与 SHA256）。
