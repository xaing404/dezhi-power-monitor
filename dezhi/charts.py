"""邮件图表：用 matplotlib 生成 PNG 字节流，供 CID 内嵌。

为什么不在邮件里用 ECharts / Chart.js：
    QQ 邮箱、Gmail、手机客户端普遍会剥离 ``<script>``，Canvas 也不可靠，
    图表必须是一张已经渲染好的位图。

中文渲染策略（重点）：
    matplotlib 默认字体不含 CJK，直接写中文会变成一排「豆腐块」。
    这里按优先级探测系统字体（微软雅黑 / 黑体 / Noto CJK / 文泉驿 / 苹方），
    找到一个就用；**一个都没有时整体切换英文标签**，宁可英文也不要乱码。
    容器里要中文请装 ``fonts-noto-cjk``（Dockerfile 已带）。

失败隔离：
    matplotlib 未安装、字体缓存损坏、后端异常都由调用方捕获，
    退化为「纯文字邮件」，不影响余额预警本身。
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Any, Sequence

log = logging.getLogger("dezhi.charts")

# 常见中文字体，按「Windows → Linux 容器 → macOS」顺序探测
CJK_FONTS = (
    "Microsoft YaHei",
    "SimHei",
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "WenQuanYi Zen Hei",
    "WenQuanYi Micro Hei",
    "PingFang SC",
    "Heiti SC",
)

KWH_COLOR = "#2563eb"
FEE_COLOR = "#f97316"
MUTED = "#6b7280"
GRID = "#eef2f7"
EMPTY = "#d1d5db"
EMPTY_TEXT = "#9ca3af"


@dataclass(frozen=True)
class ChartImage:
    cid: str
    filename: str
    data: bytes

    def as_tuple(self) -> tuple[str, bytes]:
        return self.cid, self.data


@lru_cache(maxsize=1)
def _cjk_font() -> str | None:
    """返回第一个可用中文字体名；没有则 None（此时全英文渲染）。"""
    try:
        from matplotlib import font_manager
    except Exception:  # noqa: BLE001 - 未安装 matplotlib
        return None
    try:
        names = {f.name for f in font_manager.fontManager.ttflist}
    except Exception:  # noqa: BLE001 - 字体缓存损坏
        return None
    for candidate in CJK_FONTS:
        if candidate in names:
            return candidate
    return None


def _fmt(value: Decimal | float | None, digits: int = 2) -> str:
    if value is None:
        return "-"
    return f"{float(value):.{digits}f}"


def _labels(series: Sequence[Any]) -> list[str]:
    out: list[str] = []
    for item in series:
        day: date = item.day
        out.append(f"{day.month:02d}-{day.day:02d}")
    return out


def _style(ax, *, title: str, ylabel: str, cjk: bool) -> None:
    ax.set_title(title, fontsize=11, color="#111827", pad=8, loc="left")
    ax.set_ylabel(ylabel, fontsize=8, color=MUTED)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#e5e7eb")
    ax.tick_params(colors=MUTED, labelsize=8, length=0)
    if not cjk:
        ax.set_title(title, fontsize=11, color="#111827", pad=8, loc="left")


def _bar_chart(
    series: Sequence[Any],
    *,
    attr: str,
    title_cn: str,
    title_en: str,
    ylabel_cn: str,
    ylabel_en: str,
    color: str,
    width: float,
    height: float,
    dpi: int,
    cjk_font: str | None,
) -> bytes:
    import matplotlib

    matplotlib.use("Agg", force=False)
    from matplotlib import pyplot as plt

    cjk = cjk_font is not None
    if cjk:
        plt.rcParams["font.family"] = [cjk_font]
    plt.rcParams["axes.unicode_minus"] = False

    labels = _labels(series)
    values = [getattr(item, attr, None) for item in series]
    numbers = [float(v) for v in values if v is not None]
    peak = max(numbers) if numbers else 0.0

    fig, ax = plt.subplots(figsize=(width, height), dpi=dpi)
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#ffffff")

    xs = list(range(len(series)))
    bars = ax.bar(
        xs,
        [float(v) if v is not None else 0.0 for v in values],
        width=0.58,
        color=[color if v is not None else "#f3f4f6" for v in values],
        edgecolor="none",
        zorder=3,
    )
    # 缺失日画一条灰色虚线基座 + “无数据”，不要把缺失画成 0 消耗
    for x, value in zip(xs, values):
        if value is None:
            ax.plot([x - 0.29, x + 0.29], [0, 0], color=EMPTY, linewidth=2, zorder=3)
            ax.text(
                x, (peak or 1.0) * 0.04,
                "无数据" if cjk else "n/a",
                ha="center", va="bottom", fontsize=7, color=EMPTY_TEXT,
            )

    top = peak if peak > 0 else 1.0
    for rect, value in zip(bars, values):
        if value is None:
            continue
        ax.text(
            rect.get_x() + rect.get_width() / 2,
            float(value) + top * 0.02,
            _fmt(value),
            ha="center", va="bottom", fontsize=7, color="#374151",
        )

    ax.set_xticks(xs)
    ax.set_xticklabels(labels)
    ax.set_ylim(0, top * 1.22 if top > 0 else 1.0)
    _style(
        ax,
        title=title_cn if cjk else title_en,
        ylabel=ylabel_cn if cjk else ylabel_en,
        cjk=cjk,
    )
    if peak <= 0:
        ax.text(
            0.5, 0.55,
            "暂无有效数据" if cjk else "No data yet",
            transform=ax.transAxes, ha="center", va="center",
            fontsize=10, color=MUTED,
        )

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="#ffffff", bbox_inches="tight",
                pad_inches=0.12)
    plt.close(fig)
    return buf.getvalue()


def build_charts(
    series: Sequence[Any],
    *,
    width: float = 7.2,
    height: float = 2.9,
    dpi: int = 150,
) -> list[ChartImage]:
    """生成两张图：每日用电量（kWh）与每日电费（元）。

    ``series`` 为 :class:`dezhi.stats.DayUsage` 列表；``spend`` / ``kwh`` 为 None
    的日期会画成「无数据」，不会当成 0。
    """
    if not series:
        return []
    font = _cjk_font()
    kwh_png = _bar_chart(
        series,
        attr="kwh",
        title_cn="近 7 天用电量趋势",
        title_en="7-Day Electricity Usage",
        ylabel_cn="用电量（kWh）",
        ylabel_en="kWh",
        color=KWH_COLOR,
        width=width, height=height, dpi=dpi, cjk_font=font,
    )
    fee_png = _bar_chart(
        series,
        attr="spend",
        title_cn="近 7 天电费支出",
        title_en="7-Day Electricity Cost",
        ylabel_cn="电费（元）",
        ylabel_en="CNY",
        color=FEE_COLOR,
        width=width, height=height, dpi=dpi, cjk_font=font,
    )
    return [
        ChartImage(cid="chart_usage", filename="usage.png", data=kwh_png),
        ChartImage(cid="chart_cost", filename="cost.png", data=fee_png),
    ]
