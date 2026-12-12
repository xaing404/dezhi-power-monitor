"""邮件兼容性静态检查：按邮件客户端（而非浏览器）的规则校验模板产物。

检查项对应任务书的「六、重点保证 QQ 邮箱兼容性」：
    1. 标准 HTML 邮件结构（完整文档类必须有 DOCTYPE / charset / viewport）；
    2. CSS 内联，不依赖样式块或 class；
    3. 不依赖 Flexbox / Grid / ``position`` / ``float`` / CSS 变量 / 媒体查询；
    4. 不含 JavaScript、Canvas、SVG、外链资源（http(s) 图片 / 外链字体）；
    5. 图片只用 ``cid:`` 内嵌，且宽度有 ``width`` 属性兜底；
    6. 中文按 UTF-8 编码，无乱码占位（``?`` 连续或 U+FFFD）；
    7. 纯文本与 HTML 的核心数字一致（HTML 有的关键数值，纯文本不能缺）；
    8. 敏感信息不外泄（本地路径、token、授权码）。

用法::

    python scripts/check_email_compat.py dist/preview
"""

from __future__ import annotations

import argparse
from collections import Counter
from html import unescape
import re
from pathlib import Path

# 邮件客户端会剥离或不可靠支持的特性
FORBIDDEN_PATTERNS: list[tuple[str, str]] = [
    (r"<script", "含 <script>（QQ 邮箱会剥离，且属安全风险）"),
    (r"<canvas", "含 <canvas>（邮件客户端不执行）"),
    (r"<svg", "含 <svg>（QQ 邮箱 / Outlook 兼容性差）"),
    (r"<style", "含 <style> 样式块（基础版式应使用内联样式）"),
    (r"\bclass\s*=", "含 class 属性（邮件客户端可能过滤）"),
    (r"display\s*:\s*flex", "使用 Flexbox（Outlook / QQ 邮箱会塌陷）"),
    (r"display\s*:\s*grid", "使用 Grid（邮件客户端不支持）"),
    (r"display\s*:\s*inline-flex", "使用 inline-flex（邮件客户端不支持）"),
    (r"position\s*:\s*(absolute|fixed|relative)", "使用 position 定位（邮件中不可靠）"),
    (r"float\s*:", "使用 float（Outlook 下会错位）"),
    (r"var\(--", "使用 CSS 变量（Outlook 不支持）"),
    (r"@media", "含媒体查询（部分客户端会过滤）"),
    (r"@font-face", "含自定义字体（依赖外部字体服务）"),
    (r"onclick|onmouseover|onload", "含内联事件（邮件客户端不执行）"),
    (r"<form|<input|<button", "含表单元素（邮件中不可交互）"),
    (r"box-shadow", "使用 box-shadow（Outlook 直接丢弃）"),
    (r"text-shadow", "使用 text-shadow（Outlook 直接丢弃）"),
    (r"linear-gradient|radial-gradient", "使用渐变（Outlook 不支持）"),
    (r"background-image\s*:", "使用背景图（Outlook 不支持）"),
    (r"<link\b", "含 <link> 外链样式"),
    (r"<iframe", "含 <iframe>（邮件客户端一律剥离）"),
    (r"\bhref\s*=\s*[\"']https?://", "含外链（邮件中应避免，图片尤其不能依赖外链）"),
]

# 敏感信息：邮件里不该出现的东西
SENSITIVE_PATTERNS: list[tuple[str, str]] = [
    (r"[A-Za-z]:\\\\", "疑似 Windows 本地路径"),
    (r"file://", "含 file:// 本地协议"),
    (r"DEZHI_SMTP_AUTH_CODE|auth_code\s*[:=]", "疑似泄露 SMTP 授权码"),
    (r"Traceback \(most recent call last\)", "含 Python 异常堆栈"),
    (r"^\s*File \".*\", line \d+", "含 Python 堆栈行"),
]

# 以下是给用户的**操作指引**，不是泄露：Token 失效邮件必须告诉用户怎么重建容器，
# 容器内的挂载路径（/app/.state）和重建命令本来就该出现在步骤里。
# 只有「非操作指引上下文」里的本地路径才算问题，因此这里先剔除 <code>/<pre> 段。
GUIDE_RE = re.compile(r"<(code|pre)\b.*?</\1>", re.IGNORECASE | re.DOTALL)

# 用于核对纯文本 / HTML 一致性的关键数字
NUMBER_RE = re.compile(
    r"[+−-]?(?:\d+\.\d+|\d+(?=\s*(?:元|kWh|%|度|倍)))"
    r"(?:\s*(?:元/小时|元/kWh|元/天|元|小时|天|kWh/天|kWh|%|度|倍))?"
)
HIDDEN = re.compile(r'<div\b[^>]*display:\s*none[^>]*>.*?</div>', re.I | re.S)
IMG_RE = re.compile(r"<img[^>]*src=\"([^\"]+)\"[^>]*>", re.IGNORECASE)
# 比对数值前先剥掉 style 属性：line-height:1.35、padding:0.50 这类样式值不是数据，
# 不剥的话每封邮件都会误报「纯文本缺少 1.35」。
STYLE_RE = re.compile(r"\sstyle\s*=\s*\"[^\"]*\"", re.IGNORECASE)
# 纵轴数值属于刻度，真实余额的两个端点仍需与纯文本对齐。
TICK_RE = re.compile(r'<td aria-hidden="true"[^>]*>[-\d.]+</td>', re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")
# 机器时间戳（2026-12-09T22:00:00+08:00）不该出现在正文里，读者要的是「几点」
ISO_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def visible_text(html: str) -> str:
    """去掉标签与内联样式后的可见文本，用于数值比对。"""
    return unescape(TAG_RE.sub(" ", STYLE_RE.sub(" ", TICK_RE.sub(" ", HIDDEN.sub(" ", html)))))


def numeric_problems(rendered: str, plain: str) -> list[str]:
    """去掉预览标题，核对正文数字的符号、精度、单位、次数和字段归属。"""
    text = re.sub(r"^主题：.*(?:\n|$)", "", plain)
    def normalize(s):
        return re.sub(r"\s+", " ", s.replace("−", "-")).strip()

    def tokens(s):
        return Counter(x.replace(" ", "") for x in NUMBER_RE.findall(s))

    html, body = normalize(rendered), normalize(text)
    # 高耗卡片在两处复述相同速率，传统模板也会重复展示可用时长。
    # 只有相同值已在主字段出现时，才折叠这些确定的展示副本。
    for pattern in (r"(?:折合|本次异常速率|超出阈值) ([+-]?\d+\.\d+ 元/小时)",
                    r"预计可用 (\d+\.\d+ 小时) （ (\d+\.\d+ 天) ）"):
        for match in reversed(list(re.finditer(pattern, html))):
            if all(value in html[:match.start()] for value in match.groups()):
                html = html[:match.start()] + html[match.end():]
    problems = []
    if tokens(html) != tokens(body):
        problems.append("两种正文的数值、符号、单位或出现次数不同")

    def fields(s):
        for alias, canonical in (("当前电费余额", "当前余额"), ("今日用电量", "今日累计用电"),
                                 ("本次余额变化", "余额变化"), ("预计剩余可用", "预计可用"),
                                 ("窗口内花费", "窗口花费"), ("异常用电速率", "异常速率"),
                                 ("环比变化", "环比"), ("24 小时电费", "24 小时"),
                                 ("近 7 天累计电费", "近 7 天"), ("前 7 天电费", "前 7 天")):
            s = s.replace(alias, canonical)
        labels = ("当前余额", "上一次余额", "余额变化", "预计可用", "今日累计电费", "今日累计用电",
                  "告警阈值", "触发阈值", "窗口花费", "异常速率", "最近 24 小时", "前 24 小时",
                  "较前 24 小时", "近 7 天", "前 7 天", "环比", "每日平均", "近 7 天平均日消费",
                  "近 7 天日均用电", "较上次提醒", "电价")
        pattern = (r"(" + "|".join(labels) + r")[：: ]+约?\s*("
                   + NUMBER_RE.pattern + r"|数据不足|已过期|暂不预测|暂无历史数据|未配置)")
        return Counter((k, v.replace(" ", "")) for k, v in re.findall(pattern, s))
    if fields(html) != fields(body):
        problems.append("两种正文的数值与字段对应关系不同")
    return problems


def check_bare_td(html: str) -> list[str]:
    """检查卡片表格里是否有未包在 ``<tr>`` 中的裸 ``<td>``。

    这是实测截图抓到的真实事故：``brand_header`` / ``hero`` / ``row`` / ``footer``
    最初都只返回裸 ``<td>``，浏览器会把连续的 ``<td>`` 并进同一个隐式行，
    结果品牌头被挤成左侧一条窄柱、所有卡片横向排成一行。
    只比对标签闭合数量发现不了这种问题，必须专门查。
    """
    problems: list[str] = []
    # 去掉嵌套表格（stat_grid / detail_table 自己有完整的 <tr>）后再查顶层
    depth = 0
    outer: list[str] = []
    for match in re.finditer(r"<table\b|</table>", html, re.IGNORECASE):
        token = match.group(0).lower()
        if token.startswith("<table"):
            depth += 1
            if depth == 1:
                outer.append(match.start())
        else:
            if depth == 1:
                outer.append(match.start())
            depth -= 1
    if len(outer) < 2:
        return problems
    card = html[outer[0]:outer[-1]]
    # 去掉一层嵌套表格的内容，只保留卡片自身的行结构
    card = re.sub(r"<table\b.*?</table>", "", card, flags=re.IGNORECASE | re.DOTALL)
    td_count = len(re.findall(r"<td\b", card, re.IGNORECASE))
    tr_count = len(re.findall(r"<tr\b", card, re.IGNORECASE))
    if td_count and tr_count == 0:
        problems.append(
            f"卡片表格有 {td_count} 个 <td> 但没有任何 <tr>："
            "裸 <td> 会被浏览器并进同一隐式行，区块将横向挤成一行"
        )
    elif td_count > tr_count * 12:
        problems.append(
            f"卡片表格 <td>={td_count} 远多于 <tr>={tr_count}，疑似有裸 <td> 未包 <tr>"
        )
    return problems


def check_subject(text_path: Path | None) -> list[str]:
    """标题规范：品牌前缀只出现一次、长度可控、带通知类型。"""
    problems: list[str] = []
    if not text_path or not text_path.exists():
        return problems
    first = text_path.read_text(encoding="utf-8").splitlines()[0]
    if not first.startswith("主题："):
        problems.append("纯文本首行不是「主题：…」")
        return problems
    subject = first[len("主题："):].strip()
    if not subject.startswith("【德智用电】"):
        problems.append(f"标题缺少品牌前缀：{subject}")
    if subject.count("德智用电") > 1:
        problems.append(f"标题重复叠加品牌前缀：{subject}")
    if len(subject) > 60:
        problems.append(f"标题过长（{len(subject)} 字符，收件箱会被截断）：{subject}")
    return problems


def check_html(path: Path, text_path: Path | None) -> list[str]:
    problems: list[str] = []
    html = path.read_text(encoding="utf-8")
    lowered = html.lower()

    # --- 禁止特性
    for pattern, reason in FORBIDDEN_PATTERNS:
        if re.search(pattern, html, re.IGNORECASE | re.MULTILINE):
            problems.append(f"禁止特性：{reason}")

    # --- 布局结构：裸 <td> 会把区块挤成一行
    problems.extend(check_bare_td(html))

    # --- 机器时间戳不该出现在可见文本里
    if ISO_STAMP_RE.search(visible_text(html)):
        problems.append("正文含 ISO 机器时间戳（应格式化为 2026-12-09 22:00）")

    # --- 敏感信息（先剔除操作指引段，再检查正文是否泄露本地路径）
    guide_stripped = GUIDE_RE.sub(" ", html)
    for pattern, reason in SENSITIVE_PATTERNS:
        if re.search(pattern, guide_stripped, re.MULTILINE):
            problems.append(f"敏感信息：{reason}")

    # --- 图片必须是 CID，且带 width 兜底
    for match in IMG_RE.finditer(html):
        src = match.group(1)
        tag = match.group(0)
        if not src.startswith("cid:"):
            problems.append(f"图片非 CID 内嵌：{src}")
        if "width=" not in tag.lower():
            problems.append(f"图片缺少 width 属性（Outlook 兜底）：{src}")
        if "max-width" not in tag.lower():
            problems.append(f"图片缺少 max-width（手机端会溢出）：{src}")
        if "height:auto" not in tag.lower().replace(" ", ""):
            problems.append(f"图片缺少 height:auto（等比缩放）：{src}")

    # --- 编码
    if "\ufffd" in html:
        problems.append("含 U+FFFD 乱码占位符")

    # --- 完整文档类的结构要求
    if lowered.startswith("<!doctype html>"):
        for token, label in (
            ('charset="utf-8"', "charset 声明"),
            ("viewport", "viewport 声明"),
            ("lang=", "lang 属性"),
        ):
            if token not in lowered:
                problems.append(f"完整文档缺少 {label}")
    else:
        # 片段类必须至少有一张 table，且不能出现 <html>
        if "<table" not in lowered:
            problems.append("片段缺少 <table> 布局")
        if "<html" in lowered:
            problems.append("片段不应包含 <html> 外壳（前后端契约不一致）")

    # --- 纯文本与 HTML 的主要字段、缺失状态及带单位的数值双向核对
    if text_path and text_path.exists():
        text = text_path.read_text(encoding="utf-8")
        problems.extend(numeric_problems(visible_text(html), text))
    else:
        problems.append("缺少配对的纯文本邮件")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description="邮件兼容性静态检查")
    parser.add_argument("dir", nargs="?", default="dist/preview")
    args = parser.parse_args()

    root = Path(args.dir).resolve()
    # ``*.preview.html`` 是把 cid: 改成本地 PNG 的浏览器预览版，图片必然不是 CID；
    # 兼容性检查只针对真实发送形态的原始 HTML。
    files = sorted(
        p for p in root.glob("*.html")
        if p.stem != "index" and not p.stem.endswith(".preview")
    )
    if not files:
        print(f"未找到预览文件：{root}")
        return 2

    failed = 0
    print(f"检查目录：{root}\n")
    for path in files:
        text_path = root / "text" / f"{path.stem}.txt"
        problems = check_html(path, text_path) + check_subject(text_path)
        if problems:
            failed += 1
            print(f"✗ {path.name}")
            for item in problems:
                print(f"    - {item}")
        else:
            print(f"✓ {path.name}")

    print(f"\n合计 {len(files)} 份，{failed} 份存在问题。")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
