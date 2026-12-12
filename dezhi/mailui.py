"""邮件视觉系统：统一的设计令牌 + table 布局组件。

为什么单独一个模块：
    8 类邮件（余额告警 / 重复提醒 / 短时高耗 / 日报 / 周报 / Token 失效 /
    report / 自检）共用同一套视觉语言，如果把 HTML 片段散落在 ``notify.py`` 里，
    改一个圆角要动 8 个地方，而且迟早出现「日报是蓝的、高耗是紫的」这种事故。

兼容性约束（QQ 邮箱网页端 + 手机端实测口径）：
    * 只用 ``<table>`` 布局，**不用 flex / grid** —— QQ 邮箱网页端会重写样式表，
      声明式布局在重写后经常塌成一行；
    * 样式内联，手机和电脑共用按行对齐的表格；不依赖外部 CSS / 字体库 / 图床；
    * 不用 ``<script>``、Canvas、``position:absolute``、``:hover`` 等需要浏览器
      执行或伪类支持的特性；
    * 圆角只用在「容器」上（QQ 邮箱会保留 table 的 ``border-radius``），
      阴影一律不用（Outlook 直接丢弃，效果不稳定且显得脏）；
    * 宽度写 ``width="100%"`` + ``max-width`` 双保险：Outlook 只认 width 属性，
      网页端与手机端认 ``max-width``。

调用方式：
    ``build_email(...)`` 返回一段完整 HTML（不含 ``<html>``/``<body>`` 外壳的
    「内容片段」或带外壳的完整文档，由 ``document`` 参数决定），内部按
    「品牌头 → Hero 数字 → 卡片组 → 图表 → 提示条 → 页脚」顺序拼装。
"""

from __future__ import annotations

import html as html_mod
import re
from itertools import groupby
from typing import Any, Iterable, Sequence

from .charts import CompactBalanceChart

# ---------------------------------------------------------------- 设计令牌
# 品牌蓝：系统标题、主要信息、辅助强调。所有邮件的「系统身份」都用它。
BRAND = "#2563eb"
BRAND_DARK = "#1d4ed8"
BRAND_SOFT = "#eff6ff"
BRAND_BORDER = "#dbeafe"

# 状态色：正常 / 提醒 / 紧急。等级越高越红，语义固定，不随邮件类型漂移。
OK = "#059669"
OK_SOFT = "#ecfdf5"
OK_BORDER = "#a7f3d0"

WARN = "#d97706"
WARN_SOFT = "#fffbeb"
WARN_BORDER = "#fde68a"

ALERT = "#ea580c"
ALERT_SOFT = "#fff7ed"
ALERT_BORDER = "#fed7aa"

DANGER = "#dc2626"
DANGER_SOFT = "#fef2f2"
DANGER_BORDER = "#fecaca"

DANGER_DEEP = "#991b1b"

# 灰阶：标题 / 正文 / 说明 / 辅助 / 边框 / 底色。
INK = "#111827"
INK_SOFT = "#374151"
MUTED = "#6b7280"
FAINT = "#9ca3af"
LINE = "#e5e7eb"
LINE_SOFT = "#eef0f3"
CARD = "#f9fafb"
PAGE = "#f3f4f6"
WHITE = "#ffffff"

FONT = (
    "-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Hiragino Sans GB',"
    "'Microsoft YaHei',Roboto,'Helvetica Neue',Arial,sans-serif"
)

# 统一的间距 / 圆角 / 字号刻度，避免每封邮件各写各的。
RADIUS = 8
RADIUS_LG = 12
GAP = 14            # 区块之间的纵向间距
PAD_X = 16          # 邮件内容左右内边距
PAD_Y = 12          # 区块上下内边距
FS_HERO = 28        # 核心数字
FS_TITLE = 16       # 邮件主标题
FS_SECTION = 13     # 区块小标题
FS_VALUE = 16       # 卡片数值
FS_LABEL = 12       # 卡片标签
FS_SUB = 11         # 辅助说明
FS_BODY = 13        # 正文

# 语义状态 → (主色, 浅底, 边框)。模板只传 status，不直接写颜色值。
STATUS_COLORS: dict[str, tuple[str, str, str]] = {
    "ok": (OK, OK_SOFT, OK_BORDER),
    "brand": (BRAND, BRAND_SOFT, BRAND_BORDER),
    "warn": (WARN, WARN_SOFT, WARN_BORDER),
    "alert": (ALERT, ALERT_SOFT, ALERT_BORDER),
    "danger": (DANGER, DANGER_SOFT, DANGER_BORDER),
    "critical": (DANGER_DEEP, DANGER_SOFT, DANGER_BORDER),
    "neutral": (INK_SOFT, CARD, LINE),
}

# 统计区的有色数值在浅色卡底上也要清晰可读。
STAT_VALUE_COLORS = {
    "ok": "#047857",
    "warn": "#92400e",
    "alert": "#c2410c",
    "danger": "#b91c1c",
}
STAT_QUANTITY_RE = re.compile(r"[+−-]?\d+(?:\.\d+)?(?:%| (?:kWh(?:/天)?|元(?:/小时|/天)?|小时|天))")

HEADER_COLORS = {"brand": BRAND_DARK, "critical": DANGER_DEEP, **STAT_VALUE_COLORS}


def status_colors(status: str) -> tuple[str, str, str]:
    """语义状态 → (主色, 浅底, 边框)；未知状态退回中性灰。"""
    return STATUS_COLORS.get(status, STATUS_COLORS["neutral"])


# ------------------------------------------------------------------ 基础件
def esc(value: Any) -> str:
    """HTML 转义；None 视为空串，避免 ``None`` 直接进正文。"""
    return html_mod.escape("" if value is None else str(value), quote=True)


def _td(style: str, inner: str, *, extra: str = "") -> str:
    """卡片表格里的一个**完整行**。

    必须自带 ``<tr>``：裸 ``<td>`` 连续出现时，浏览器会把它们并进同一个隐式行，
    于是品牌头、Hero、卡片、页脚全被挤成一行横向排列（实测截图确认）。
    """
    return f'<tr><td{extra} style="{style}">{inner}</td></tr>'


# ---------------------------------------------------------------- 品牌头部
def brand_header(
    *,
    title: str,
    subtitle: str = "",
    status: str = "brand",
    badge: str = "",
    meta: Sequence[str] = (),
    stamp: str = "",
) -> str:
    """状态色标题栏，时间靠右，房间及状态说明随宽度换行。"""
    color = HEADER_COLORS.get(status, status_colors(status)[0])
    details = " · ".join(esc(item) for item in (badge, subtitle, *meta) if item)
    details_html = (
        f'<div style="padding-top:5px;font-size:{FS_SUB}px;color:#ffffff;line-height:1.5;'
        f'overflow-wrap:anywhere;">{details}</div>' if details else ""
    )
    stamp_html = (
        f'<td valign="top" align="right" style="padding-left:8px;color:#ffffff;'
        f'font-size:{FS_SUB}px;line-height:1.7;white-space:nowrap;">'
        f'{esc(stamp).replace(" ", "&nbsp;")}</td>' if stamp else ""
    )
    inner = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td valign="top" style="font-size:{FS_TITLE}px;font-weight:700;color:#ffffff;'
        f'line-height:1.3;">{esc(title)}</td>{stamp_html}</tr></table>{details_html}'
    )
    return _td(f"background:{color};padding:{PAD_Y}px {PAD_X}px;", inner)


# ------------------------------------------------------------------ Hero
def hero(
    *,
    label: str,
    value: str,
    unit: str = "",
    status: str = "brand",
    caption: str = "",
    secondary: tuple[str, str, str] | None = None,
) -> str:
    """摘要内并排展示主指标与关联状态或数值。"""
    color = STAT_VALUE_COLORS.get(status, status_colors(status)[0])
    value_size = FS_HERO if len(value) <= 8 else 21 if len(value) <= 10 else 16
    unit_html = (
        f'&nbsp;<span style="font-size:{FS_BODY}px;font-weight:600;">{esc(unit)}</span>'
        if unit else ""
    )
    caption_html = ""
    if caption:
        caption_html = (
            f'<div style="padding-top:5px;font-size:{FS_SUB}px;color:{INK_SOFT};'
            f'line-height:1.5;">{_stat_text(caption)}</div>'
        )
    second_cell = ""
    if secondary:
        second_label, second_value, second_note = secondary
        second_cell = (
            f'<td width="46%" valign="middle" style="padding:2px 0 2px 10px;border-left:1px solid {LINE};">'
            f'<div style="color:{INK_SOFT};font-size:{FS_LABEL}px;line-height:1.4;">{esc(second_label)}</div>'
            f'<div style="color:{INK};font-size:{FS_VALUE}px;font-weight:700;line-height:1.4;">'
            f'{_stat_text(second_value)}</div>'
            f'<div style="color:{INK_SOFT};font-size:{FS_SUB}px;line-height:1.4;">{_stat_text(second_note)}</div>'
            '</td>'
        )
    inner = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{CARD};border-radius:{RADIUS}px;">'
        f'<tr><td style="padding:9px 10px;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td valign="middle" style="padding-right:8px;">'
        f'<div style="font-size:{FS_LABEL}px;color:{INK_SOFT};line-height:1.4;">{esc(label)}</div>'
        f'<div style="font-size:{value_size}px;font-weight:700;color:{color};'
        f'line-height:1.2;white-space:nowrap;">{esc(value)}{unit_html}</div>'
        f'{caption_html}</td>{second_cell}</tr></table></td></tr></table>'
    )
    return _td(f"padding:{PAD_Y}px {PAD_X}px 0;", inner)


# ------------------------------------------------------------------ 卡片组
def _stat_text(value: str | None) -> str:
    """数值和单位连在一起，显式换行供金额与百分比等独立数值使用。"""
    return STAT_QUANTITY_RE.sub(
        lambda match: '<span style="white-space:nowrap;word-break:normal;">'
        + match[0].replace(" ", "&nbsp;") + "</span>",
        esc(value),
    ).replace("\n", "<br>")


def metric_rows(items: Sequence[Sequence[str | None]]) -> str:
    """指标名靠左，数值靠右。补充说明会在宽度不足时自然换行。"""
    if not items:
        return ""
    rows: list[str] = []
    for index, item in enumerate(items):
        label = item[0] if len(item) > 0 else ""
        value = item[1] if len(item) > 1 else ""
        sub = item[2] if len(item) > 2 else ""
        tone = item[3] if len(item) > 3 else ""
        value_color = STAT_VALUE_COLORS.get(tone, status_colors(tone)[0]) if tone else INK
        separator = f"border-bottom:1px solid {LINE_SOFT};" if index < len(items) - 1 else ""
        sub_html = (
            f' <span style="font-size:{FS_SUB}px;font-weight:400;'
            f'color:{value_color if tone else INK_SOFT};">{_stat_text(sub)}</span>'
            if sub else ""
        )
        rows.append(
            f'<tr><td width="43%" valign="top" style="padding:7px 8px 7px 0;{separator}'
            f'font-size:{FS_BODY}px;color:{INK_SOFT};line-height:1.45;">{esc(label)}</td>'
            f'<td align="right" valign="top" style="padding:7px 0;{separator}'
            f'font-size:{FS_BODY}px;font-weight:600;color:{value_color};line-height:1.45;'
            f'word-wrap:break-word;">{_stat_text(value)}{sub_html}</td></tr>'
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;">'
        f"{''.join(rows)}</table>"
    )


BALANCE_TICK_HEIGHT = 14


def _balance_plot(chart: CompactBalanceChart) -> str:
    """用着色表格单元格画折线，表格尺寸与金额刻度对齐。"""
    width, cell_width, cell_height = 128, 4, 2
    columns = width // cell_width
    rows_per_tick = BALANCE_TICK_HEIGHT // cell_height
    tick_rows = range(rows_per_tick // 2, 3 * rows_per_tick, rows_per_tick)
    grid = [[LINE if row in tick_rows else ""] * columns for row in range(3 * rows_per_tick)]
    upper, _, lower = chart.ticks
    start, end = chart.points[0][0], chart.points[-1][0]
    duration = (end - start).total_seconds()
    top_row, bottom_row = tick_rows[0], tick_rows[-1]
    positions = [
        (round((stamp - start).total_seconds() / duration * (columns - 1)),
         top_row + round((upper - amount) / (upper - lower) * (bottom_row - top_row)))
        for stamp, amount in chart.points
    ]
    for (first_col, first_row), (last_col, last_row) in zip(positions, positions[1:]):
        grid[first_row][first_col] = BRAND
        steps = max(1, last_col - first_col)
        previous_row = first_row
        for step in range(1, steps + 1):
            column = min(first_col + step, last_col)
            row = round(first_row + (last_row - first_row) * step / steps)
            # 充值陡升时可能有多个点落在同一列，仍要画完整的竖段。
            for crossed_row in range(min(previous_row, row), max(previous_row, row) + 1):
                grid[crossed_row][column] = BRAND
            previous_row = row

    # 首行确定列宽，其余行合并同色单元格，限制邮件体积。
    column_cell = f'<td width="{cell_width}" height="{cell_height}"></td>'
    rows = [f'<tr>{column_cell * columns}</tr>']
    for colors in grid[1:]:
        cells = []
        for color, run in groupby(colors):
            count = len(list(run))
            fill = f' bgcolor="{color}" style="background-color:{color};"' if color else ""
            cells.append(f'<td colspan="{count}" width="{count * cell_width}" height="{cell_height}"'
                         f'{fill}></td>')
        rows.append(f"<tr>{''.join(cells)}</tr>")
    return (
        f'<table role="presentation" aria-hidden="true" width="{width}" cellpadding="0" cellspacing="0" '
        f'style="width:{width}px;table-layout:fixed;border-collapse:collapse;'
        f'empty-cells:show;font-size:0;line-height:0;">{"".join(rows)}</table>'
    )


def balance_strip(chart: CompactBalanceChart | None) -> str:
    """把余额折线及金额、时间刻度排在分隔线上方。"""
    if chart is None:
        return ""
    start_at, first = chart.points[0]
    end_at, last = chart.points[-1]
    prev_day = (end_at.date() - start_at.date()).days == 1
    start = f"{'昨 ' if prev_day else ''}{start_at:%H:%M}"
    end = f"{'今 ' if prev_day else ''}{end_at:%H:%M}"
    tick_style = f"color:{INK_SOFT};font-size:{FS_SUB}px;white-space:nowrap;"
    ticks = "".join(
        f'<tr><td aria-hidden="true" align="right" height="{BALANCE_TICK_HEIGHT}" '
        f'style="{tick_style}line-height:{BALANCE_TICK_HEIGHT}px;">{tick.normalize():f}</td></tr>'
        for tick in chart.ticks
    )
    markup = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-bottom:1px solid {LINE};">'
        f'<tr><td valign="middle" style="padding:6px 6px 6px 0;font-size:{FS_LABEL}px;color:{INK};">'
        '<strong>近 24 小时余额</strong>'
        f'<div style="font-size:{FS_SUB}px;color:{INK_SOFT};">'
        f'{first:.2f} → {last:.2f}&nbsp;元</div></td>'
        '<td align="right" valign="middle" style="padding:6px 0;">'
        '<table role="presentation" cellpadding="0" cellspacing="0">'
        f'<tr><td valign="middle" style="padding-right:4px;">'
        f'<table role="presentation" cellpadding="0" cellspacing="0">{ticks}</table></td>'
        f'<td>{_balance_plot(chart)}</td></tr>'
        '<tr><td></td><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td style="{tick_style}">{esc(start)}</td><td align="right" style="{tick_style}">{esc(end)}</td>'
        '</tr></table></td></tr></table></td></tr></table>'
    )
    return row(markup)


def detail_table(rows: Sequence[tuple[str, str]], *, zebra: bool = True) -> str:
    """明细表：左标签右值，偶数行浅底，长文本自动换行不撑破布局。"""
    if not rows:
        return ""
    body: list[str] = []
    for index, (label, value) in enumerate(rows):
        bg = CARD if (zebra and index % 2 == 1) else WHITE
        body.append(
            f"<tr>"
            f'<td width="38%" valign="top" style="padding:9px 14px;background:{bg};'
            f'font-size:{FS_LABEL}px;color:{MUTED};line-height:1.6;'
            f'border-bottom:1px solid {LINE_SOFT};">{esc(label)}</td>'
            f'<td width="62%" valign="top" style="padding:9px 14px;background:{bg};'
            f'font-size:{FS_BODY}px;color:{INK};line-height:1.6;font-weight:500;'
            f'border-bottom:1px solid {LINE_SOFT};word-break:break-word;">'
            f"{esc(value)}</td></tr>"
        )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border-collapse:collapse;border:1px solid {LINE_SOFT};'
        f'border-radius:{RADIUS}px;">{"".join(body)}</table>'
    )


def section(title: str, inner: str, *, note: str = "") -> str:
    """区块标题 + 内容 + 可选的补充说明。``inner`` 已经是 HTML，不要再转义。"""
    if not inner:
        return ""
    note_html = ""
    if note:
        note_html = (
            f'<div style="font-size:{FS_SUB}px;color:{FAINT};margin:8px 0 0;'
            f'line-height:1.7;">{esc(note)}</div>'
        )
    return (
        f'<div style="margin:{GAP + 6}px 0 8px;font-size:{FS_SECTION}px;'
        f'font-weight:600;color:{INK_SOFT};letter-spacing:.3px;">{esc(title)}</div>'
        f"{inner}{note_html}"
    )


# ------------------------------------------------------------------ 图表
def chart_block(cid: str | None, title: str, alt: str, *, note: str = "") -> str:
    """CID 内嵌图表块：图片宽度自适应，手机端不会被拉伸。

    ``src="cid:xxx"`` 依赖 :meth:`dezhi.notify.EmailNotifier.send` 把 PNG 挂成
    multipart/related，收件端直接从邮件内部解析，不需要登录或访问外链。
    """
    if not cid:
        return ""
    note_html = ""
    if note:
        note_html = (
            f'<div style="font-size:{FS_SUB}px;color:{FAINT};margin-top:6px;'
            f'line-height:1.6;">{esc(note)}</div>'
        )
    return (
        f'<div style="font-size:{FS_LABEL}px;color:{MUTED};margin:12px 0 6px;">'
        f"{esc(title)}</div>"
        f'<img src="cid:{esc(cid)}" width="552" alt="{esc(alt)}" '
        f'style="display:block;width:100%;max-width:552px;height:auto;border:0;'
        f'border-radius:{RADIUS}px;border:1px solid {LINE_SOFT};" />{note_html}'
    )


def empty_data_box(text: str, *, detail: str = "") -> str:
    """数据不足时的占位块：虚线边框 + 说明文字，不画一张空图糊弄。"""
    detail_html = ""
    if detail:
        detail_html = (
            f'<div style="margin-top:4px;font-size:{FS_SUB}px;color:{FAINT};'
            f'line-height:1.6;">{esc(detail)}</div>'
        )
    return (
        f'<div style="padding:14px 16px;background:{CARD};border:1px dashed {LINE};'
        f'border-radius:{RADIUS}px;font-size:{FS_LABEL}px;color:{MUTED};'
        f'line-height:1.7;">{esc(text)}{detail_html}</div>'
    )


# ------------------------------------------------------------------ 提示条
def callout(
    title: str,
    text: str,
    *,
    status: str = "brand",
    actions: Sequence[str] = (),
    extra_html: str = "",
) -> str:
    """左色条提示块：用于「建议做什么」。``actions`` 是逐条的操作步骤。

    ``extra_html`` 是已渲染好的 HTML（例如命令块），不要再转义——
    操作指引里的命令需要保留等宽排版，转义会破坏 ``<code>`` 语义。
    """
    color, background, border = status_colors(status)
    action_html = ""
    if actions:
        items = "".join(
            f'<div style="margin-top:6px;font-size:{FS_BODY}px;color:{INK_SOFT};'
            f'line-height:1.7;">{index}. {esc(item)}</div>'
            for index, item in enumerate(actions, start=1)
        )
        action_html = f'<div style="margin-top:8px;">{items}</div>'
    if extra_html:
        action_html += (
            f'<div style="margin-top:10px;padding:10px 12px;background:{WHITE};'
            f'border:1px solid {border};border-radius:{RADIUS}px;font-family:'
            f"Consolas,'Courier New',monospace;font-size:{FS_LABEL}px;color:{INK};"
            f'line-height:1.9;word-break:break-word;">{extra_html}</div>'
        )
    return (
        f'<div style="background:{background};border:1px solid {border};'
        f'border-left:4px solid {color};border-radius:{RADIUS}px;padding:14px 16px;">'
        f'<div style="font-size:{FS_BODY}px;font-weight:600;color:{color};'
        f'margin-bottom:4px;">{esc(title)}</div>'
        f'<div style="font-size:{FS_BODY}px;color:{INK_SOFT};line-height:1.7;">'
        f"{esc(text)}</div>{action_html}</div>"
    )


def command_block(commands: Sequence[str], *, note: str = "") -> str:
    """命令块：一条命令一行，等宽字体 + 保留缩进。

    返回的是**已渲染好的 HTML**，直接塞进 :func:`callout` 的 ``extra_html``。
    ``white-space`` 在 QQ 邮箱里会被重写，所以缩进用 ``&nbsp;`` 实体硬编码，
    换行用 ``<br>``——不依赖任何 CSS 行为。
    """
    lines: list[str] = []
    for command in commands:
        text = str(command).replace("\t", "    ")
        leading = len(text) - len(text.lstrip(" "))
        body = esc(text.lstrip(" ")).replace("  ", "&nbsp;&nbsp;")
        lines.append(f"{'&nbsp;' * leading}{body}")
    inner = "<br>".join(lines)
    if note:
        inner += (
            f'<div style="margin-top:8px;font-family:{FONT};font-size:{FS_SUB}px;'
            f'color:{MUTED};line-height:1.6;">{esc(note)}</div>'
        )
    return inner


def notice(text: str, *, status: str = "warn", label: str = "") -> str:
    """轻量提示：数据过期、图表降级等，无需大动干戈的说明。"""
    color, background, border = status_colors(status)
    prefix = f"{label}：" if label else ""
    return (
        f'<div style="background:{background};border:1px solid {border};'
        f'border-radius:{RADIUS}px;padding:10px 14px;font-size:{FS_LABEL}px;'
        f'color:{color};line-height:1.7;">{esc(prefix + text)}</div>'
    )


def divider() -> str:
    return f'<div style="height:1px;background:{LINE_SOFT};line-height:1px;font-size:0;">&nbsp;</div>'


def spacer(height: int = 16) -> str:
    return (
        f'<div style="height:{int(height)}px;line-height:{int(height)}px;'
        f'font-size:0;">&nbsp;</div>'
    )


# ------------------------------------------------------------------ 页脚
def footer(lines: Sequence[str], *, extra: str = "") -> str:
    """底部说明区：更新时间 / 统计口径 / 自动发送声明。"""
    rows = "".join(
        f'<div style="font-size:{FS_SUB}px;color:{FAINT};line-height:1.9;">'
        f"{esc(line)}</div>"
        for line in lines
        if line
    )
    extra_html = ""
    if extra:
        extra_html = (
            f'<div style="margin-top:10px;font-size:{FS_SUB}px;color:{FAINT};'
            f'line-height:1.9;">{esc(extra)}</div>'
        )
    return _td(
        f"padding:{PAD_Y}px {PAD_X}px {PAD_Y + 4}px;border-top:1px solid {LINE_SOFT};",
        f"{rows}{extra_html}",
    )


# ------------------------------------------------------------------ 组装
def build_email(
    *,
    title: str,
    blocks: Iterable[str],
    header: str,
    footer_html: str,
    preheader: str = "",
    document: bool = True,
) -> str:
    """把各区块拼成一封邮件。

    ``blocks`` 是已渲染好的 ``<td>`` 行；``document=True`` 时补齐
    ``<!DOCTYPE html>`` / ``<head>`` / ``<body>``，让 QQ 邮箱与手机客户端
    拿到的是一份标准 HTML 邮件；``False`` 时只返回内容片段（用于测试断言）。

    ``preheader`` 是收件箱列表里跟在标题后面的那行预览文字，很多客户端会
    自动抓正文前 100 字，塞一句摘要能显著提高「这封信在说什么」的辨识度。
    """
    body = "".join(block for block in blocks if block)
    card = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" align="center" '
        f'style="width:100%;max-width:600px;background:{WHITE};border:1px solid {LINE};'
        f'border-radius:{RADIUS_LG}px;border-collapse:separate;font-family:{FONT};'
        f'color:{INK};text-align:left;-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;">'
        f"{header}{body}{footer_html}</table>"
    )
    if not document:
        return card

    preheader_html = ""
    if preheader:
        # 预览文字：正常字号 0、不占高度，但收件箱列表仍会抓它
        preheader_html = (
            f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;'
            f'color:transparent;font-size:1px;line-height:1px;'
            f'height:0;width:0;">{esc(preheader)}</div>'
        )
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="x-apple-disable-message-reformatting">'
        '<meta name="format-detection" content="telephone=no,address=no,email=no">'
        f"<title>{esc(title)}</title></head>"
        f'<body style="margin:0;padding:0;background:{PAGE};">'
        f"{preheader_html}"
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{PAGE};">'
        f'<tr><td align="center" style="padding:14px 8px;">{card}</td></tr></table>'
        "</body></html>"
    )


def row(inner: str, *, padding: str = f"0 {PAD_X}px") -> str:
    """把一段内部 HTML 包成一行；``padding`` 默认与其它区块左右对齐。"""
    if not inner:
        return ""
    return _td(f"padding:{padding};", inner)
