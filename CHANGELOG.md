# 变更日志

本项目的所有重要变更都记录在这里。版本号遵循语义化版本：主版本用于「验收基线冻结」，
次版本用于新增能力，修订号用于修复。

---

## [Unreleased]

- 采集 1.14.0 / 看板 1.11.0（2026-12-25）。记录采样预测及后续扣费差异，连续两天出现同向偏差时有限调整首日费率。看板增加预计耗尽参考范围、样本来源和校准幅度。保留 :45 主查、持平 :50 补查、四级邮件去重及原采集统计。详见[校准验收记录](docs/25-预测误差自动校准与验收.md)。

- 采集 1.13.0 / 看板 1.10.0（2026-12-25）。小时表结合近七天分时均值和上周同一时刻的耗费，低余额另给充值参考。修复待补查时预测推迟、漏补查导致跨小时扣费被误计、零消耗尾段被多算以及预测过期仍显示剩余分钟的问题。保留原采集时刻、告警和邮件去重。详见[修复与验收记录](docs/24-预计可用时长修复与验收.md)。

- 采集 1.12.0 / 看板 1.9.1（2026-12-25）。小时表统一在每小时 :45 采集，余额持平时 :50 补查一次。采集日志和只读命令 `poll-stats` 展示滚动 24 小时主查变化、补查率和补查结果。按每小时主查配对保存，重启后继续统计。看板和邮件都等到补查后再确认零消耗。

- 采集 1.11.1（2026-12-23）。小时表取消低余额加密查询，所有档位统一 :40 采集，持平时 :45 复查一次。四级预警、传统低余额邮件在同档金额不变时跳过，不占用同级提醒间隔。保留首次预警、换档、充值恢复、普通成员按档去重及原报表时间。

- 采集 1.11.0 / 看板 1.9.0（2026-12-23）。本机与配置模板每小时 :40 采集，余额持平时 :45 补查一次，保留低余额加密查询与报表唤醒。高耗按相邻扣费周期判定，重复读数不重复触发。可用时长按完整周期和七天分时用电估算，同周期重复查询扣除已经过的时间。未开启 `watch.hourly_meter` 的电表保留间隔模式。

- 采集 1.10.7 / 看板 1.8.5：同日断采时用累计用电量核对余额差，符合条件的整段计入看板和邮件汇总。分时图、预计可用时长和高耗判断继续使用原有效区间。详见[补算方案与回放结果](docs/22-断采期间电费补算方案.md)。

- Web 1.8.4：看板保留预计可用时长，增加按余额采样时刻和未舍入估算推算的北京时间；数据过期、样本不足、结果超期或低可信时不显示日期时点。

- 1.10.5：22:00 晚报加入普通成员并隐藏收件人地址。四档余额提醒仍按既有时机触发，普通成员同一轮每人每档最多一封，达到恢复线后重新计数。第 3 档保留已有回执，管理员提醒频率不变。

- 1.10.4：第 3 级「即将断电」提醒发送给管理员和普通成员。管理员频率不变，普通成员每轮每人一封，达到恢复线后才重置；SQLite 保留受理/未知去重状态，收件人分别投递。

- 1.10.3：余额预警、恢复通知、日报和周报保留时长，新增“预计可用到”的日期和时间。按采样时刻和未舍入预测推算，低可信或过期时不显示时点；提醒频率不变。

- 1.10.2：四级预警的 2 级（默认 0.30 元 < 余额 ≤ 1 元）首次即发，之后同级每满 60 分钟提醒一次。1 级 6 小时、3–4 级立即告警与采样间隔均不变。

- 1.10.1：四级预警的 1 级（默认 1 元 < 余额 ≤ 3 元）首次即发，重复提醒间隔改为 360 分钟（6 小时）。按房间持久化、重启不重置，恢复后重新计时。其他等级和轮询间隔不变。

- 邮件收件人分组：`admin` 收全部邮件，`member` 默认只收周报/月报；新增 `cli.py mail-groups list|assign|remove` 与 `DEZHI_MAIL_TO_MEMBER`，分配记录存 `.state/mail_groups.json`。未配置分组时保持旧行为。
- 日报和周报保留预计小时、折算天数和估算依据，修正近 7 天日均消费的有效覆盖提示。
- Web 看板的预计可用时间同时显示小时和折算天数，估算依据单独显示。
- Web 看板的余额走势、近 7 天花费和分时电费支持悬停查看时间、金额和采样提示。
- 第 18 号审查整改。余额只接受唯一匹配房间的明确人民币余额字段，分字段换算为元。缺失、冲突、离线或非有限值不入库，诊断只留结构摘要。
- 采集遇锁可继续，新增只读 health 检查。告警触发与通道回执分开保存。恢复通知按未受理渠道重试，自动汇总兼容旧周期键，构建中断可接管，提交未知时保留占位。
- 统一时间范围、有效采样覆盖、断档、充值与跨午夜分摊。补齐稀疏扣费的小时画像回退，部分周期暂停环比。高耗按未舍入速率判定，邮件图表断线并在失败时释放资源。
- 回测与升级自检只读。公开离线验收与严格资料检查分开。构建、Compose、运维与自检约定见 [修复与验收记录](docs/19-审查修复与验收.md)。

- 宿舍用电看板改为响应式数据大屏。新增今日电费、24 小时环比、近 7 天日均、分时花费和有效采样覆盖率。支持全屏、手动刷新和告警翻页。金额卡、趋势与统计统一排除未来时间和非人民币读数。
- 邮件增加状态标签、长金额上下排版和余额耗尽说明。修正各级告警预览中的阈值和时长，增加 `scripts/screenshot_emails.py --check-layout` 五种宽度的离线检查。
- 12 类通知统一采用紧凑版式，手机和电脑端均按行对齐标签与数值。余额类邮件在顶部展示余额和关联指标，有足够读数时在分隔线上方显示带金额和时间刻度的 24 小时折线。
- 修复 QQ 邮箱中「近 24 小时余额」小图出现破图图标的问题。折线由邮件正文的表格绘制，保留时间、金额刻度与充值回升，无需加载内嵌图片。
- Web 看板的余额走势支持悬停查看图下明细、框选时段和恢复完整范围。小程序预览接口同时返回近 24 小时的余额读数。

## [1.8.3] - 2026-12-13

- 余额净上升后用新余额和上升前达标的耗费速率估算可用时长。CLI、汇总、余额邮件和两个 Web 接口共用七天主口径、24 小时备用及费率来源。沿用费率到期后恢复滚动估算。
- 从消费中剔除可疑的孤立急跌急返，修复坏点后旧断档状态残留。低余额遇持续高耗时使用达标的近期费率。只在供电状态明确为停供时排除非正余额持平区间。
- SQLite 向后兼容保存可选的累计用电和电价。独立计量折算默认关闭，旧读数和未经核验的数据继续按余额估算。
- [充值专项修复与验收](docs/20-预计可用时长充值专项修复报告.md)记录了对照用例、回退边界和本机升级验证。

## [1.8.2] - 2026-12-11

- 四级预警按有效采样时长折算日均消费，部分日按实际小时计入，覆盖不足时暂停估算。
- 日报、周报、CLI 和 Web 看板的时长估算跳过长断档及可见充值区间。最新数据过期时暂停预测，余额耗尽时显示 0 小时。
- 日均消费保留计算精度，金额和时长在输出时分别舍入。

## [1.8.1] - 2026-12-10

**修复日报 / 周报重复发送**：22:00 日报到点后每轮轮询都发一封，60 秒轮询下一晚连发 120 封。
版本号 1.8.0 → 1.8.1（缺陷修复，走修订号）。

### 现象

2026-12-10 22:00 起，两个容器同时运行且共用 `dezhi-state` 卷：

| 容器 | 启动命令 | restart | 轮询 | 22:00 后行为 |
|---|---|---|---|---|
| `dezhi-electricity` | `watch --interval 1800` | unless-stopped | 30 分钟 | 22:00:04 发 1 封 |
| `suspicious_elion` | `watch --interval 60` | no | 60 秒 | 每轮一封，22:05 已发 10 封 |

`meta.daily_summary_date` 一直在写（`updated_at=22:05:17`），但没有任何代码读它。

### 根因

1. **代码回归（1.5.0 引入）**：`7664767` 为取消告警邮件数量上限，把 `daily_due` /
   `weekly_due` 的去重判定整行删除。日报 / 周报是定时任务，语义本就是「到点一封」，
   跟着告警一起放开属于误伤。`mark_sent()` 保留写键但注释写明「不再拦截发送」。
2. **运维残留（放大 30 倍）**：`suspicious_elion` 创建于 10:55:07，名字由 Docker 随机生成
   （未指定 `--name`），`restart=no`，对应 1.8.0 提交信息里「容器内实测 --interval 60」
   那次验证，结束后未 `docker rm`。1.8.0 把 `min_interval_seconds` 默认改为 0 后 60 秒真正生效
   （原会被抬到 300 秒），于是安静跑了一整天。

### 修复

- `dezhi/summary.py`：`daily_due` 恢复按自然日去重，`weekly_due` 恢复按 ISO 周去重；
  新增 `claim_summary()` / `release_summary()` / `_dedup_value()`。
- `dezhi/store.py`：新增 `meta_claim()`（单条 SQL 原子占位，靠 SQLite 写锁串行化，
  `rowcount == 1` 判定抢占成功）与 `meta_release()`（仅当值仍是自己占的才删除）。
- `cli.py` `_maybe_summaries()` 先抢占本周期的独立去重键再发送。成功后保留占位，
  构建或发送报错时释放，供下一轮重试。已有的日报日期和周报周次标记继续生效。
- 告警类邮件（余额 / 高耗 / levels / repeat / token 失效）**行为完全不变**，仍无任何数量上限。

### 为什么需要原子占位

`meta_get` + `meta_set` 两步走挡不住多进程共享卷：两个进程可能同时读到「今天还没发」，
然后各发一封。`daily_due` 只做前置过滤（省掉无谓的报表构建与图表渲染），
真正防并发靠 `claim_summary`。

### 验证

- `pytest -q` → **297 passed**（原 293 + 新增 4 个去重 / 并发 / 回滚用例）
- `scripts/acceptance.py` → **31 PASS / 0 FAIL / 6 SKIP**（P7-2 改为断言按天去重）
- `scripts/verify_daily_once.py` 在 5 轮 × 8 进程中使用真实调度和同一个临时 SQLite 库。
  每轮所有进程先通过到期检查，再争抢占位，模拟投递记录中日报和周报各一封。
  脚本还验证日报发送失败后可重试、周报无需重发，以及下一天和下一周恢复发送。

### 运维

残留容器已 `docker stop suspicious_elion`；它启动时带 `--rm`，停止即自动销毁
（`docker events` 可见 `stop → die → destroy`），**无需再 `docker rm`，也不会被重启**。
教训：验收用的临时容器别只看 `docker ps`，`docker ps -a` 也要定期看。

---

## [1.8.0] - 2026-12-10

**日请求次数与 QQ 邮件发送条数取消全部上限**：轮询频率下限移除，日请求次数不受任何约束。
版本号 1.7.0 → 1.8.0（能力变更，走次版本）。

### 变更

- **轮询频率下限移除**：`cli.py` 原 `normal = max(300, ...)`（5 分钟）与
  `low = max(1800, ...)`（30 分钟）两处硬编码改为读新配置 `watch.min_interval_seconds`，
  **默认 `0` = 不限制**。`--interval` / `--low-interval` 可任意调低。
- 新增 `watch.min_interval_seconds`（`dezhi/config.py` DEFAULTS、`config.example.yaml`、
  本机 `config.yaml` 三处同步），作为**一键回滚开关**：设成 300 / 1800 即恢复原下限。
- `doctor` 新增「频率下限」显示（`无限制` 或具体秒数）；`rate_limit` 行改为
  「日请求次数与邮件发送条数均不受任何上限约束」。
- `watch` 启动日志新增 `floor=none|{N}s` 字段。
- `scripts/acceptance.py` P7-4 新增断言 `min_interval_seconds == 0`。
- 版本相关默认值同步：`verify-upgrade.py`（`--expect-version` / `--expect-image`）、
  `build-image.ps1`、`build-private-image.ps1` 全部改为 `1.8.0`。

### 邮件发送（1.5.0 起已无上限，本次复核确认）

- 代码审计确认：`dezhi/alert.py` 中所有 `status="suppressed"` 的 reason **仅有
  `quiet_hours` 一种**（静默时段，属时间窗口策略，非数量上限）。
- 1.5.0 已移除 `min_interval_hours`、`repeat.interval_minutes`、`spike.cooldown_hours`、
  `levels.repeat_interval_minutes`；配置里残留这些键会被静默忽略。
- 本机 `repeat` / `spike` / `levels` 三档的 `ignore_quiet_hours` 均为 `true`，
  即低余额、高耗、四级预警**夜间照发**；5 元普通告警静默期挂起后**补记**，邮件不丢。
- 结论：**QQ 邮件发送条数不受任何上限约束，本次无需改动代码。**

### 风险（明确知悉）

- 高频轮询可能触发平台风控，token 返回 `103` 后**无法自动续期**（C 端只有短信验证码 +
  `wx.login()`，无密码登录），届时是「查不到」而非「查更多」，需更新 token。
- 未填 `room.id` / `room.type` 时每次查询会退回 2 次请求，请求量翻倍。
- 保留 `min_interval_seconds` 就是为了在风控出现时能立刻降频，无需改代码。

### 运维

- 升级前镜像打 `rollback-1.7.0-private`；数据卷 `dezhi-state`（`external: true`）不动。

---

## [1.7.0] - 2026-12-10

**轮询频率 60 → 30 分钟**：余额查询从每小时一次改为每 30 分钟一次，结果照常落库
`.state/readings.db`。版本号 1.6.0 → 1.7.0（新增采样密度，走次版本）。

### 变更

- `watch.interval_minutes` 默认值 `60 → 30`（`dezhi/config.py` DEFAULTS、`config.example.yaml`、
  本机 `config.yaml` 三处同步）；`watch.low_interval_minutes` 保持 `30`。
- `docker-compose.yaml` 与 `Dockerfile.private` 的启动命令 `--interval 3600 → 1800`。
  **这两处是硬覆盖，优先级高于 `config.yaml`，不改则配置改动不生效。**
- `cli.py` 的 `--interval` 兜底默认值与 `doctor` 文案同步为 30 分钟。
- `scripts/acceptance.py` P7-4 断言 `interval_minutes == 30`，返回值文案同步。
- `scripts/verify-upgrade.py` `--expect-version` 默认值 `1.6.0 → 1.7.0`；
  `scripts/build-image.ps1` / `build-private-image.ps1` 默认标签同步为 `1.7.0` / `1.7.0-private`。

### 影响面（已确认无需改动）

| 能力 | 为何不受影响 |
|---|---|
| 落库 | `DezhiService.balance(save=True)` 每次查询都 `store.save()`；`UNIQUE(room_code, fetched_at)` 为秒级，30 分钟间隔不会撞唯一键 |
| 短时高耗 | `alert.spike.min_gap_minutes=20` / `max_gap_minutes=90`，30 分钟间隔落在判定区间内 |
| 低余额提醒 / 日报周报窗口 | `sample_interval_minutes()` 取实测下四分位自适应，窗口 = `max(60, 2×interval+5)` → 30 分钟轮询自动得 65 分钟窗口，无需改算法 |
| 四级预警 | `alert.levels.stale_after_minutes=180` 远大于 30 分钟间隔，不会误判数据过期 |
| 日报/周报调度 | `next_summary_wake()` 与轮询周期解耦，22:00 唤醒逻辑不变 |
| 邮件发送上限 | 1.5.0 已全部取消，不存在「频率翻倍触发限流」问题 |

### 约束与代价

- 请求量从 24 次/天升到 **48 次/天**（房间三要素已缓存，每次查询 1 次 HTTP 请求），
  仍在单账号 ≤50 次/天约束内，但**已无进一步提速空间**。
- `watch.low_interval_minutes` 与正常档同为 30 分钟，**低余额档不再有额外加速**
  （`cli.py` 的 `max(1800, ...)` 硬下限即请求预算下限）。
- 未填 `room.id` / `room.type` 时每次查询会变成 2 次请求 = 96 次/天，**超预算**，
  必须填全房间三要素。

### 运维

- 升级前镜像打 `rollback-1.6.0-private` 标签；数据卷 `dezhi-state`（`external: true`）不动，
  历史 readings / alerts 零丢失。

---

## [1.6.0] - 2026-12-10

**邮件通知全面视觉与内容重构**：12 类邮件统一到一套「Modern SaaS / 卡片式」设计语言，
补齐标题规范、信息层级、图表与纯文本一致性。版本号 1.5.0 → 1.6.0（新增能力，走次版本）。

### 新增

- `dezhi/mailui.py` 成为唯一视觉层：设计令牌（品牌蓝 / 四级状态色 / 灰阶 / 字号刻度）
  与 table 组件（品牌头、Hero、统计卡片、明细表、图表块、提示条、命令块、页脚）。
- `mailui.stat_grid` 支持可选的第四个元素 `tone`，环比指标按语义着色
  （电费上涨橙、下降绿），三元组调用保持原行为。
- `mailui.command_block`：Token 失效邮件里的命令按行展示，缩进用 `&nbsp;` 硬编码，
  不依赖 `white-space`（QQ 邮箱会重写）。
- `dezhi/charts.build_balance_chart`：近 7 天余额折线图（`cid:chart_balance`），
  少于 3 个读数直接返回 `None`，不画只有两个点的假趋势。
- `summary.build_daily_summary` 增加 `today` / `today_start`：00:00 起的今日窗口，
  与「最近 24 小时」区分开（日报 22:00 发出时两者差 2 小时）。
- `scripts/preview_emails.py`：12 类邮件脱敏预览，同时输出 `*.html`（真实 cid 形态）
  与 `*.preview.html`（cid 改写成本地 PNG，浏览器可直接看）。
- `scripts/screenshot_emails.py`：用本机 Edge/Chrome 无头模式输出 760px 桌面端与
  375px 手机端截图，自动裁掉底部空白；窄屏走 iframe 包装绕开 Chromium 500px 窗口下限。
- `scripts/check_email_compat.py` 新增三项检查：ISO 机器时间戳泄漏、标题品牌前缀重复 /
  超长、`*.preview.html` 排除（预览版图片必然不是 cid）。

### 变更（邮件内容）

| 邮件 | 改动 |
|---|---|
| 四级预警 / 恢复 | 顶部卡片从 3 张改 2 张（阈值 + 预计可用），去掉重复的「数据更新时间」；预计可用只放小时、天数进副标题；余额变化数值列去掉「（充值/增加）」括号；分析区补「近 7 天日均用电」 |
| 低余额重复提醒 | 新增「较上次提醒」卡片：从上一条已发送提醒反推余额变化与间隔；无历史时退化为「较上一条读数」；Hero 副标题优先显示「距上次提醒 N 分钟」 |
| 短时异常高耗 | 新增「与平时用电对比」：近 7 天日均 ÷ 24 得平时速率，并给出倍数；无历史时明确写「暂无法对比」；删除与卡片完全重复的明细表 |
| 每日用电报告 | Hero 改为「今日累计电费」，今日覆盖不足时退回「最近 24 小时」并说明原因；新增今日三项卡片、24 小时对比、消费分析三段；明细只保留口径信息 |
| 每周用电分析 | Hero 锚定「近 7 天累计电费」；环比卡片按方向着色；图表 + 文字结论 + 精简明细，标题带统计区间 |
| Token 失效 | 操作步骤与命令块分离；命令按行展示、不再 `word-break:break-all` 断词；明细只保留房间与错误摘要 |
| 邮件通道自检 | 改用统一模板（此前是裸文本），带品牌头、状态徽标与通道信息 |
| 旧两级兜底告警 | 卡片改 2 列、预计可用拆分小时 / 天数；仅在四级链路异常时作为兜底 |

### 变更（标题）

统一为 `【德智用电】房间 通知类型（关键数字）`，品牌前缀只出现一次：

```
【德智用电】DEMO-ROOM 电费余额偏低提醒（余额 1.76 元）
【德智用电】DEMO-ROOM 电费余额紧急预警（余额 0.85 元）
【德智用电】DEMO-ROOM 电费即将耗尽，请立即充值（余额 0.20 元）
【德智用电】DEMO-ROOM 电费已充值（余额 20.00 元）
【德智用电】DEMO-ROOM 低余额提醒（余额 2.50 元）
【德智用电】DEMO-ROOM 短时异常高耗提醒（4.50 元/小时）
【德智用电】DEMO-ROOM 每日用电报告（12-09）
【德智用电】DEMO-ROOM 每周用电分析（12-02 ~ 12-09）
【德智用电】系统 Token 失效提醒（余额监控暂停）
【德智用电】邮件通道自检
```

### 变更（图表）

- 图宽从 7.2in / 150dpi（1080px）改为 5.5in / 110dpi（≈605px）：
  邮件正文显示宽度是 552px，原来等于把 8pt 轴标签缩成 8px 的蚂蚁字。
- 余额折线最多 4 个刻度，跨度 > 48 小时用 `MM-DD`，否则 `HH:MM`。
- 日报 / 周报此前完全没有图表，现在复用 `dezhi.charts` 生成两张柱状图；
  四级预警在原有两张柱状图之外增加余额折线（历史足够时）。

### 修复

- `mailui._td` 返回裸 `<td>`：连续多个会被浏览器并进同一个隐式行，导致品牌头、
  Hero、卡片、页脚横向挤成一行（实测截图确认）。改为返回完整 `<tr><td>…</td></tr>`。
- `detail_table` 的 `overflow:hidden` 在 QQ 邮箱里会裁掉圆角外的内容，已移除。
- 汇总邮件「统计时间」显示 `2026-12-09T22:00:00+08:00`，改为 `2026-12-09 22:00`。
- 日报 / 周报明细表与卡片重复展示同一批数字，明细收敛为口径信息。
- 高耗邮件「窗口花费 4.50 元 / 60 分钟」与卡片重复，已合并。
- 删除死模板 `notify.render_report`（`cli.py` 导入但零调用，与日报模板重复）。

### 兼容性

- 邮件仍为 `multipart/alternative`：`text/plain` + `text/html`，
  图片走 `multipart/related` + `cid:`，无外链、无 JS、无 `<style>`、无 flex/grid。
- 纯文本与 HTML 由同一份字段列表渲染；`scripts/check_email_compat.py` 会逐封比对
  HTML 可见数值是否都能在纯文本里找到。
- SMTP 配置、发送接口 `EmailNotifier.send(subject, body, html, images)`、告警阈值、
  去重 / 静默机制、余额计算口径全部未改。

### 验证

- `pytest -q` → **291 passed**（新增 `tests/test_email_visual.py` 18 项 + 日报午夜边界 1 项）。
- `python scripts/acceptance.py` → **31 PASS / 0 FAIL / 6 SKIP**。
- 12 类邮件预览 + 24 张桌面/手机截图人工检查：无溢出、无卡片错位、无数字截断。
- 兼容性静态检查 12/12 通过（含 CID、内联样式、无外链、UTF-8、纯文本一致性）。
- 镜像 `dezhi-electricity:1.6.0-private` 已构建并切换，卷内历史数据零丢失。

---

## [1.5.0] - 2026-12-10

**移除邮件发送的全部速率 / 数量上限**：系统不再对发送数量做任何拦截或报错，
每次命中阈值都发一封。版本号 1.4.0 → 1.5.0（行为变更，按语义化版本走次版本）。

### 移除（7 处拦截点）

| 位置 | 原拦截逻辑 |
|---|---|
| `dezhi/alert.py` `_evaluate_balance` | 同金额去重 `same_amount` + `min_interval_hours`（6h） |
| `dezhi/alert.py` `_evaluate_repeat` | `repeat.interval_minutes`（30min）→ `repeat_interval` |
| `dezhi/alert.py` `check_spike` | `spike.cooldown_hours`（2h）→ `cooldown` |
| `dezhi/alert.py` `_process_levels` | 同级 `same_level` + 降级 `level_downgrade` 抑制 |
| `cli.py` `notify_auth_failure` | `auth_failure.min_interval_hours`（6h）节流 |
| `dezhi/summary.py` `daily_due` | 按天去重 `DAILY_KEY` |
| `dezhi/summary.py` `weekly_due` | 按 ISO 周去重 `WEEKLY_KEY` |

### 变更

- 配置项删除：`alert.min_interval_hours`、`alert.auth_failure.min_interval_hours`、
  `alert.repeat.interval_minutes`、`alert.spike.cooldown_hours`、
  `alert.levels.repeat_interval_minutes`（`config.py` DEFAULTS、`levels.py`、
  `config.yaml`、`config.example.yaml` 同步清理）。
- `LevelConfig` 去掉 `repeat_interval_minutes` 字段，`load_level_config` 不再校验它——
  **残留旧键静默忽略，不再抛 `ConfigError`**，老配置可直接启动。
- 四级预警 reason 细分：`level_upgrade` / `level_repeat` / `level_downgrade`，
  状态仍落 `meta` 表（供恢复判定），但不再抑制任何发送。
- 日报 / 周报到点后**每次轮询都发**（原为每天 / 每周一封）；
  `mark_sent` 仍写 `meta` 留痕，但不再参与拦截。
- 清理死代码：`alert.py` 的 `_parse_dt()` 与 `timedelta` 导入已无引用。

### 保留（不属于速率 / 数量上限）

阈值判定（10/5/3 元 + 四级阈值）、静默时段 `quiet_hours` + `defer_in_quiet` 挂起补记、
`enabled` 开关、SMTP 失败重试、恢复通知状态机、`watch.*` 轮询间隔、
网关 HTTP 限流（`client.RateLimiter`，与邮件无关）。

### 验证

- `pytest -q` → **272 passed**（原 270 + 2 个「残留配置键被忽略」回归用例）；
- `python scripts/acceptance.py` → **31 PASS / 0 FAIL / 6 SKIP**；
- `python cli.py doctor` 新增 `rate_limit : 已取消` 行；
- 端到端：四级同等级连查 5 次、3 元档间隔 1 分钟连查 3 次、旧两级同金额连查 3 次，
  全部 `sent`；
- 镜像 `dezhi-electricity:1.5.0-private` 已构建并切换，卷内数据 50 → 51 条读数、
  `integrity_check=ok`，`verify-upgrade.py` 8 PASS / 0 FAIL。

### 注意

静默期结束后现在会发 **2 封**（补记挂起项 + 本次读数），此前靠同金额去重拦掉第二封。
若需恢复汇总「每天一封」，把 `daily_due` / `weekly_due` 的去重加回即可。

---

## [1.4.0] - 2026-12-09

把工作区中已完成但**尚未进入任何镜像**的一轮功能（4 个新模块、3 项新配置）同步进镜像，
版本号 1.3.3 → 1.4.0（新增能力，按语义化版本走次版本）。

> 背景：1.3.3-private 镜像构建于 15:09，而 `levels.py`(16:00) / `charts.py`(16:04) /
> `digest.py`(16:16) 与 `requirements.txt`(16:04，新增 tzdata + matplotlib) 均在其后产生。
> 旧镜像缺 3 个模块与 matplotlib，且内置 `config.yaml` 无 `alert.levels` / `stats.charts` /
> `stats.runtime`，四级预警实际未启用；`cli.py` 已硬依赖新模块，旧镜像跑新代码会 ImportError。

### 新增

- `dezhi/levels.py`：四级余额预警（低余额 3.00 / 紧急 1.00 / 即将断电 0.30 / 耗尽 0.00），
  同级只发一次、升级立即发、回到 `recovery_threshold` 以上才发恢复通知；状态落 `meta` 表
  （`alert:level:<room>`），**无 schema 变更**，老库直接兼容。
- `dezhi/charts.py`：邮件内嵌 PNG 图表；缺 matplotlib 或 CJK 字体时自动降级为英文标签 / 纯文字。
- `dezhi/digest.py`：告警邮件的汇总数据块（变化量 / 今日花费 / 均值 / 窗口用量 / 可用时长）。
- `dezhi/runtime.py`：可用时长优化估算（已在 1.3.x 以 shadow 引入，本次随镜像正式打包）。
- `scripts/verify-upgrade.py`：新增 `C2b` 版本断言（原先 C2 只打印不断言，旧代码也能 PASS）
  与 `C8` 新增能力检查（模块齐全 / matplotlib / 配置键）。

### 变更

- `requirements.txt`：新增 `tzdata>=2024.1`（zoneinfo）与 `matplotlib>=3.8`（邮件图表）。
- `Dockerfile` / `Dockerfile.private`：安装 `fonts-noto-cjk`，避免图表中文标签出现豆腐块。
- `config.yaml`（本机）：补 `room.device_id`（留空，邮件「电表」显示「-」）、`stats.charts`、
  `stats.runtime.mode: shadow`（与 1.3.x 口径一致，未切换展示）。
- `docker-compose.yaml`：镜像标签 `1.3.3-private` → `1.4.0-private`；`dezhi-state` 保持
  `external: true`，compose 不会新建同名卷覆盖历史数据。
- `scripts/build-private-image.ps1` / `build-image.ps1`：默认标签同步至 1.4.0。

### 数据安全

升级仅替换容器与镜像层，**历史数据全部在外部命名卷 `dezhi-state`（`/app/.state`）**，
不随镜像重建而变化。本次升级前已做：`VACUUM INTO` 在线快照 →
`dist/backup-2026-12-09-pre-1.4.0/readings.db`，并导出 `pre-state.json` 基线
（36 条读数 sha256 `7510b647…`、22 条 alerts sha256 `3949a4a9…`、integrity ok）。

### 验证

- `python -m pytest -q` → **270 passed**。
- 升级后 `python scripts/verify-upgrade.py --baseline dist/backup-2026-12-09-pre-1.4.0/pre-state.json`
  → 见本次交付记录。

---

## [1.3.3] - 2026-12-09

修复 3 元提醒邮件「预计可用」整行消失（线上 2026-12-09 14:48 实测：余额 1.79 元，
邮件正文只有房间 / 余额 / 阈值 / 最近 65 分钟 / 时间 5 行）。版本号 1.3.2 → 1.3.3，
`stats.runtime.mode` 仍为 `shadow`，**未切换展示口径**。

### 修复

- `dezhi/notify.py`：
  - `render_repeat()` 新增第 2 优先级分支：旧口径（近 7 天日均）给不出数、但
    `runtime.hours_p50` 已算出时，用新算法补位并在「估算依据」标注「备用估算」。
    shadow 模式在旧口径有值时仍按旧格式展示，观感不变。
  - `render_repeat()` / `render_alert()`：两条链路都算不出时不再静默删行，
    改为输出「数据不足（近 7 天仅覆盖 X.X 天，需 ≥Y.Y 天；读数继续积累后自动恢复）」。
  - 抽出 `_estimate_rows()`，on 模式与备用估算共用同一套 P50 / 保守值 / 截断（≥）渲染。
- `dezhi/summary.py`：`repeat_context()` 返回新增 `avg_window`
  （`coverage_hours` / `required_hours` / `samples` / `sufficient` / `window_days`），
  供邮件说明「差多少覆盖」。
- `cli.py`：`deliver_email()` 调 `render_repeat()` 时把 `unify_runtime_caliber()`
  的兜底 `days_left/hours_left` 合并进 payload（context 的非空值优先），
  修复「CLI 算出了兜底值却没传进模板」的断链。

### 根因

三条链路同时失效：① 7 天窗口要求 75% 覆盖（126h），部署仅 24.1h → `avg7=None`；
② 默认 `shadow`，新算法算出 26.27h 但按约定不上屏；③ 模板两个分支都不命中 → 整行不追加。

- `scripts/build-private-image.ps1`：新增 `Invoke-Native` 包装。Windows PowerShell 5.1 在
  `$ErrorActionPreference="Stop"` 下会把 docker 写到 stderr 的第一行进度当成
  `NativeCommandError` 抛出，脚本中断但镜像仍在后台构建完（本次实测踩到）；
  包装内局部把 EAP 调回 `Continue`，统一按退出码判成败。
- `scripts/verify-upgrade.py`（新增）：升级后只读自检，C1 容器/镜像、C2 版本、
  C3 卷挂载、C4 `integrity_check`、C5 与 `pre-state.json` 基线比对历史读数与 alerts 哈希、
  C6 读数新鲜度、C7 邮件「预计可用」冒烟；存在 FAIL 时退出码 1。

### 验证

- `python -m pytest -q` → **200 passed**（新增 `tests/test_email_runtime_field.py` 6 项，
  覆盖 D1–D4 四条链路，含冷启动端到端复现）。
- `python scripts/acceptance.py` → 离线 31 PASS / 0 FAIL / 6 SKIP。
- 镜像：`dezhi-electricity:1.3.3-private` 构建（54,725,120 B，
  SHA256 `b1d836d4…`）并切换为当前运行；升级前 `VACUUM INTO` 快照 +
  `pre-state.json` 基线，升级后 `verify-upgrade.py` → **7 PASS / 0 FAIL**，
  历史 33 条读数与 20 条 alerts 哈希逐字节一致。

---

## [1.3.2] - 2026-12-09

修复「预计可用时长」的 3 个 P0 与 6 个 P1/P2 缺陷（docs/14），版本号 1.3.1 → 1.3.2。
本版本仍为 `stats.runtime.mode: shadow`，**未上线**新口径；3 元邮件展示的仍是旧口径。

### 修复

- `dezhi/runtime.py`：
  - **P0-1** 移除 `min_rate` 上抬：`rate <= min_rate → continue` 改为 `rate <= 0`。
    低耗房间不再出现「时间推进、余额不扣」的免费小时（实测 +48.5% 高估的根因）；
  - **P0-2** `_intervals` 保留 `delta == 0` 的零消费区间并计入 `_daily_profile` 覆盖率。
    `amount` 只有 2 位小数，0.01 元 = 持续 1 小时的 18.2 W 负载，待机房间不再永久 fallback；
  - **P0-3** `_time_to_empty` 触达 `max_horizon_days` 时返回上限值并置 `truncated=True`，
    不再静默返回 `None` 让调用方回退到偏差最大的旧口径；
  - **P1-1** `r_recent` 改为比率估计量 `Σdelta/Σgap`，纳入零消费区间、排除充值；
    逐区间速率中位数只保留用于异常检测与置信度；
  - **P1-6** `scale` 分母改为「历史画像在同一近期窗口上的平均速率」（`_profile_window_rate`），
    不再用当前单小时画像速率与 6 小时均值错配；
  - **P1-5** 新增 `_bucket_shares()` / `_daily_totals()`，日归属按 `(自然日, 小时)` 桶分摊，
    跨午夜区间不再整段记到结束日；
  - **P2-1** `sigma == 0` 且近期样本 ≥3 时置信度封顶 `medium` 并记 note（0.01 元量化导致
    区间速率全同，不是数据质量好）。
- `dezhi/summary.py`：
  - **P1-2** `_avg_per_day()` 分母改为 `coverage_hours / 24`，不再固定 ÷7。
    126h 覆盖、真实 4.00 元/天时，日均从 3.00 修正为 4.00（可用时长高估 33.3% → 0）。
- `cli.py`：
  - **P1-3** 新增 `unify_runtime_caliber()`，`cmd_balance` / `cmd_watch` 的「预计可用」
    优先复用 `repeat_context()` 的同源结果；context 给不出数时回退 `runtime_for()`，
    不再让同一轮邮件出现两套日均口径。

### 验证

- `python -m pytest -q` → **194 passed**（新增 9 项缺陷回归，每项均验证过修复前失败）。
- `python scripts/eval_runtime_estimators.py --json .state/eval_after.json`：
  `C · runtime.py 现实现` 与 `C'' · 修复版` 在 8 个场景全部追平（MAPE 差 ≤ 0.2pp）：
  diurnal 61.6% → 8.5%、lowpower 20.0% → 5.5%、lag 不可用 → 15.4%（可用率 100%）。
- 邮件自洽：126h 覆盖、余额 20 元 → 4.00 元/天 × 5.0 天 = 20.00（误差 0%）。

### 已知限制

- **P2-5 未修**：`max_gap_minutes=180` 仍使稀疏采样（真实库中位 4 分钟、最大 23 小时）
  的 C 口径不可用，这是上线阻塞项。候选方案实测见 `.state/p25_experiment.py`：
  `max_gap=360` 时 sparse 可用率 100%、MAPE 2.9%，建议配合「C 不可用降级 A」兜底。
- P2-2（单位校验下沉 SQL）、P2-3（`status` 过滤）未做。
- `config.yaml` 未显式写 `stats.runtime` / `stats.timezone`，未配置等价 `shadow`。

---

## [1.3.1] - 2026-12-09

修复「最近 60 分钟」窗口长期误判「数据不足（实际覆盖 0.0 小时）」。版本号 1.3.0 → 1.3.1。

### 修复

- `dezhi/store.py::window_usage()`：
  - `samples < 2` 时不再只返回硬编码的 `coverage_hours=0.0`，同时保留 `first_at`/`last_at`
    并新增 `prev_at`（窗口起点之前最近一条读数），让上层能区分「采集断档」与「覆盖率不够」；
  - 新增 `max_gap_minutes`（窗口内最大相邻间隔），用于识别窗口内部断档。
- `dezhi/summary.py`：
  - `WindowUsage` 新增 `max_gap_minutes` / `required_hours` / `prev_gap_minutes`，
    `as_dict()` 输出 `window_minutes`；
  - `window()` 新增 `min_samples=2` 与 `min_span_hours` 参数：门槛降为
    `min(窗口 × 75%, min_span_hours)`，且必须 `samples >= 2`。**不传 `min_span_hours` 时行为不变**，
    日报 / 周报口径不受影响；
  - 新增 `sample_interval_minutes()`：实测采样间隔取**下四分位**（断档只制造大间隔，
    中位数会被污染，样本少时还会退化成均值）；
  - `repeat_context()` 窗口自适应为 `max(60, 2 × 实测间隔 + 5 分钟)`，按一个采样周期判定充分；
    实测间隔上限 `max(4 × 计划间隔, 240 分钟)`；5 分钟容差用于吸收轮询时间戳漂移
    （实测每次 +2~4 秒，会把 t-2×间隔 的读数挤出窗口）；数据不足时打 INFO 日志。
- `dezhi/notify.py`：
  - `_usage_text()` 区分三种情况，不再把「窗口内没有第二条读数」说成「覆盖 0 小时」：
    `读数不足（窗口内仅 N 条；上一条读数在 X 前，采集断档 / 刚好落在窗口外）`、
    `仅覆盖 X 小时 / 目标 Y 小时`、完整值；
  - `render_repeat()` 行键从写死的「最近 60 分钟」改为动态 `最近 {window_minutes} 分钟`。
- `dezhi/cli.py::cmd_watch()`：新增 `_last_known_amount()`，查询失败时用库里最后一条读数的余额
  决定快慢档，不再因 `reading is None` 退化成 normal（60 分钟）——原逻辑会把一次网络抖动
  造成的断档直接翻倍。

### 根因

30 分钟轮询 + 固定 60 分钟窗口 + 75% 覆盖率门槛自相矛盾：`coverage = last_at - first_at`
在 30 分钟轮询下最大只有 0.5 小时，永远达不到 0.75 小时。线上实测 15 个历史窗口
`sufficient` **全部为 False**，该指标自上线起从未成功过。

### 测试

- 新增 `tests/test_window_coverage.py`（11 例）：30 分钟轮询判充分、1 条读数必须判不足、
  `prev_gap` 断档证据、`max_gap` 内部断档、下四分位抗断档、窗口自适应、断档文案、
  部分覆盖文案、动态窗口标签。
- 全量 `pytest -q` → 185 passed；`scripts/acceptance.py` → 31 PASS / 0 FAIL / 6 SKIP。
- 真实库复算：充分 **0/15 → 14/16**，剩余 2 例为真实采集断档（3.5 小时 / 2.5 小时）。

---

## [1.3.0] - 2026-12-09

3 元告警「预计可用时长」优化算法落地（docs/12 Phase 1，默认 shadow 模式）。版本号 1.2.2 → 1.3.0。

### 新增

- `dezhi/runtime.py`：优化估算模块。近期 6h 加权中位速率 + 近 7 天逐日消费中位数
  `D_hist` + 24 小时消费画像 `p_hour`（按配置时区归桶、3h 环形平滑）+ 收缩融合
  `scale = w×(r_recent/r_hist_now)+(1-w)` + 按小时时间积分求 `T` + P75 消费情景保守值 `T_cons`；
  异常值只按物理上限（默认 50 元/h）过滤，MAD 仅用于置信度；
  数据不足逐级降级 blend → hist → recent → fallback；
  非货币单位（如 kWh）读数整体拒绝。
- `dezhi/store.py`：`readings_between()` 按时间范围取读数（解决 `history(limit=2000)`
  在 1 分钟级采样下截断 7 天窗口的问题）。
- `summary.repeat_context()` 新增 `cfg` 参数：按 `stats.runtime.mode` 三态工作——
  `off` 不计算；`shadow`（默认）计算并记 INFO 日志对比、邮件仍展示旧口径；
  `on` 邮件切到新算法 P50，新算法 fallback 时自动回退旧结果。
- `notify.render_repeat()`：`mode=on` 时展示「约 X 小时（Y 天），保守 Z 小时」+ 估算依据。
- 配置：`stats.runtime.*`（mode/recent_hours/history_days/...，全部有默认值，可零配置启用）。
- `doctor` 新增 `runtime:` 自检行（mode/窗口/收缩/上下界/物理上限）。
- `scripts/backtest_runtime.py`：新旧口径滚动回测（MAE/MAPE/bias + 耗尽子集的
  T_p50 MAPE 与保守覆盖率），只读本地库。
- `tests/test_runtime.py`：docs/12 §11 RT-01~RT-12、RT-14~RT-17 共 23 项
  （RT-13 工作日/周末画像属 Phase 2）。

### 修复

- `DezhiService.trend()` 新增 `now` 注入参数并传入 `daily_burn`；
  `test_trend_reports_window_and_days_left` 原先依赖真实墙钟，fixture 日期一过即失败
  （时间炸弹），现已注入固定时钟。
- 依赖：新增 `tzdata>=2024.1`——Windows/容器无系统 IANA 时区库时
  `stats.timezone`（默认 Asia/Shanghai）解析失败会静默回退进程时区。

### 兼容性

- 3 元 repeat 触发逻辑、`days_left`/`hours_left` JSON 字段、旧邮件格式全部不变；
  `estimate_runtime()` 保留供 report/trend 使用；
  未配置 `stats.runtime` 时等价于 `mode: shadow`（只多一条 INFO 日志与一次本地计算）。

### 测试与验收

- 测试 151 → 174 passed（新增 23 项 runtime 回归 + 1 项 trend 时钟修复）。

---

## [1.2.2] - 2026-12-08

Token 失效主动提醒。版本号 1.2.1 → 1.2.2。

### 新增

- `watch` 捕获 `103` 后不再只写日志：按 `alert.auth_failure` 发送提醒邮件，
  配置了 `alert.webhook` 时同时推送；
  - 默认 `enabled: true`，同一失效状态每 6 小时最多提醒一次；
  - 邮件包含房间、网关、错误、发生时间，以及更新 token 和重建容器的步骤；
  - 任一查询恢复成功后自动清空节流键，下次失效立即提醒；
  - 邮件未就绪时退回 webhook / 日志，不中断 `watch` 循环。
- 一次性命令（`balance` / `report` / `rooms` 等）遇到 `103` 时输出
  「token 已失效，请更新 token」并以退出码 1 结束。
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
  但 C 端没有密码入口，使用者会被引向一条走不通的路。现明确提示本地无 token，
  需要补充 `DEZHI_TOKEN`。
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

- `dezhi/client.py`：信封解析、业务码映射（100/103/999）、限流、指数退避、
  429 退避 ≥60s、连续 3 次失败熔断 600s、103 只重放一次
- `dezhi/auth.py`：token 三来源（config / 缓存 / 账号密码）、DPAPI 加密存储、
  旧明文格式自动迁移、无密码时先用旧 token
- `dezhi/balance.py`：三层解析（L1 显式路径 → L2 语义键名 → L3 数值启发）、
  命中路径写入 `source_path`、失败落盘
- `dezhi/probe.py`：端点探测，区分 404 / 999 / 103
- `dezhi/store.py`：SQLite `readings` 表、日均消耗、可用天数
- `dezhi/secure.py`：Windows DPAPI 封装（ctypes，零依赖）
- `cli.py`：doctor / login / rooms / balance / trend / probe / watch
- `tests/`：36 个用例，7 份真实结构 fixture
- `docs/00`–`docs/06`：交接、方案、验收标准、故障演练

### 关键结论

- 网关 `https://dm.example-electric.com`，C 端前缀 `/api/applet/**`
- 余额字段 `chargeTypeDetail.balance`，编码字段 `communicationCode`
- C 端无密码登录（短信 + `wx.login` code），token 需自行获取且无法自动续期
