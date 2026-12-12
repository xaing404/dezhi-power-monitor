# dezhi-power-monitor

> 德智用电小程序宿舍电费余额监控与告警工具：余额查询、三级阈值告警、
> 3 元高频提醒、短时高耗检测、每日/每周汇总、QQ 邮箱通知，全部配置化，
> 可本机运行或 Docker 部署。

> **示例说明**：仓库中的房间编码、roomId、设备 ID、姓名/地址、邮箱、token、网关域名、
> 本机路径均已脱敏为占位符（如 `YOUR_ROOM_CODE`、`dm.example-electric.com`）。
> 使用前请替换为你本人账号的真实值：`gateway.base_url` 或 `DEZHI_BASE_URL`
> 必须填你自己平台的网关主机根（不带 `/api`），否则请求会打到占位域名。
> 不要把 `config.yaml`、`.env`、`.state/` 提交到版本库。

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
| 日报 / 周报 | `summary daily|weekly`，本地读数统计，可 `--json` 或 `--send` |

### 2.2 告警与通知

| 功能 | 说明 |
|---|---|
| 三级余额告警 | ≤10 元写 `ALERT`（仅日志）；≤5 元写 `ALERT` + 邮件；≤3 元进入高频提醒 |
| 3 元高频提醒 | 每次命中即发一封邮件，含余额、最近采样窗口用电、预计可用小时（天数）；突破静默 |
| 动态轮询 | 默认每 30 分钟一次；**日请求次数与邮件条数无上限**（1.8.0 起不设频率下限） |
| 发送上限 | **已全部取消**（1.5.0）：不做同金额去重、不设最小间隔、不设冷却，每次命中阈值都发 |
| 静默时段 | 默认 23:00–07:00；5 元/10 元档挂起 `DEFER`，次日补记；3 元档夜间照发 |
| 短时高耗 | 最近 1 小时速率 >4 元/小时触发；无冷却；默认突破静默 |
| 速率保护 | 两条读数间隔 <20 或 >90 分钟返回 `too_close/stale`，不猜 |
| 邮件通知 | QQ 邮箱 SMTP，465 SSL / 587 STARTTLS；授权码认证失败单独提示 |
| 邮件视觉 | 12 类通知统一紧凑版式。余额类邮件先显示余额及关联指标，有足够读数时在分隔线上方用正文表格绘制带刻度的 24 小时余额折线，无需加载图片。 |
| 邮件自适应 | 手机和电脑均使用标签在左、数值靠右的流式表格。系统异常和自检的摘要显示通道状态。 |
| 邮件脱敏 | `doctor`、`watch`、发送日志只显示 `1234***@qq.com`；仅 `notify-test` 显示完整收发地址 |
| Webhook（可选） | 企业微信、钉钉、Server酱、通用 JSON |
| 每日汇总 | 每天 22:00 发余额、预计可用时间、今日用电、最近 24 小时对比和近 7 天趋势 |
| 每周汇总 | 周日 22:00 发滚动 7 天 vs 前 7 天、环比（按方向着色）、每日趋势图与文字结论 |
| 数据不足保护 | 窗口覆盖不足 75% 时明确标注“数据不足”，不把部分数据当完整周期 |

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
├── Dockerfile                 公开镜像（不含本机配置）
├── Dockerfile.private         私有镜像（打入 config.yaml / .env）
├── .dockerignore
├── docker-compose.yaml
├── scripts/
│   ├── acceptance.py          一键验收（PASS/FAIL/SKIP）
│   ├── build-image.ps1        公开镜像构建脚本
│   └── build-private-image.ps1 私有镜像构建 + 导出 tar + SHA256
├── dezhi/
│   ├── client.py              HTTP：信封、限流、重试、429、熔断、103 重放
│   ├── auth.py                token 生命周期、DPAPI 加密存储
│   ├── secure.py              Windows DPAPI 封装
│   ├── balance.py             余额查询 + 三层解析 + 失败落盘
│   ├── stats.py               今日花费 / 最近一小时 / 每日趋势 / 报表
│   ├── summary.py             日报 / 周报口径、可用时间、22:00 调度
│   ├── notify.py              SMTP 邮件与告警/日报/周报渲染
│   ├── alert.py               三级余额 + 高耗 + 去重 + 静默
│   ├── store.py               readings / alerts / meta 三表
│   ├── models.py              Room / BalanceReading
│   ├── probe.py               端点探测
│   ├── service.py             对外统一入口
│   ├── config.py              默认配置 + YAML + .env + 环境变量
│   └── errors.py              异常体系
├── tests/                     291 个用例，7 份结构 fixture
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

# 4. 跑测试（应 200 passed）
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
> `watch` 检测到 `103` 会按 `alert.auth_failure` 发提醒邮件（默认每 6 小时最多一封），
> 抓包更新 token 后监控自动恢复。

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
  # 邮件发送的速率 / 数量上限已全部取消（1.5.0）：每次命中阈值都发。
  # 残留的 min_interval_hours / cooldown_hours / repeat.interval_minutes
  # / levels.repeat_interval_minutes 会被静默忽略。
  auth_failure:
    enabled: true              # token 失效（103）时发提醒
  spike:
    enabled: true
    threshold: 4.0             # 元/小时
    window_minutes: 60
    min_gap_minutes: 20
    max_gap_minutes: 90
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
python cli.py watch                          # 正常 30 分钟，低余额 30 分钟
python cli.py watch --interval 1800 --low-interval 1800
```

- 正常间隔读 `watch.interval_minutes`，低余额间隔读 `watch.low_interval_minutes`；
- 余额 ≤`alert.repeat.threshold`（默认 3 元）时切到低余额间隔，回升后恢复；
  两档默认同为 30 分钟；
- **1.8.0 起 `--interval` / `--low-interval` 不设下限**，日请求次数不受任何上限约束；
  需要自我保护时在配置里设 `watch.min_interval_seconds`（如 300 / 1800）；
- 风险：高频轮询可能触发平台风控（token 返回 103），届时是「查不到」而非「查更多」；
- 每天 22:00 的日报/周报会把下一次轮询提前到点，不额外增加常规请求；
- 查询返回 `103` 时打印 `token 失效`，并按 `alert.auth_failure` 发提醒邮件 /
  webhook（同一失效状态默认 6 小时一次）；恢复查询成功后自动重置提醒节流；
- 按 `Ctrl+C` 停止。

### 7.7 日报与周报

```bash
python cli.py summary daily --json        # 只看数据，不发邮件
python cli.py summary daily --send        # 立即发送一封日报
python cli.py summary weekly --send       # 立即发送一封周报
```

- 自动发送时间：日报每天 22:00，周报周日 22:00（`stats.*_summary`）；
- 统计窗口：日报最近 24h，周报滚动 7 天 vs 前 7 天；
- 覆盖不足 75% 时邮件标注“数据不足”，图表数据不足时不画假图；
- 手动 `--send` 不写自动调度去重键，不影响当天自动发送；
- `summary` 会新增一条读数，紧接着跑 `report` 可能显示 `too_close`，属预期。

### 7.8 清理历史

```bash
python cli.py maintenance --days 90
```

删除 90 天前读数与已结束告警，保留 `deferred` 告警。

### 7.9 端点探测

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

- 容器默认执行 `watch --interval 1800`；
- `.state/` 挂载到宿主机，`readings.db` 与告警记录不随容器删除；
- 容器内固定 `TZ=Asia/Shanghai`；
- Windows 的 DPAPI token 不能跨系统使用，容器内请用 `.env` 的 `DEZHI_TOKEN`。

### 公开镜像（GitHub Releases）

仓库的 [Releases](https://github.com/xaing404/dezhi-power-monitor/releases) 提供
`dezhi-electricity-1.2.2.tar` 与对应 `.sha256`，镜像内只有示例配置（`config.example.yaml`），
**不含** 任何真实房间、token 或邮箱凭证，通过环境变量注入：

> 最新 Release：`v1.2.2`（2026-12-08）；本机当前运行 `1.3.3-private`（2026-12-09 15:10 构建并切换）
> 公开镜像 SHA256：`4e21207df3caf09f14ac465c7f7034f5d0915b61995e63e8f05d198d43b5e817`

```powershell
docker load -i .\dezhi-electricity-1.2.2.tar

docker run -d --name dezhi-electricity --restart unless-stopped `
  -e TZ=Asia/Shanghai `
  -e DEZHI_TOKEN="<抓包 token>" `
  -e DEZHI_ROOM_CODE="<房间编码>" `
  -e DEZHI_ROOM_ID="<roomId>" `
  -e DEZHI_ROOM_TYPE=PROPERTY `
  -e DEZHI_SMTP_USER="<发件 QQ 邮箱>" `
  -e DEZHI_SMTP_AUTH_CODE="<QQ 授权码>" `
  -e DEZHI_MAIL_TO="<收件人>" `
  -v dezhi-state:/app/.state `
  dezhi-electricity:1.2.2
```

下载后请先用 `.sha256` 校验完整性，再执行 `docker load`。

### 私有镜像（内置本机配置）

需要把当前 `config.yaml` / `.env` 一起打进镜像、导出成离线 tar 时：

```powershell
.\scripts\build-private-image.ps1 -IncludeToken
```

产物为 `dist/dezhi-electricity-<版本>-private.tar` 与 `.sha256`（默认标签 `1.3.3-private`）。
当前运行 `dezhi-electricity:1.3.3-private`（修复 3 元邮件「预计可用」缺字段）；
`stats.runtime.mode` 仍为 `shadow`。
目标机升级时复用原命名卷 `dezhi-state`，按「停容器 → 备份 → `docker load` →
删旧容器 → 同卷启动新容器」执行，完整命令见
[docs/09-私有镜像打包与导入.md](docs/09-私有镜像打包与导入.md) 第 7.4 节。

> **严禁**把该镜像 tar 或其内置配置上传到 GitHub、Gitee、任何镜像仓库或公开链接。
> 公开构建请继续使用上面的 `Dockerfile` + `build-image.ps1`。

---

## 9. 数据与安全

- 只存储余额读数、告警记录和少量缓存（电价、日报日期），不存储姓名、手机号；
- token 在 Windows 使用 DPAPI 加密；日志只显示前 6 位；
- 邮箱地址在日志中脱敏为 `1234***@qq.com`；
- `config.yaml`、`.env`、`.state/`、抓包产物、CA 私钥均已 gitignore；
- 日请求次数与邮件条数无上限（1.8.0）；不并发、不遍历房间。高频可能触发风控（103）。

---

## 10. 测试与验收

```bash
python -m pytest -q                      # 200 passed
python scripts/acceptance.py             # 离线验收 31 PASS / 0 FAIL / 6 SKIP
python scripts/acceptance.py --online    # 含真实接口（需要 token）
```

覆盖：解析三层、告警三级/去重/静默、3 元高频提醒、日报/周报口径与调度、
邮件 465/587、高耗、统计口径、429、熔断、无效 token、90 天清理、SQLite 迁移、
Docker 静态校验。

### 邮件排版验收

1. 运行 `python scripts/preview_emails.py` 和 `python scripts/check_email_compat.py dist/preview`，检查 12 类模板的结构和纯文本字段。运行 `python scripts/send_test_emails.py --dry-run` 核对内嵌图片和 MIME 的对应关系。
2. 用 320、375、430 px 手机宽度、560 px 窄阅读窗格和 760 px 桌面宽度检查摘要、标签与数值对齐，整封邮件无横向滚动。
3. 检查余额折线及金额、时间刻度位于分隔线上方，并在内嵌图片未加载时仍能显示。覆盖长数值、读数不足、正负环比和充值回升，核对小图的端点与纯文本、数值与单位的换行。
4. 实发验收时，在目标手机阅读入口和电脑邮箱各检查一次，切换浅色与深色模式，确认正文、数值和辅助说明可读。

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
| `docs/09-私有镜像打包与导入.md` | 私有镜像打包、导入、运行、升级与安全红线 |
| `docs/10-电费监控增强-实施计划.md` | 3 元提醒、动态轮询、日报/周报的实施计划与结果 |
| `docs/11-计算逻辑审查报告.md` | 计算口径、告警投递与 3 元提醒的风险审查 |
| `docs/12-3元告警预计可用时长优化建议.md` | 3 元告警预计可用时长的偏差分析与优化算法 |
| `scripts/backtest_runtime.py` | 预计可用时长新旧口径滚动回测（MAE/MAPE/保守覆盖率） |
| `CHANGELOG.md` | 版本变更 |

---

## 12. 已知限制

- **token 会过期且无法自动续期**：C 端无密码登录，过期需重新抓包；
  `watch` 会发提醒邮件，但无法代替人工更新 token；
- **抄表延迟**：平台抄表有 15–60 分钟延迟，不适合做「余额为 0 立即断电」判断；
- **扣费非线性**：短时间内余额可能跳变，阈值需留缓冲；
- **单房间**：当前以单个房间为主，多房间接口已预留；
- **Docker 已验证可构建**：2026-12-08 在 Docker Desktop 4.102.0 / linux-amd64 完成
  公开镜像与私有镜像构建；私有镜像已更新到 `1.3.0-private`（含 Token 失效提醒
  与可用时长优化算法，shadow 模式），镜像 tar 属本地产物，不入库；
- **仅限本人使用**：不得用于代充、套现或对外提供查询服务。
