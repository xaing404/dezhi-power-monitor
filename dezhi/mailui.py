"""邮件视觉系统：统一的设计令牌 + table 布局组件。

为什么单独一个模块：
    8 类邮件（余额告警 / 重复提醒 / 短时高耗 / 日报 / 周报 / Token 失效 /
    report / 自检）共用同一套视觉语言，如果把 HTML 片段散落在 ``notify.py`` 里，
    改一个圆角要动 8 个地方，而且迟早出现「日报是蓝的、高耗是紫的」这种事故。

兼容性约束（QQ 邮箱网页端 + 手机端实测口径）：
    * 只用 ``<table>`` 布局，**不用 flex / grid** —— QQ 邮箱网页端会重写样式表，
      声明式布局在重写后经常塌成一行；
    * 所有样式内联，**不依赖外部 CSS / 字体库 / 图床**；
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
from typing import Any, Iterable, Sequence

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
PAD_X = 24          # 卡片左右内边距
PAD_Y = 22          # 卡片上下内边距
FS_HERO = 44        # 核心数字
FS_TITLE = 20       # 邮件主标题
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
) -> str:
    """顶部品牌区：系统名 + 通知类型标题 + 状态徽标 + 房间/电表等元信息。

    整条头部用状态色铺底，等级一眼可辨；系统名与标题之间留一条细白线做层次。
    """
    color, _, _ = status_colors(status)
    badge_html = ""
    if badge:
        badge_html = (
            f'<span style="display:inline-block;padding:3px 10px;border-radius:999px;'
            f'background:rgba(255,255,255,.22);font-size:{FS_LABEL}px;color:#ffffff;'
            f'line-height:1.5;white-space:nowrap;">{esc(badge)}</span>'
        )
    meta_html = ""
    items = [m for m in meta if m]
    if items:
        spans = "".join(
            f'<span style="margin-right:12px;white-space:nowrap;">{esc(item)}</span>'
            for item in items
        )
        meta_html = (
            f'<div style="margin-top:12px;font-size:{FS_LABEL}px;'
            f'color:rgba(255,255,255,.92);line-height:1.6;">{spans}</div>'
        )
    sub_html = ""
    if subtitle:
        sub_html = (
            f'<div style="margin-top:6px;font-size:{FS_LABEL}px;'
            f'color:rgba(255,255,255,.85);line-height:1.6;">{esc(subtitle)}</div>'
        )
    inner = (
        '<div style="font-size:11px;color:rgba(255,255,255,.85);letter-spacing:1.5px;">'
        '德智用电 · 电费监控</div>'
        f'<div style="font-size:{FS_TITLE}px;font-weight:700;color:#ffffff;'
        f'margin-top:8px;line-height:1.35;">{esc(title)}</div>'
        f"{sub_html}"
        f'<div style="margin-top:12px;">{badge_html}</div>'
        f"{meta_html}"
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
    sub: str = "",
) -> str:
    """核心数字区：最大的字号、最强的对比，打开邮件第一眼就看到它。"""
    color, _, _ = status_colors(status)
    unit_html = (
        f'<span style="font-size:18px;font-weight:600;margin-left:4px;">{esc(unit)}</span>'
        if unit else ""
    )
    caption_html = ""
    if caption:
        caption_html = (
            f'<div style="margin-top:8px;font-size:{FS_BODY}px;color:{INK_SOFT};'
            f'line-height:1.6;">{esc(caption)}</div>'
        )
    sub_html = ""
    if sub:
        sub_html = (
            f'<div style="margin-top:6px;font-size:{FS_SUB}px;color:{MUTED};'
            f'line-height:1.6;">{esc(sub)}</div>'
        )
    inner = (
        f'<div style="font-size:{FS_LABEL}px;color:{MUTED};letter-spacing:.5px;">'
        f"{esc(label)}</div>"
        f'<div style="font-size:{FS_HERO}px;font-weight:700;color:{color};'
        f'line-height:1.1;margin-top:6px;">{esc(value)}{unit_html}</div>'
        f"{caption_html}{sub_html}"
    )
    return _td(f"padding:{PAD_Y}px {PAD_X}px 8px;", inner)


# ------------------------------------------------------------------ 卡片组
def stat_grid(items: Sequence[Sequence[str | None]], cols: int = 3) -> str:
    """等宽统计卡片网格。

    每张卡片：标签（小号灰）/ 数值（加粗深色）/ 辅助说明（更小更淡）。
    用 table 排版保证 Outlook 与 QQ 邮箱一致；卡片之间靠单元格 padding 留缝，
    不用 margin（Outlook 会吃掉 table 外的 margin）。

    第三项之后可以再给一个 ``tone``（``ok`` / ``warn`` / ``alert`` / ``danger`` /
    ``brand``）：数值按语义状态着色，用于「环比上涨 / 下降」这类需要一眼分辨方向的
    指标。只给三元组时行为与旧版完全一致。
    """
    if not items:
        return ""
    cols = max(1, int(cols))
    width = 100 // cols
    cells: list[str] = []
    for item in items:
        label = item[0] if len(item) > 0 else ""
        value = item[1] if len(item) > 1 else ""
        sub = item[2] if len(item) > 2 else ""
        tone = item[3] if len(item) > 3 else ""
        value_color = status_colors(str(tone))[0] if tone else INK
        sub_html = (
            f'<div style="font-size:{FS_SUB}px;color:{FAINT};margin-top:4px;'
            f'line-height:1.5;">{esc(sub)}</div>'
            if sub else ""
        )
        cells.append(
            f'<td width="{width}%" valign="top" style="padding:5px;">'
            f'<div style="background:{CARD};border:1px solid {LINE_SOFT};'
            f'border-radius:{RADIUS}px;padding:12px 14px;">'
            f'<div style="font-size:{FS_LABEL}px;color:{MUTED};line-height:1.4;">'
            f"{esc(label)}</div>"
            f'<div style="font-size:{FS_VALUE}px;font-weight:600;color:{value_color};'
            f'margin-top:5px;line-height:1.3;">{esc(value)}</div>{sub_html}</div></td>'
        )
    rows: list[str] = []
    for start in range(0, len(cells), cols):
        chunk = cells[start:start + cols]
        while len(chunk) < cols:
            chunk.append(f'<td width="{width}%" style="padding:5px;"></td>')
        rows.append(f"<tr>{''.join(chunk)}</tr>")
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;">'
        f"{''.join(rows)}</table>"
    )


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
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        f'style="width:100%;max-width:600px;background:{WHITE};border:1px solid {LINE};'
        f'border-radius:{RADIUS_LG}px;border-collapse:separate;font-family:{FONT};'
        f'color:{INK};-webkit-text-size-adjust:100%;-ms-text-size-adjust:100%;">'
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
        f'style="background:{PAGE};padding:24px 12px;">'
        f'<tr><td align="center">{card}</td></tr></table>'
        "</body></html>"
    )


def row(inner: str, *, padding: str = f"0 {PAD_X}px") -> str:
    """把一段内部 HTML 包成一行；``padding`` 默认与其它区块左右对齐。"""
    if not inner:
        return ""
    return _td(f"padding:{padding};", inner)
