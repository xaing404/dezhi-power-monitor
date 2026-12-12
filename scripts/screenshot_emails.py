"""用无头浏览器把邮件预览渲染成桌面端 / 手机端截图，供人工验收排版。

为什么需要这个脚本：
    只打开 HTML 源码或看兼容性静态检查，发现不了「卡片错位」「数字被截断」
    「图表被拉成一条线」这类只有渲染后才暴露的问题。本脚本用本机 Edge/Chrome
    的无头模式按 760px（桌面）与 375px（手机）两个宽度各截一张，
    并自动裁掉底部空白。

用法::

    python scripts/preview_emails.py          # 先生成 dist/preview/*.preview.html
    python scripts/screenshot_emails.py       # 输出 dist/shots/*-desktop.png / *-mobile.png
    python scripts/screenshot_emails.py --check-layout  # 五种宽度的完整截图和排版检查

默认模式只需本机 Edge 或 Chrome。可选的 --check-layout 需要安装 Playwright，
优先使用本机的 Playwright Chromium，缺少时使用 Edge 或 Chrome。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)

VIEWPORTS = (("desktop", 760, 3000), ("mobile", 375, 4200))
CHECK_WIDTHS = (320, 375, 430, 560, 760)

# 逐行比较文本与裁剪容器的边界。使用 Range 避免把正常换行算作横向溢出，
# 跳过不可见的收件箱预览文字和表格折线中纯空白的色块。
CHECK_LAYOUT = """() => {
    const errors = new Set();
    const width = window.innerWidth;
    const actual = document.scrollingElement.scrollWidth;
    if (actual > width) errors.add(`页面宽度 ${actual}px 超出 ${width}px`);
    function checkRect(rect, parent, label) {
        const location = `${label}（距顶部 ${Math.round(rect.top)}px）`;
        if (rect.left < -1 || rect.right > width + 1) errors.add(location + "超出页面");
        for (let el = parent; el; el = el.parentElement) {
            const css = getComputedStyle(el);
            const bounds = el.getBoundingClientRect();
            const clipX = css.overflowX !== "visible" || el.tagName === "TD";
            const clipY = css.overflowY !== "visible";
            if ((clipX && (rect.left < bounds.left - 1 || rect.right > bounds.right + 1)) ||
                (clipY && (rect.top < bounds.top - 1 || rect.bottom > bounds.bottom + 1))) {
                errors.add(location + "超出 " + el.tagName + " 的可见范围");
                break;
            }
        }
    }
    const nodes = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    let lines = 0;
    while (nodes.nextNode()) {
        const node = nodes.currentNode;
        if (!node.data.trim() || node.parentElement.closest("style,script")) continue;
        range.selectNodeContents(node);
        for (const rect of range.getClientRects()) {
            if (rect.width && rect.height) {
                lines++;
                checkRect(rect, node.parentElement, "文字");
            }
        }
    }
    if (!lines) errors.add("没有可见正文");
    for (const [i, img] of Array.from(document.images).entries()) {
        const rect = img.getBoundingClientRect();
        const label = `图片 ${i + 1}`;
        if (!img.complete || !img.naturalWidth) errors.add(label + "未加载");
        else if (!rect.width || !rect.height) errors.add(label + "未显示");
        else checkRect(rect, img.parentElement, label);
    }
    return [...errors];
}"""


def check_layout(files: list[Path], target: Path) -> int:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        print("--check-layout 需要 Playwright。请用安装了 playwright 的 Python 运行。")
        return 2

    failed = 0
    try:
        with sync_playwright() as pw:
            executable = pw.chromium.executable_path
            if not Path(executable).is_file():
                executable = find_browser()
            browser = pw.chromium.launch(executable_path=executable)
            page = browser.new_page(offline=True, java_script_enabled=False)
            for html in files:
                name = html.name.removesuffix(".preview.html")
                try:
                    page.goto(html.as_uri(), wait_until="load")
                    for width in CHECK_WIDTHS:
                        out = target / f"{name}-{width}px.png"
                        page.set_viewport_size({"width": width, "height": 480})
                        errors = page.evaluate(CHECK_LAYOUT)
                        page.screenshot(path=out, full_page=True)
                        if errors:
                            failed += 1
                            print(f"✗ {out.name}  {'，'.join(errors)}")
                except Error as exc:
                    print(f"✗ {html.name} 渲染失败：{exc}")
                    return 1
            browser.close()
    except Error as exc:
        print(f"无法启动排版检查，请确认已安装 Chromium、Edge 或 Chrome。{exc}")
        return 2
    print(f"已检查 {len(files)} 类邮件 × {len(CHECK_WIDTHS)} 种宽度，失败 {failed} 张。输出：{target}")
    return 1 if failed else 0


def find_browser() -> str | None:
    for candidate in CANDIDATES:
        if Path(candidate).exists():
            return candidate
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def trim_bottom(path: Path) -> None:
    """裁掉截图底部的纯背景空白，避免 3000px 里有 1500px 是空气。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - 没有 Pillow 就保留原图
        return
    try:
        image = Image.open(path).convert("RGB")
    except Exception:  # noqa: BLE001
        return
    width, height = image.size
    background = image.getpixel((2, height - 2))
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return
    array = np.asarray(image).astype(int)
    delta = abs(array - np.array(background, dtype=int)).sum(axis=2)
    # 每一行与背景色的最大差异；差异 > 6 视为有内容
    rows = np.where(delta.max(axis=1) > 6)[0]
    if len(rows) == 0:
        return
    bottom = int(rows[-1]) + 16
    if bottom < height - 20:
        image.crop((0, 0, width, bottom)).save(path)


WRAPPER = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<style>html,body{{margin:0;padding:0;background:#f3f4f6;}}
iframe{{display:block;border:0;width:{width}px;height:{height}px;}}</style></head>
<body><iframe src="{src}"></iframe></body></html>"""


def shoot(browser: str, html: Path, out: Path, width: int, height: int) -> bool:
    """渲染一张截图。

    Chromium 无头模式在 Windows 上把窗口宽度钳到 500px：直接 ``--window-size=375``
    会得到「按 500px 排版、再裁掉右边 125px」的假手机图（第三列卡片被切掉）。
    所以窄屏走 iframe 包装：外层窗口 500px，iframe 固定 375px，
    邮件按真实 375px 布局，最后把左边 375px 裁出来。
    """
    target = html
    shot_width = width
    wrapper: Path | None = None
    if width < 500:
        shot_width = 500
        wrapper = out.with_suffix(".wrap.html")
        wrapper.write_text(
            WRAPPER.format(width=width, height=height - 20, src=html.as_uri()),
            encoding="utf-8",
        )
        target = wrapper

    command = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--force-device-scale-factor=1",
        f"--window-size={shot_width},{height}",
        f"--screenshot={out}",
        target.as_uri(),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=120,
        encoding="utf-8", errors="ignore",
    )
    if wrapper is not None:
        wrapper.unlink(missing_ok=True)
    if not out.exists():
        print(f"    渲染失败：{result.stderr.strip()[:200]}")
        return False
    if shot_width != width:
        try:
            from PIL import Image
            image = Image.open(out)
            image.crop((0, 0, width, image.height)).save(out)
        except Exception as exc:  # noqa: BLE001
            print(f"    裁剪失败：{exc}")
            return False
    trim_bottom(out)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="邮件预览截图")
    parser.add_argument("--dir", default="dist/preview", help="预览 HTML 目录")
    parser.add_argument("--out", default="dist/shots", help="截图输出目录")
    parser.add_argument("--only", default="", help="只渲染名称包含该子串的邮件")
    parser.add_argument("--check-layout", action="store_true",
                        help="用 Playwright 离线截取五种宽度并检查溢出、文字裁切和缺图")
    args = parser.parse_args()

    source = (ROOT / args.dir).resolve()
    target = (ROOT / args.out).resolve()
    target.mkdir(parents=True, exist_ok=True)

    files = sorted(source.glob("*.preview.html"))
    if args.only:
        files = [p for p in files if args.only in p.name]
    if not files:
        print(f"未找到预览文件：{source}（先运行 python scripts/preview_emails.py）")
        return 2
    if args.check_layout:
        if not args.only:
            missing = {f"{i:02}" for i in range(1, 13)} - {p.name.split("-")[0] for p in files}
            if missing:
                print(f"缺少预览编号 {', '.join(sorted(missing))}，请重新生成全套预览或指定 --only。")
                return 2
        return check_layout(files, target)

    browser = find_browser()
    if not browser:
        print("未找到 Edge / Chrome，无法截图。")
        return 2
    print(f"浏览器：{browser}")

    failed = 0
    for html in files:
        name = html.name.replace(".preview.html", "")
        for label, width, height in VIEWPORTS:
            out = target / f"{name}-{label}.png"
            ok = shoot(browser, html, out, width, height)
            print(f"  {'✓' if ok else '✗'} {out.name}")
            if not ok:
                failed += 1
    print(f"\n合计 {len(files) * len(VIEWPORTS)} 张，失败 {failed} 张。输出：{target}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
