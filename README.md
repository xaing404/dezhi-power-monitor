# dezhi-power-monitor

> 德智用电小程序宿舍电费余额监控与告警工具：余额查询、传统或四级余额预警、
> 3 元高频提醒、短时高耗检测、每日/每周汇总、QQ 邮箱通知，全部配置化，
> 可本机运行或 Docker 部署。

> **示例说明**：仓库中的房间编码、roomId、设备 ID、姓名/地址、邮箱、token、网关域名、
> 本机路径均已脱敏为占位符（如 `YOUR_ROOM_CODE`、`dm.example-electric.com`）。
> 使用前请替换为你本人账号的真实值：`gateway.base_url` 或 `DEZHI_BASE_URL`
> 必须填你自己平台的网关主机根（不带 `/api`），认证请求要求 HTTPS 同源并拒绝示例域名。
> 不要把 `config.yaml`、`.env`、`.state/` 提交到版本库。

---

本次修复的验收目标、可复现用例、升级注意事项与验证范围见 [第 18 号审查修复与验收](docs/19-审查修复与验收.md)。

## 1. 项目用途

本项目用于查询微信小程序「德智用电」中**本人账号有权访问的宿舍**剩余电费，并提供：

- 单次余额查询与常驻巡检；
- 余额两级告警：10 元写日志、5 元发邮件；
- 最近一小时费用速率过高告警；
- 今日已花费、每日用电趋势、可用天数；
- 一键报表与告警记录查询。

**合规边界**：仅查询本人账号有权访问的房间；禁止遍历 `roomCode`、禁止使用他人 token；
不得用于代充、套现、对外提供查询 API。对外提供服务需取得厂商或学校书面授权。

> **接口信息说明**：本仓库不包含任何抓取工具、抓包教程或抓取步骤。在合法授权的场景下，
> 使用前需要自行确认所用平台的网关主机、余额查询端点路径、房间标识参数名、鉴权请求头名称
> 与余额字段路径，并填入 `config.yaml` / `.env`。

---

## 2. 功能特性

### 2.1 查询与统计

| 功能 | 说明 |
|---|---|
| 余额查询 | `balance`，身份完整并且详情回显通信编码时可直接核对，其余情况通过 overview 唯一匹配 |
| 房间列表 | `rooms`，返回房间编码、名称、roomId、roomType |
| 余额解析 | 仅接受确认过的人民币余额路径。按字段把分换成元，保留命中路径 `source_path` |
| 解析失败保护 | 身份冲突、字段缺失、金额歧义、离线或单位不符时不入库。`.state/failed/` 只留结构诊断，保留 7 天内最多 100 份 |
| 今日已花费 | `todayElectricUsed × 电价`，费用保留 2 位小数 |
| 电价 | 支持 `stats.unit_price` 固定电价（如 `0.5500`）；留空则调用接口并缓存 24h |
| 每日趋势 | `deviceElectricTrending(MONTH)`，按日返回 kWh 与费用 |
| 一页报表 | `report`：余额、今日花费、最近一小时、日均、可用天数、趋势 |
| 报表 JSON | `report --json`，便于二次处理 |
| 余额趋势 | `trend`：日均消耗、可用天数、样本数、`daily_burn_text` |
| 晨报 / 日报 / 周报 | `summary morning\|daily\|weekly`，本地读数统计，可 `--json` 或 `--send` |

### 2.2 告警与通知

**先确认生效策略。** 直接使用内置默认值时 `alert.levels.enabled=false`。复制 `config.example.yaml` 后会启用四级预警，分别在余额 ≤3、≤1、≤0.30、≤0 元时触发，每次只取最严重的命中等级。预警后回升到 5 元触发恢复。该模式接管下表的传统余额规则，高耗仍独立判定。`python cli.py doctor` 可显示实际模式、阈值与汇总时区。


| 功能 | 说明 |
|---|---|
| 传统余额告警 | ≤10 元写 `ALERT`（仅日志）；≤5 元写 `ALERT` + 邮件；≤3 元进入高频提醒 |
| 传统 3 元提醒 | 首次命中及余额变化时发邮件，含余额、最近采样窗口用电、预计可用小时（天数）；突破静默 |
| 小时表采集 | 所有余额档位统一每小时 :45 查询，持平时 :50 补查一次 |
| 采集统计 | 日志和 `poll-stats` 显示最近 24 小时主查变化、实际补查比例及补查结果 |
| 余额重复提醒 | 首次进档正常提醒。同档金额不变不重发邮件。1 级和 2 级重复提醒还须分别间隔至少 6 小时和 1 小时，3–4 级金额改变后可立即提醒 |
| 日报 / 周报 | 每天 22:00 / 每周日 22:00 **各发一封**（1.8.1 恢复按天 / ISO 周去重）；告警类不受此约束 |
| 静默时段 | 默认 23:00–07:00；5 元/10 元档挂起 `DEFER`，次日补记；3 元档夜间照发 |
| 短时高耗 | 最近 1 小时速率 >4 元/小时触发；无冷却；默认突破静默 |
| 速率保护 | 小时表比较相邻扣费周期，避免短间隔放大速率。保留 20–90 分钟采样间隔保护，遇到无效点或余额上涨停止比较 |
| 邮件通知 | QQ 邮箱 SMTP，465 SSL / 587 STARTTLS；授权码认证失败单独提示 |
| 邮件分组 | `admin` 照常收全部邮件；`member` 不收早晚报，默认收周报/月报；四级余额提醒同一轮每人每档一封。通过 `cli.py mail-groups` 分配地址 |
| 邮件视觉 | 12 类通知统一紧凑版式。余额类邮件先显示余额及关联指标，有足够读数时在分隔线上方用正文表格绘制带刻度的 24 小时余额折线，无需加载图片。 |
| 邮件自适应 | 12 类通知共用深色标题栏、状态标签和浅底摘要。窄屏下长金额与时长可上下排列。系统异常和自检的摘要显示通道状态。 |
| 邮件脱敏 | `doctor`、`watch`、发送日志只显示 `1234***@qq.com`；仅 `notify-test` 显示完整收发地址 |
| Webhook（可选） | 企业微信、钉钉、Server酱、通用 JSON |
| 每日汇总 | 每天 22:00 发余额、预计可用时间、今日用电、最近 24 小时对比和近 7 天趋势 |
| 每周汇总 | 周日 22:00 发滚动 7 天 vs 前 7 天、环比（按方向着色）、每日趋势图与文字结论 |
| 数据不足保护 | 覆盖不足仍可按计划发送汇总。两期有效覆盖均达到 75% 才比较，前期为零时不报百分比 |

`alerts.status=sent` 表示策略已触发。用 `python cli.py alerts` 查看邮件与 Webhook 各自结果。`accepted` 代表通道受理，最终到达情况需到收件端确认。`partial` 表示部分收件人受理，`unknown` 表示提交后未取得明确回执。

四档余额提醒（默认阈值为 3、1、0.30 和 0 元）在首次命中和换档时正常触发。同档重复邮件比较上一笔有效余额，按邮件显示金额判断。持平时邮件回执记为 `skipped`，不刷新同级计时，日志和 Webhook 保留各自的投递记录。例如 :45 仍为 0.20 元时不再发信，:50 补查降至 0.10 元时可通知管理员。重启或跨日不会导致相同余额重复发信。

普通成员按房间、档位和邮箱指纹单独去重，重启、跨日和档位来回变化不重置；余额达到恢复线（默认 5 元）后，再次命中才开启新一轮。只有明确未受理的成员才可随下一次符合条件的新提醒重试，回执未知不自动重发。告警邮件事件的回执仍对应管理员渠道，普通成员去重不保存邮件地址。

### 2.3 存储与运维

| 功能 | 说明 |
|---|---|
| SQLite 存储 | 读数、告警、元数据、同秒差异及投递记录。读写端启动时迁移 |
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
└── docs/                      方案、验收、运维文档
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

# 4. 离线跑测试
python -m pytest -q

# 5. 查余额（仅限已授权的目标房间）
python cli.py balance --room YOUR_ROOM_CODE
```

> **token 获取**：C 端只有「短信验证码 + `wx.login()` code」，没有密码登录，
> 因此 token 需要自行获取后填入 `.env` 的 `DEZHI_TOKEN`。本仓库不提供获取工具或步骤。
> token 过期报 `103`，需要重新获取。
> `watch` 检测到 `103` 会按 `alert.auth_failure` 在每次失效时尝试提醒。
> 更新令牌后需保证常驻进程已加载新配置。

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
  levels:
    enabled: true
    low_repeat_interval_minutes: 360      # 仅 1 级重复提醒；设 0 只取消间隔限制
    urgent_repeat_interval_minutes: 60    # 仅 2 级重复提醒；设 0 只取消间隔限制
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
DEZHI_MAIL_TO_MEMBER=member@example.invalid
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
「最近一小时」不可用时会显示 `too_close / stale / recharge / unchanged / insufficient_data` 及中文原因。

小时表根据历史观测，以北京时间每小时约 :39（计算分界 :38:59）划分扣费周期。这是本房间的经验规律，平台可能调整。相邻周期余额由 10 元降到 9.50 元，哪怕两次有效查询只隔了 20 分钟，也只计 0.50 元/小时。同周期重复查询保留已知速率，不重复触发同一笔高耗。跨过多次更新、充值或缺少可靠起点时不判高耗。详见[小时采集与预测验收](docs/23-小时采集与预测验收.md)。

预计可用时长优先使用七天有效耗费速率，覆盖不足时使用达标的 24 小时速率。
两套窗口都要求至少 75% 的有效覆盖。余额净上升后，用新余额与上升前已有的达标费率
继续预测，最长沿用 3 小时。预测仍排除可见充值和长断档。
最新正余额过期时暂停预测，零或负余额显示已耗尽。
小时表合并同周期补读，只按相邻的有效扣费周期累计覆盖时长。近七天至少覆盖 126 小时时，用各时段的历史均值结合上周同一时刻的耗费，逐小时推算首次用尽的时间。某个时段不足三次时以整体均速代替时段均值。主查持平且未补查时，沿用上次已确认的窗口并扣除已过时间。短窗口仍按日均预测。报表和看板的消费总额继续按原有区间规则计算。

小时表进入低余额档（默认 3 元及以下）后，另给偏保守的充值建议。按同一时段较高的历史用量估算，并预留一小时，默认 0.30 元及以下提示尽快充值。此建议不改变四级告警和邮件去重。预测时段过去仍有正余额时，等待新读数。方法、历史误差和限制见[预计可用时长修复与验收](docs/24-预计可用时长修复与验收.md)。

小时表采集服务会在 SQLite 的 `forecast_log` 中记录每次有效采样的预测，随后核对下一计费小时实际扣款。最近两个 24 小时的偏差持续同向且证据充分时，只校准首日费率，最多上下调整 10%。看板在预计耗尽时间旁另列参考范围及其来源。长时样本不足时会标明按日耗波动推算，证据仍不足就不展示时间范围。详见[预测误差自动校准与验收](docs/25-预测误差自动校准与验收.md)。

两次采样间被用电抵消的充值需要独立证据。累计用电折算默认关闭，配置见
[充值专项修复与验收](docs/20-预计可用时长充值专项修复报告.md)。

余额预警、恢复通知、日报和周报在原有时长旁增加“预计可用到”，例如 12 月 16 日 14:30
的读数预计可用 19.5 小时，会显示“预计可用到：约 12-17 10:00”。时点以余额采样时间为准，
用同一预测的原始时长计算，最后取整到分钟；采用业务时区（默认北京时间），跨年显示年份。
余额已耗尽、读数过期、未得到有效预测、存在可疑跳变、估算已过时或超出 30 天，不标具体时点。
传统提醒若采用优化模型，低置信度或截断的预测也不标时点。实际用电变化会改变结果，并非停电承诺。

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
python cli.py watch
```

- 本机与模板开启 `watch.hourly_meter: true`。启动先查一次，此后每小时 :45 查询。若与上次成功采集的余额相同，:50 补查一次，补查后仍持平也要等到下小时 :45。晨报 09:30 和晚报 22:00 仍会唤醒采集。正常全天 24 次定时采集加 2 次报表唤醒，另计启动和补查。
- 小时表所有余额档位共用同一周期，包括余额耗尽后。忽略旧的 `low_interval_minutes`、`urgent_interval_minutes`、`blackout_interval_minutes` 和 `--low-interval`。若充值发生在两次查询之间，恢复提醒可能要等近一小时。
- 其他电表可设置 `watch.hourly_meter: false`，回到按实际间隔计算和按 `watch.interval_minutes` 轮询。未配置小时表的旧配置保持原行为。显式 `--interval` 仅覆盖调度，不改变电表统计方式。
- **1.8.0 起 `--interval` / `--low-interval` 不设下限**，日请求次数不受任何上限约束；
  需要自我保护时在配置里设 `watch.min_interval_seconds`（如 300 / 1800）；
- 风险：高频轮询可能触发平台风控（token 返回 103），届时是「查不到」而非「查更多」；
- 轮询按起始时刻计算，扣除本轮处理时间。设置正的 `watch.min_interval_seconds` 后，到点汇总也遵守下限，可能顺延至下一轮。
- 自动日报按自然日、周报按 ISO 周占位。构建中断 15 分钟后可接管，明确失败可重试。提交后状态未知或部分受理时保留记录，避免重复群发。
- `103` 每次可提醒。其他采集错误连续两轮时尝试通知，恢复后再通知一次。外部可调用 `python cli.py health`，仅读本地库，失败或超过两个采集周期未更新时返回非零。
- 按 `Ctrl+C` 停止。

#### 查看最近 24 小时采集统计

```bash
docker logs --since 24h dezhi-electricity
docker exec dezhi-electricity python cli.py poll-stats
docker exec dezhi-electricity python cli.py poll-stats --json
```

筛选含“采集统计”的日志即可查看每次查询的结果。命令只读本地库，支持 `--at 2026-12-26T01:00:00+08:00` 回看指定时刻之前 24 小时的统计。JSON 包含每小时的主查和补查结果。数据库 `poll_cycles` 表随历史数据一起清理。

补查率等于实际发起补查的轮数除以主查轮数。主查按计划时刻归入窗口，补查跟随对应主查。仅计小时表定时查询，额外的启动、报表和手动查询不单独计入。主查无历史基准、请求失败、待补查和漏补查分别记录。补查变化表示相对本轮主查的余额有变化。余额持平也可能由用电量较小或平台结算延迟造成。

### 7.7 晨报、日报与周报

每天北京时间 **09:30** 发送夜间用电晨报，统计前一天 22:00 至当天 09:30。按午夜和 06:00 拆分，展示电费、按当前电价折算的用电量、前一晚同期对比、有效覆盖和最新余额。只在余额差与累计电量相符时计入完整的断采段，跨分段的缺口不拆分。每个窗口至少覆盖 75% 才显示金额，两晚都达标才比较。未覆盖部分不会外推。

`stats.morning_summary.enabled` 默认开启，`at` 默认 `"09:30"`，可设在 06:00 之后、12:00 之前。采集进程到点提前唤醒，延迟时在当天中午前补发，仍按计划时刻截断。晨报独立按自然日去重。运行 `python cli.py summary morning` 预览最近已结束的夜间窗口，可加 `--json`。

```bash
python cli.py summary daily --json        # 只看数据，不发邮件
python cli.py summary daily --send        # 立即发送一封日报
python cli.py summary weekly --send       # 立即发送一封周报
```

- 自动发送时间：日报每天 22:00，周报周日 22:00（`stats.*_summary`）；
- 统计窗口：日报最近 24h，周报滚动 7 天 vs 前 7 天；
- 周报以电费与环比开头，展示每天截至发报时刻的 24 小时消费、分时扣费热力图、工作日与周末日均、可比日期变化和未来七天预算。白格表示有效覆盖不足，时段按相邻读数分摊，无法判断具体用电设备。
- 周、日、小时分别要求 75% 有效覆盖。周不足时只展示覆盖进度与可用分段，前期不足不计算环比。累计金额仅计有效区间，预算按有效时长折算日均乘七，资金缺口最低为零。详见[周报验收](docs/20-周报验收.md)。
- 覆盖不足 75% 时邮件标注“数据不足”，图表数据不足时不画假图；
- 手动 `--send` 不写自动调度去重键，不影响当天自动发送；
- `summary` 会新增一条读数。若 `report` 找不到达到最小间隔的读数，速率会显示 `too_close`。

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

### 7.10 邮件收件人分组

管理员分组收全部邮件（余额/高耗告警、token 失效、晨报、日报、周报、月报），
普通成员不收 09:30 晨报和 22:00 晚报，显式订阅和通配符也不例外。普通成员按档接收余额提醒；默认还收周报与月报。晚报密送，不公开收件人地址，沿用既有每日去重，不补发已发送期次。`events` 仍可配置其余类别。未配置 `groups` 时，`recipients` 全部视为管理员，行为与旧版本一致。

```yaml
notify:
  email:
    recipients: []                 # 旧字段：未分组时全部视为管理员
    groups:
      admin:
        recipients: []             # 留空回落到 recipients / DEZHI_MAIL_TO
      member:
        recipients: []             # 或 .env 的 DEZHI_MAIL_TO_MEMBER
        events: ["weekly", "monthly"]
    groups_file: ".state/mail_groups.json"
```

```bash
python cli.py mail-groups list
python cli.py mail-groups assign someone@example.invalid member
python cli.py mail-groups remove someone@example.invalid
```

分配记录以 `groups_file` 为准（显式分配优先于配置列表），`remove` 只删除显式分配，
地址随后回到配置里的默认分组。`notify-test` 会发给全部分组，便于一次验证通道。
环境变量优先于 `config.yaml`：`DEZHI_MAIL_TO` 对应 `admin`，`DEZHI_MAIL_TO_MEMBER`
对应 `member`。修改 `.env` 后本地命令立即生效；容器侧执行 `docker compose up -d`
重建容器即可（无需重建镜像）。

---

## 8. Docker（可选）

公开构建只包含示例配置。在 PowerShell 7 设置镜像标签并填写自己的 `.env`，包括 `DEZHI_BASE_URL`、房间三要素和凭证。私有构建见下方说明。已有数据的升级先备份并核对原卷。只有首次全新部署才创建外部命名卷。

```powershell
.\scripts\build-image.ps1
$env:DEZHI_IMAGE = "dezhi-electricity:1.8.3"
docker volume inspect dezhi-state
# 仅首次部署且确认从空库开始时运行 docker volume create dezhi-state
docker compose up -d
docker compose logs --tail 50
python scripts/verify-upgrade.py
```

两种采集镜像均默认运行 `watch`，按配置调度，时区为 `Asia/Shanghai`。`docker-compose.yaml` 与自检共用进程环境变量 `DEZHI_IMAGE`。私有部署省略该变量时使用 `dezhi-electricity:1.14.0-hourly-private`。升级可传 `--expect-id` 和 `--baseline` 核对镜像摘要与历史数据。Windows DPAPI 密文无法在 Linux 容器内解密。

### 本机与可信内网 Web 看板

鼠标移入余额走势可查看采集时间、余额和相对前一图点的变化，拖动仍可框选放大。悬停近 7 天花费或分时电费的柱子可查看对应日期或时段的估算花费，采样不足会单独标明。

Web 看板使用独立容器，只读 `dezhi-state` 中现有的宿舍数据。桌面端可在右上角进入全屏，手机端自动纵向排列。页面每 60 秒读取一次本地数据，点击刷新不会向德智网关发起采集。数据过期时保留最后一笔余额并暂停正余额的时长预测。

| 大屏区域 | 读数与操作 |
|---|---|
| 概况 | 当前余额及较上次变化、预计可用时间、今日估算电费、近 24 小时估算电费及环比、近 7 天日均电费 |
| 余额走势 | 切换 24 小时、7 天或 30 天。采集断档处断线，余额回升保留跳变。 |
| 近 7 天花费 | 按北京时间的自然日展示，末日截至最后一次采样。数值过长时转为逐日明细。 |
| 分时电费 | 从最后一次采样向前分为 24 个一小时区间。悬停、轻点或用左右键查看时段和金额。下方显示读数条数与有效覆盖率。 |
| 最近告警 | 可翻页查看最近 10 条。已触发表示系统产生告警，不能据此确认邮件已送达。 |

今日从北京时间零点算起，近 24 小时从最后一笔采样向前滚动。正常区间按重合时长分摊。对超过 3 小时、最长 12 小时的同日断采，仅在两端数据符合[断采补算条件](docs/22-断采期间电费补算方案.md)时，将整段余额下降额计入完整包含它的汇总。今日、近 24 小时、每日柱和邮件使用同一补算规则。可计费时长不足 75% 时不报总额，两期均达标且前期为正才展示环比。分时图和时长预测不使用补算段。

页脚显示当前数据卷最早保留的有效读数。七天花费图隐藏首次采集前的日期，保留后续的缺测日。有效采样时长未达到近七天的 75%（126 小时）时，七天日均显示「数据不足」，时长预测可回退到符合条件的 24 小时窗口。

在余额走势上移动鼠标或轻点，可在图下查看采集时间、余额和与前一图点的变化。横向拖动框选时段，松开后查看该范围，点击「恢复完整范围」返回。键盘可用左右方向键查看读数，按住 Shift 移动方向键再松开 Shift 可框选时段。

1. 复制 `.env.web.example` 为 `.env.web`，把 `DEZHI_WEB_ROOM_CODE` 设成采集服务的房间编码。小时表设 `DEZHI_WEB_INTERVAL_MINUTES=60`，其他电表按正常采集周期设置。预测方式由采集服务通过共享卷的 `watch:hourly_meter` 标记同步给看板。
2. 启动看板，浏览器打开 `http://127.0.0.1:8081`。

   ```powershell
   docker compose --env-file .env.web -p dezhi-web -f compose.web.yaml up -d --build dezhi-web
   ```

3. 可信内网访问时，把 `.env.web` 的绑定地址设为宿主机该网络的 IPv4。对该地址与 TCP 端口配置 Windows 专用网络的入站规则，来源限定为可信子网。重新执行启动命令后，宿主机和同网设备都可通过 `http://<宿主机内网IP>:8081` 访问。

停止看板时执行 `docker compose --env-file .env.web -p dezhi-web -f compose.web.yaml stop dezhi-web`。详细口径、内网设置和验收项见 [实施方案](docs/15-Web看板实施方案.md)与[验收标准](docs/16-Web看板验收标准.md)。

在微信开发者工具中预览电费页时，通过本机 `http://127.0.0.1:8081/api/electricity` 读取真实余额、采样时间和消费估算。日期以北京时间为准，跨午夜的有效采样区间按时长分摊。自然日金额沿用看板的断采核对规则，覆盖不足 75% 时显示数据不足。

本机运行看板单测时，先用 `python -m pip install -r requirements.txt -r requirements-web.txt` 安装测试和 Web 依赖，再执行 `python -m pytest -q tests/test_dashboard.py`。

### 公开镜像（GitHub Releases）

仓库的 [Releases](https://github.com/xaing404/dezhi-power-monitor/releases) 提供
`dezhi-electricity-1.2.2.tar` 与对应 `.sha256`，镜像内只有示例配置（`config.example.yaml`），
**不含** 任何真实房间、token 或邮箱凭证，通过环境变量注入：

> 公开 Release `v1.2.2` 发布于 2026-12-08。
> 公开镜像 SHA256：`4e21207df3caf09f14ac465c7f7034f5d0915b61995e63e8f05d198d43b5e817`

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

下载后请先用 `.sha256` 校验完整性，再执行 `docker load`。

### 私有镜像（内置本机配置）

需要把当前 `config.yaml` / `.env` 一起打进镜像、导出成离线 tar 时：

```powershell
.\scripts\build-private-image.ps1
```

默认生成 `dist/dezhi-electricity-1.14.0-hourly-private.tar` 和 `.sha256`。
采集服务和看板的默认标签分别为 `dezhi-electricity:1.14.0-hourly-private` 与 `dezhi-electricity-web:1.11.0-hourly`，可分别用 `DEZHI_IMAGE` 和 `DEZHI_WEB_IMAGE` 切换。
两者复用 `dezhi-state`，看板以只读方式挂载。
目标机升级时复用原命名卷 `dezhi-state`，按「停容器 → 备份 → `docker load` →
删旧容器 → 同卷启动新容器」执行，完整命令见
[docs/09-私有镜像打包与导入.md](docs/09-私有镜像打包与导入.md) 第 7.4 节。

> **严禁**把该镜像 tar 或其内置配置上传到 GitHub、Gitee、任何镜像仓库或公开链接。
> 公开构建请继续使用上面的 `Dockerfile` + `build-image.ps1`。

---

## 9. 数据与安全

- 只存储余额读数、采集统计、预测与校准记录、告警记录和少量缓存（电价、日报日期），不存储姓名、手机号；
- token 在 Windows 使用 DPAPI 加密；日志只显示前 6 位；
- 邮箱地址在日志中脱敏为 `1234***@qq.com`；
- `config.yaml`、`.env`、`.state/` 均已 gitignore；
- 无全局每日请求或邮件数量上限，1–2 级重复提醒受各自间隔约束；不并发、不遍历房间。高频可能触发风控（103）。
  日报 / 周报是定时任务，按天 / ISO 周各发一封（1.8.1），不受「无上限」影响。
- **不要让多个容器挂同一个 `dezhi-state` 卷同时跑 `watch`**：1.8.1 的原子占位能保证
  只发一封，但 60 秒轮询会把读数密度拉高，污染采样间隔与「数据充分」判定。
  验收用的临时容器用完务必 `docker rm`。

---

## 10. 测试与验收

```bash
python -m pytest -q
python scripts/verify_daily_once.py      # 5 轮，每轮 8 个进程
python scripts/acceptance.py             # 公开副本缺私有资料时明确跳过
python scripts/acceptance.py --strict    # 要求本机审查资料，无需访问网关
python scripts/acceptance.py --online    # 含真实接口（需要 token）
```

覆盖余额白名单、房间身份、传统与四级告警、恢复投递、静默、3 元高频提醒、日报/周报口径与调度、
邮件 465/587、高耗、统计口径、429、熔断、无效 token、90 天清理、SQLite 迁移、
Docker 静态校验。

### 邮件排版验收

1. 运行 `python scripts/preview_emails.py` 和 `python scripts/check_email_compat.py dist/preview`，检查 12 类模板的结构和纯文本字段。运行 `python scripts/send_test_emails.py --dry-run` 核对内嵌图片和 MIME 的对应关系。
2. 安装可选的 Python `playwright` 和本机 Chromium、Edge 或 Chrome 后，运行 `python scripts/screenshot_emails.py --check-layout`。脚本离线渲染 320、375、430、560、760 px 共 60 张截图到 `dist/shots/`，检查页面溢出、文字裁切与图片缺失。原命令不加参数仍可生成两种宽度的预览。
3. 检查余额折线及金额、时间刻度位于分隔线上方，并在内嵌图片未加载时仍能显示。覆盖长数值、读数不足、正负环比和充值回升，核对小图的端点与纯文本、数值与单位的换行。
4. 实发验收时，在目标手机阅读入口和电脑邮箱各检查一次，切换浅色与深色模式，确认正文、数值和辅助说明可读。

---

## 11. 文档

| 文件 | 内容 |
|---|---|
| `docs/00-交接文档.md` | 接手说明、进度、已知问题 |
| `docs/02-实施方案.md` | 架构与方案 |
| `docs/04-验收标准.md` | P0–P6 验收基线与 AC 清单 |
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

- **token 会过期且无法自动续期**：C 端无密码登录，过期需重新获取；
  `watch` 会发提醒邮件，但无法代替人工更新 token；
- **抄表延迟**：平台抄表有 15–60 分钟延迟，不适合做「余额为 0 立即断电」判断；
- **扣费非线性**：短时间内余额可能跳变，阈值需留缓冲；
- **单房间**：当前以单个房间为主，多房间接口已预留；
- **Docker 已验证可构建**：2026-12-08 在 Docker Desktop 4.102.0 / linux-amd64 完成
  公开镜像与私有镜像构建；私有镜像已更新到 `1.3.0-private`（含 Token 失效提醒
  与可用时长优化算法，shadow 模式），镜像 tar 属本地产物，不入库；
- **仅限本人使用**：不得用于代充、套现或对外提供查询服务。
