# 变更日志

本项目的所有重要变更都记录在这里。版本号遵循语义化版本：主版本用于「验收基线冻结」，
次版本用于新增能力，修订号用于修复。

---

## [1.2.2] - 2026-12-08

Token 失效主动提醒。版本号 1.2.1 → 1.2.2。

### 新增

- `watch` 捕获 `103` 后不再只写日志：按 `alert.auth_failure` 发送提醒邮件，
  配置了 `alert.webhook` 时同时推送；
  - 默认 `enabled: true`，同一失效状态每 6 小时最多提醒一次；
  - 邮件包含房间、网关、错误、发生时间，以及重新抓包和重建容器的步骤；
  - 任一查询恢复成功后自动清空节流键，下次失效立即提醒；
  - 邮件未就绪时退回 webhook / 日志，不中断 `watch` 循环。
- 一次性命令（`balance` / `report` / `rooms` 等）遇到 `103` 时输出
  「token 已失效，请重新抓包」并以退出码 1 结束。
- `dezhi/notify.py`：新增 `render_auth_failure()` 纯文本 + HTML 模板。
- 配置：`alert.auth_failure.enabled` / `alert.auth_failure.min_interval_hours`。

### 测试与验收

- 新增 `tests/test_auth_failure.py`，147 → 151 passed；
- `acceptance.py` 新增 P3-8（失效提醒节流与恢复后重发），
  离线 31 PASS / 0 FAIL / 6 SKIP。

### Docker

- 公开镜像 `dezhi-electricity:1.2.2`（仅代码与示例配置，无个人信息），
  导出 `dist/dezhi-electricity-1.2.2.tar` + SHA256，随 GitHub Release `v1.2.2` 发布；
- 私有镜像 `dezhi-electricity:1.2.2-private` 重建，用于目标机升级；
- 旧 `1.2.1` / `1.2.1-private` 保留用于回滚。

---

## [1.2.1] - 2026-12-08

可用时长展示与日报邮件内容修订。版本号 1.2.0 → 1.2.1。

### 变更

- 可用时长统一为「小时（天数）」展示，如 `16.8 小时（0.7 天）`；
  小时与天数均由同一未舍入的「余额 ÷ 日均消费」换算后各保留 1 位小数；
  余额耗尽显示 `0 小时（0 天，余额已耗尽）`，余额 >0 但不足 0.1 小时显示
  `不足 0.1 小时（0.0 天）`。
- 日报邮件移除「近 7 天日均」「较近 7 天日均」两行；
  `summary daily --json` 字段与预计可用计算仍保留近 7 天日均。
- 测试：146 → 147 passed。

### Docker

- 公开镜像 `dezhi-electricity:1.2.1`（仅代码与示例配置，无个人信息），
  导出 `dist/dezhi-electricity-1.2.1.tar` + SHA256，随 GitHub Release `v1.2.1` 发布；
- 私有镜像 `dezhi-electricity:1.2.1-private` 重建，用于目标机升级。

---

## [1.2.0] - 2026-12-08

电费监控增强：3 元高频提醒、动态轮询、每日 22:00 日报、周日周报。
版本号升级到 `1.2.0`，公开镜像与私有镜像同步重建。

### Docker

- 公开镜像 `dezhi-electricity:1.2.0`（仅含示例配置，不含任何凭证），
  导出 `dist/dezhi-electricity-1.2.0.tar` + SHA256，随 GitHub Release 发布；
- 私有镜像 `dezhi-electricity:1.2.0-private`（内置 v1.2 代码与当前配置/token），
  导出 `dist/dezhi-electricity-1.2.0-private.tar` + SHA256；
  旧 `1.1.0-private` 保留用于回滚，升级步骤见 `docs/09` 第 7.4 节。

### 新增

- `dezhi/alert.py`：`kind=balance_repeat` 低余额高频提醒
  - 余额 ≤3 元时接管余额判定，每 30 分钟一封邮件；
  - 不受同金额去重、`min_interval_hours` 与静默期约束；
  - 接管期间原两级的静默挂起项标记 `cancelled(reason=superseded_by_repeat)`；
  - 余额回升到 3 元以上后恢复 10 元/5 元两级。
- `dezhi/store.py`：`window_usage()`，按相邻读数只累加余额下降部分，
  充值不产生负消费；返回窗口消费、样本数、覆盖时长。
- `dezhi/summary.py`：
  - `build_daily_summary()`：最近 24h 金额/kWh、前 24h、近 7 天日均、
    可用天数与小时数；
  - `build_weekly_summary()`：滚动 7 天 vs 前 7 天、环比、每日平均金额/kWh；
  - 覆盖率门槛 75%，不足时明确标记“数据不足”；
  - `daily_due / weekly_due / next_summary_wake / mark_sent` 负责 22:00 调度与去重。
- `dezhi/notify.py`：`render_repeat` / `render_daily_summary` / `render_weekly_summary`。
- CLI：`summary daily|weekly [--json] [--send]` 手动生成/发送汇总；
  `watch` 支持动态轮询与 22:00 汇总唤醒；`doctor` 展示新配置；
  `alerts --kind balance_repeat`；`--repeat-threshold` 临时覆盖。
- 配置：`alert.repeat`、`watch.interval_minutes / low_interval_minutes`、
  `stats.daily_summary`（默认 22:00）、`stats.weekly_summary`（周日 22:00）。
- 测试：`tests/test_repeat.py` / `tests/test_summary.py`，全库 116 → 146 passed；
  `scripts/acceptance.py` 新增 P7-1～P7-4，离线 30 PASS / 0 FAIL / 6 SKIP。

### 变更

- 正常轮询保持 60 分钟；余额 ≤3 元时缩短为 30 分钟（下限 1800 秒）。
- 日报从 09:00 改为 22:00，并改为统计最近 24 小时本地读数，不再额外请求平台趋势。
- 日报/周报通过把下一次轮询提前到目标时刻触发，常规请求数不增加。

---

## [1.1.0] - 2026-12-08

通知与统计：余额两级告警（10 元写日志 / 5 元发邮件）、短时高耗、今日已花费、
每日趋势、一键报表与 Docker 交付。

### 新增

- `dezhi/notify.py`：`EmailNotifier`（QQ 邮箱 SMTP）
  - 465 走 SMTPS，587 走 STARTTLS；
  - 认证失败单独提示「授权码不是登录密码」；
  - 纯文本 + HTML 双版本，中文 UTF-8 编码。
- `dezhi/stats.py`：统一统计口径
  - 今日已花费 = `todayElectricUsed × 电价`；
  - 最近一小时 = `(上条余额 − 当前余额) / 实际间隔小时数`，20/90 分钟边界外
    返回 `too_close/stale`，充值返回 `recharge`；
  - 电价优先取 `stats.unit_price` 固定值（当前 `0.5500` 元/kWh）；留空时走
    `meta` 表缓存（默认 24h），趋势取平台 `deviceElectricTrending(MONTH)`；
  - `build_report` / `format_trend` 组装一键报表。
- `dezhi/alert.py`：`kind` 三态 `balance_low / balance_critical / hourly_spike`
  - 两级余额阈值独立去重，10 元预警不会挡住 5 元邮件告警；
  - 高耗告警默认突破静默，并按 `cooldown_hours` 冷却。
- `dezhi/store.py`：`alerts.kind/detail`、`meta` 表与老库迁移（先补列再建索引）。
- CLI：`report`（余额/今日花费/最近一小时/趋势）、`notify-test`（SMTP 自检）；
  `balance` / `watch` 接入两级余额 + 高耗判定。
- `config.example.yaml` 补齐 `room` / `alert.spike` / `notify.email` / `stats` 段。
- Docker 交付：`Dockerfile`、`.dockerignore`、`docker-compose.yaml`、`.env.example`、
  `scripts/build-image.ps1`（2026-12-08 已在 Docker Desktop 4.102.0 / linux-amd64
  实际构建并验证）。
- 私有 Docker 镜像：`Dockerfile.private`、`scripts/build-private-image.ps1`
  （白名单打入 `config.yaml` / `.env`，可选 `-IncludeToken`，`docker save`
  导出 tar + SHA256），教程见 `docs/09-私有镜像打包与导入.md`；
  产物含真实房间与邮箱凭证，仅限本人离线使用，严禁上传公开仓库或 `docker push`。
- 测试：`tests/test_notify.py` / `test_stats.py` / `test_spike.py`，
  全库 65 → 116 passed。

### 变更

- 固定电价 `0.5500` 元/kWh（`stats.unit_price`），查询不再请求
  `getElectricUnitPrice`，每天少 1 次请求；显示统一保留 4 位小数。
- 调度改为每小时一次：缓存 `room.id` 后每次查询 1 请求 = 24 请求/24h，
  对齐 P4-6 的「HTTP 请求数 ≤ 24」口径。
- `config.py` 新增 `DEZHI_SMTP_USE_SSL` 环境变量，容器内用 587 端口时可切 STARTTLS。
- `docs/04` 新增 P6（AC-1～AC-12），`scripts/acceptance.py` 接入 P6 检查；
  `docs/07` / `docs/08` / README 同步到 v1.1.0。

### 修复（2026-12-08 冒烟后）

- **邮箱地址日志泄露**：`EmailNotifier.mask()` 原先输出完整收发地址，现改为
  `1234***@qq.com` 形式；完整地址只在 `notify-test` 显式确认收件人时显示。
- **`trend` 日均消耗过长**：新增 `daily_burn_text`（2 位小数），保留 `daily_burn`
  精确值供程序使用。
- **`report` 状态提示**：`too_close / stale / recharge / insufficient_data`
  追加中文原因，例如「间隔过短，稍后再测」，避免误判为统计故障。

### 已知限制

- ~~真实邮件未实测~~：`.env` 已补齐 `DEZHI_SMTP_USER` / `DEZHI_MAIL_TO`，
  2026-12-08 12:29 `notify-test` 与隔离库 `balance_critical` 告警邮件均发送成功。

---

## [1.0.1] - 2026-12-07

### 修复

- **`daily_burn` 忽略 `days` 参数**：原实现虽然声明「最近 N 天」，实际用全部历史首尾读数
  算日均。数据攒过一个月后，「可用天数」会被更早的用电习惯稀释，越用越不准。
  现只统计窗口内读数（默认 7 天），窗口内样本不足返回 `None`，充值后仍返回 0。
- **缺 token 时的报错指向错误**：原先提示「auth.username / auth.password 未配置，无法登录」，
  但 C 端没有密码入口，使用者会被引向一条走不通的路。现明确提示本地无 token 并给出
  `python recon/pc_capture.py --save-token`。
- `ApiError` 在 `path` 为空时不再输出尾随的 ` @ `。

### 新增

- `python cli.py trend --days N`：自定义日均统计窗口（默认 7 天）。

### 测试

- 新增 `tests/test_store.py` 5 个用例（窗口过滤、样本不足、充值、非法天数、trend 集成）
  与 1 个鉴权报错用例；全库 59 → 65 passed。

---

## [1.0.0] - 2026-12-07

P4（调度与告警）+ P5（交付）完成，P0–P5 全部通过验收。测试 36 → 59。

### 新增

- `dezhi/alert.py`：`AlertPolicy` 告警策略
  - 阈值判定（`≤ threshold` 才告警）
  - 持久化去重（同一房间同一金额只记一次，跨进程重启仍生效）
  - 最小间隔（金额变化也受 `min_interval_hours` 限制，默认 6h）
  - 静默时段（`quiet_hours` 支持跨零点，如 `23:00-07:00`）
  - 顺延补记（静默期挂起为 `deferred`，结束后首次运行补记一次）
  - 充值撤销（补记时余额已恢复则置 `cancelled`，不补发过期提醒）
  - `AlertDecision` 统一生成结构化日志行 `ALERT room=... code=... amount=... threshold=... reason=... at=...`
- `ReadingStore` 告警方法：`add_alert` / `mark_alert_sent` / `cancel_alert` /
  `last_sent_alert` / `pending_alert` / `alerts`
- `ReadingStore.purge(days=90)`：清理历史读数与已结束告警，保留 `deferred`，清理后 `VACUUM`
- CLI 新命令：`maintenance --days 90`（数据清理）、`alerts`（查看告警记录）
- CLI `balance` 支持 `--threshold` 临时覆盖；`watch` 支持 `--webhook` / `--webhook-kind`
- `doctor` 增加 token 年龄与告警策略展示（R1 过期预警）
- `scripts/acceptance.py`：一键验收，输出 PASS / FAIL / SKIP 表，退出码 0 仅当无 FAIL
- `docs/07-运维手册.md`：安装、日常使用、告警行为、配置、清理、停用、排障
- `docs/08-验收报告.md`：P0–P5 逐条命令与输出
- `tests/test_alert.py`：23 个用例，覆盖阈值 / 去重 / 重启 / 最小间隔 / 静默 / 补记 / 撤销 / 清理

### 变更

- `cli.py` 的 `balance` 与 `watch` 改用 `AlertPolicy`，移除 `watch` 内基于内存的
  `last_amount` 去重（重启即失效）与 `balance` 里的临时阈值判断
- `alerts.status` 增加第三个取值 `cancelled`（原注释只写了 `sent | deferred`）
- `config.example.yaml` 补齐 `quiet_hours` / `defer_in_quiet` / `min_interval_hours` / `failed_dir`
- `dezhi.__version__` 0.1.0 → 1.0.0
- README 重写状态表与快速开始，补 `alerts` / `maintenance` 用法与运维手册入口

### 修复

- **SQLite 连接未关闭**：`ReadingStore._conn()` 原用 `with sqlite3.connect(...)`，
  只提交不关闭，Windows 下文件句柄一直占用（临时目录删不掉、备份拷不走）。
  改为上下文管理器，正常提交、异常回滚、退出即关闭。
- `README.md` 与实际状态不符（写「端点未锁定」「13 个单测」），已按实测更新

### 移除

- P4 计划任务脚本（`.bat` / `install-task.ps1` / cron）——2026-12-06 决定不做，
  验收项 P4-4 同步取消

---

## [0.1.0] - 2026-12-06

P0–P3 完成：端点锁定、配置驱动、解析固化、健壮性加固。

### 新增

- `dezhi/client.py`：信封解包、业务码映射（100/103/999）、限流、指数退避、
  429 退避 ≥60s、连续 3 次失败熔断 600s、103 只重放一次
- `dezhi/auth.py`：token 三来源（config / 缓存 / 账号密码）、DPAPI 加密存储、
  旧明文格式自动迁移、无密码时先用旧 token
- `dezhi/balance.py`：三层解析（L1 显式路径 → L2 语义键名 → L3 数值启发）、
  命中路径写入 `source_path`、失败落盘
- `dezhi/probe.py`：端点探测，区分 404 / 999 / 103
- `dezhi/store.py`：SQLite `readings` 表、日均消耗、可用天数
- `dezhi/secure.py`：Windows DPAPI 封装（ctypes，零依赖）
- `cli.py`：doctor / login / rooms / balance / trend / probe / watch
- `recon/`：wxapkg 解密解包、接口情报提取、抓包（mitmproxy 插件 + 零依赖兜底）、
  系统代理开关、HAR 转 curl
- `tests/`：36 个用例，7 份真实结构 fixture
- `docs/00`–`docs/06`：交接、调研、方案、抓包手册、验收标准、端点结论、故障演练

### 关键结论

- 网关 `https://dm.delixi-electric.com`，C 端前缀 `/api/applet/**`
- 余额字段 `chargeTypeDetail.balance`，编码字段 `communicationCode`
- C 端无密码登录（短信 + `wx.login` code），token 只能抓包获得且无法自动续期
