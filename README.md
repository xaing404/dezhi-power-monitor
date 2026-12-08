# dezhi-power-monitor

> 德智用电小程序宿舍电费余额监控与告警工具：余额查询、两级阈值告警、短时高耗检测、
> 每日趋势、QQ 邮箱通知，全部配置化，可本机运行或 Docker 部署。

> **示例说明**：仓库中的房间编码、roomId、设备 ID、姓名/地址、邮箱、token、本机路径
> 均已脱敏为占位符（如 `YOUR_ROOM_CODE`）。使用前请替换为你本人账号的真实值，
> 且不要把 `config.yaml`、`.env`、`.state/` 提交到版本库。

---

## 1. 项目用途

本项目用于查询微信小程序「德智用电」中**本人账号有权访问的宿舍**剩余电费，并提供：

- 单次余额查询与常驻巡检；
- 余额两级告警：10 元写日志、5 元发邮件；
- 最近一小时费用速率过高告警；
- 今日已花费、每日用电趋势、可用天数；
- 一键报表与告警记录查询。

**合规边界**：仅查询本人账号有权访问的房间；禁止遍历 `roomCode`、禁止使用他人 token；
不得用于代充、套现、对外提供查询 API。逆向与抓包仅用于个人学习研究，
对外提供服务需取得厂商或学校书面授权。

---

## 2. 功能特性

### 2.1 查询与统计

| 功能 | 说明 |
|---|---|
| 余额查询 | `balance`，房间三要素缓存后每次 1 次请求，否则 2 次 |
| 房间列表 | `rooms`，返回房间编码、名称、roomId、roomType |
| 三层解析 | L1 显式路径 → L2 语义键名 → L3 数值兜底，命中路径写入 `source_path` |
| 解析失败保护 | 抛 `ParseError`，原始响应脱敏落盘到 `.state/failed/`，不会把失败当 0 元 |
| 今日已花费 | `todayElectricUsed × 电价`，费用保留 2 位小数 |
| 电价 | 支持 `stats.unit_price` 固定电价（如 `0.5500`）；留空则调用接口并缓存 24h |
| 每日趋势 | `deviceElectricTrending(MONTH)`，按日返回 kWh 与费用 |
| 一页报表 | `report`：余额、今日花费、最近一小时、日均、可用天数、趋势 |
| 报表 JSON | `report --json`，便于二次处理 |
| 余额趋势 | `trend`：日均消耗、可用天数、样本数、`daily_burn_text` |

### 2.2 告警与通知

| 功能 | 说明 |
|---|---|
| 两级余额告警 | ≤10 元写 `ALERT`（仅日志）；≤5 元写 `ALERT` 并发邮件；两级独立去重 |
| 告警去重 | 同类别同金额只记一次，判据在 SQLite，重启进程仍生效 |
| 最小间隔 | 同类别金额变化也受 `min_interval_hours`（默认 6h）限制 |
| 静默时段 | 默认 23:00–07:00；余额告警挂起 `DEFER`，次日补记；夜间充值则撤销 |
| 短时高耗 | 最近 1 小时速率 >4 元/小时触发；冷却 2h；默认突破静默 |
| 速率保护 | 两条读数间隔 <20 或 >90 分钟返回 `too_close/stale`，不猜 |
| 邮件通知 | QQ 邮箱 SMTP，465 SSL / 587 STARTTLS；授权码认证失败单独提示 |
| 邮件脱敏 | `doctor`、`watch`、发送日志只显示 `1234***@qq.com`；仅 `notify-test` 显示完整收发地址 |
| Webhook（可选） | 企业微信、钉钉、Server酱、通用 JSON |
| 每日汇总邮件 | 配置项 `stats.daily_summary.enabled`，默认关闭 |

### 2.3 存储与运维

| 功能 | 说明 |
|---|---|
| SQLite 存储 | `readings`、`alerts(kind/detail)`、`meta` 三表，老库自动补列迁移 |
| 告警查询 | `alerts`，支持 `--kind` / `--status` / `--room` / `--limit` |
| 数据清理 | `maintenance --days 90`，保留 `deferred` 告警 |
| 健康自检 | `doctor`：连通性、配置、token 年龄、告警策略、邮件就绪度 |
| 端点探测 | `probe`，区分 404 / 999 / 103 |
| Docker 交付 | Dockerfile、compose、`.env.example`、构建脚本 |

---

## 3. 目录结构

```text
dezhi-power-monitor/
├── cli.py                     命令行入口
├── config.example.yaml        配置模板（复制为 config.yaml）
├── .env.example               环境变量模板（复制为 .env）
├── requirements.txt
├── Dockerfile
├── .dockerignore
├── docker-compose.yaml
├── scripts/
│   ├── acceptance.py          一键验收（PASS/FAIL/SKIP）
│   └── build-image.ps1        Docker 构建脚本
├── dezhi/
│   ├── client.py              HTTP：信封、限流、重试、429、熔断、103 重放
│   ├── auth.py                token 生命周期、DPAPI 加密存储
│   ├── secure.py              Windows DPAPI 封装
│   ├── balance.py             余额查询 + 三层解析 + 失败落盘
│   ├── stats.py               今日花费 / 最近一小时 / 每日趋势 / 报表
│   ├── notify.py              SMTP 邮件与告警/日报渲染
│   ├── alert.py               两级余额 + 高耗 + 去重 + 静默
│   ├── store.py               readings / alerts / meta 三表
│   ├── models.py              Room / BalanceReading
│   ├── probe.py               端点探测
│   ├── service.py             对外统一入口
│   ├── config.py              默认配置 + YAML + .env + 环境变量
│   └── errors.py              异常体系
├── tests/                     116 个用例，7 份结构 fixture
├── docs/                      调研、方案、抓包、验收、运维文档
└── recon/                     小程序解包、抓包与代理辅助脚本
```

---

## 4. 环境依赖

- Python **3.10+**（本机验证使用 3.13）
- 依赖：

```bash
python -m pip install -r requirements.txt
```

`requirements.txt` 包含 `requests`、`PyYAML`、`pytest`，以及可选的 `pycryptodome`。

Windows 下 token 使用 DPAPI 加密；其他平台若 DPAPI 不可用，会以权限 `0600` 的明文
文件保存，请注意磁盘安全。

---

## 5. 安装与快速开始

```bash
git clone https://github.com/xaing404/dezhi-power-monitor.git
cd dezhi-power-monitor
python -m pip install -r requirements.txt

# 1. 复制配置模板
cp config.example.yaml config.yaml       # Windows: copy config.example.yaml config.yaml
cp .env.example .env                     # Windows: copy .env.example .env

# 2. 编辑 config.yaml / .env，填入本人房间与凭证

# 3. 自检
python cli.py doctor

# 4. 跑测试（应 116 passed）
python -m pytest -q

# 5. 查余额（房间已缓存时 1 次请求）
python cli.py balance --room YOUR_ROOM_CODE
```

> **token 获取**：C 端只有「短信验证码 + `wx.login()` code」，没有密码登录。
> token 需通过抓包获得：
>
> ```bash
> python recon/pc_capture.py --save-token
> ```
>
> 然后在电脑版微信打开小程序、首页下拉刷新一次。token 过期报 `103`，需重新抓包。

---

## 6. 配置说明

### 6.1 配置优先级

```text
进程环境变量 > .env > config.yaml > dezhi/config.py 的 DEFAULTS
```

### 6.2 `config.yaml`

```yaml
room:
  code: "YOUR_ROOM_CODE"       # 页面「编码」= communicationCode
  id: "YOUR_ROOM_ID"           # roomId
  type: "PROPERTY"             # roomType
  name: "YOUR_ROOM_NAME"       # 展示名

alert:
  threshold: 10.0              # 预警线：仅写日志
  mail_threshold: 5.0          # 告警线：写日志 + 发邮件
  quiet_hours: "23:00-07:00"   # 空字符串 = 不静默
  defer_in_quiet: true         # 静默期挂起，结束后补记
  min_interval_hours: 6        # 同级别最小告警间隔
  spike:
    enabled: true
    threshold: 4.0             # 元/小时
    window_minutes: 60
    min_gap_minutes: 20
    max_gap_minutes: 90
    cooldown_hours: 2
    ignore_quiet_hours: true   # 高耗告警突破静默

notify:
  channels: ["log", "email"]
  email:
    enabled: true
    smtp_host: "smtp.qq.com"
    smtp_port: 465             # 465 SSL；587 需把 use_ssl 设为 false
    use_ssl: true
    username: ""               # 建议放 .env
    auth_code: ""              # QQ 邮箱授权码，不是登录密码
    recipients: []             # 建议放 .env
    subject_prefix: "[德智用电]"

stats:
  unit_price: "0.5500"         # 固定电价；留空则调用接口并缓存 24h
  trend_days: 7
  unit_price_ttl_hours: 24
```

完整字段见 `config.example.yaml`。

### 6.3 `.env`

```dotenv
DEZHI_TOKEN=

DEZHI_ROOM_CODE=YOUR_ROOM_CODE
DEZHI_ROOM_ID=YOUR_ROOM_ID
DEZHI_ROOM_TYPE=PROPERTY
DEZHI_ROOM_NAME=YOUR_ROOM_NAME

DEZHI_ALERT_THRESHOLD=10
DEZHI_MAIL_THRESHOLD=5
DEZHI_SPIKE_THRESHOLD=4

DEZHI_SMTP_HOST=smtp.qq.com
DEZHI_SMTP_PORT=465
DEZHI_SMTP_USE_SSL=true
DEZHI_SMTP_USER=your@qq.com
DEZHI_SMTP_AUTH_CODE=your-auth-code
DEZHI_MAIL_TO=recipient@qq.com
```

> `.env` 只支持 `KEY=VALUE`，不要在值后面写行内注释。
> `DEZHI_SMTP_AUTH_CODE` 是 QQ 邮箱「授权码」，不是登录密码。

---

## 7. 使用示例

### 7.1 自检

```bash
python cli.py doctor
```

输出连通性、token 年龄、告警策略、邮件就绪度和解析路径。

### 7.2 房间与余额

```bash
python cli.py rooms
python cli.py balance --room YOUR_ROOM_CODE
```

示例输出（已脱敏）：

```json
{
  "amount": "12.34",
  "unit": "CNY",
  "status": "normal",
  "room": {
    "room_code": "YOUR_ROOM_CODE",
    "name": "YOUR_ROOM_NAME",
    "room_type": "PROPERTY"
  },
  "source_path": "chargeTypeDetail.balance",
  "today_kwh": "3.86",
  "unit_price": "0.5500",
  "today_spend": "2.12",
  "endpoint": "api/applet/user/bill/roomOverviewDetail"
}
```

低于阈值时追加：

```text
⚠ 【德智用电】YOUR_ROOM_NAME 余额 9.50 元，已低于阈值 10.00 元
ALERT kind=balance_low room=YOUR_ROOM_NAME code=YOUR_ROOM_CODE amount=9.50 threshold=10.00 reason=below_threshold at=2026-01-01T10:00:00+08:00
```

### 7.3 一页报表与趋势

```bash
python cli.py report --days 5
python cli.py report --days 5 --json
python cli.py trend --days 7
```

`report` 输出房间、当前余额、今日已花费、最近一小时、日均消耗、预计可用和每日趋势。
「最近一小时」不可用时会显示 `too_close / stale / recharge / insufficient_data` 及中文原因。

### 7.4 告警记录

```bash
python cli.py alerts --limit 20
python cli.py alerts --kind hourly_spike
python cli.py alerts --status deferred
```

### 7.5 邮件自检

```bash
python cli.py notify-test
```

`notify-test` 会显示完整收发地址，方便核对新增收件人；其他命令与日志只显示脱敏地址。

### 7.6 常驻监控

```bash
python cli.py watch --interval 3600
```

- `--interval` 最短 300 秒；
- 房间三要素缓存后每小时 1 次请求（24 次/天）；
- 按 `Ctrl+C` 停止。

### 7.7 清理历史

```bash
python cli.py maintenance --days 90
```

删除 90 天前读数与已结束告警，保留 `deferred` 告警。

### 7.8 端点探测

```bash
python cli.py probe
```

仅用于接口排查，会产生多次请求，日常不要频繁执行。

---

## 8. Docker（可选）

```bash
cp .env.example .env
# 填写 token / 房间 / 邮箱

# Windows PowerShell
.\scripts\build-image.ps1

docker compose up -d
docker compose logs -f
```

- 容器默认执行 `watch --interval 3600`；
- `.state/` 挂载到宿主机，`readings.db` 与告警记录不随容器删除；
- 容器内固定 `TZ=Asia/Shanghai`；
- Windows 的 DPAPI token 不能跨系统使用，容器内请用 `.env` 的 `DEZHI_TOKEN`。

---

## 9. 数据与安全

- 只存储余额读数、告警记录和少量缓存（电价、日报日期），不存储姓名、手机号；
- token 在 Windows 使用 DPAPI 加密；日志只显示前 6 位；
- 邮箱地址在日志中脱敏为 `1234***@qq.com`；
- `config.yaml`、`.env`、`.state/`、抓包产物、CA 私钥均已 gitignore；
- 单账号间隔 ≥30 分钟、日请求 ≤50 次，不并发、不遍历房间。

---

## 10. 测试与验收

```bash
python -m pytest -q                      # 116 passed
python scripts/acceptance.py             # 离线验收
python scripts/acceptance.py --online    # 含真实接口（需要 token）
```

覆盖：解析三层、告警两级/去重/静默、邮件 465/587、高耗、统计口径、429、熔断、
无效 token、90 天清理、SQLite 迁移、Docker 静态校验。

---

## 11. 文档

| 文件 | 内容 |
|---|---|
| `docs/00-交接文档.md` | 接手说明、进度、已知问题 |
| `docs/01-调研报告.md` | 平台归属与实测证据 |
| `docs/02-实施方案.md` | 架构与方案（路径以 05 为准） |
| `docs/03-抓包与解包手册.md` | 抓包、解包与排错 |
| `docs/04-验收标准.md` | P0–P6 验收基线与 AC 清单 |
| `docs/05-端点结论.md` | 真实端点、参数、响应结构 |
| `docs/06-故障演练.md` | 故障注入与演练矩阵 |
| `docs/07-运维手册.md` | 安装、告警、邮件、清理、排障 |
| `docs/08-验收报告.md` | 验收结果与冒烟记录 |
| `CHANGELOG.md` | 版本变更 |

---

## 12. 已知限制

- **token 会过期且无法自动续期**：C 端无密码登录，过期需重新抓包；
- **抄表延迟**：平台抄表有 15–60 分钟延迟，不适合做「余额为 0 立即断电」判断；
- **扣费非线性**：短时间内余额可能跳变，阈值需留缓冲；
- **单房间**：当前以单个房间为主，多房间接口已预留；
- **Docker 未在本机构建**：文件已交付，需在有 Docker 的机器执行构建；
- **仅限本人使用**：不得用于代充、套现或对外提供查询服务。
