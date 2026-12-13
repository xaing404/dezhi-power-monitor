"""邮件图表：余额小图提供绘制数据，详细图表生成 CID 内嵌 PNG。

为什么不在邮件里用 ECharts / Chart.js：
    QQ 邮箱、Gmail、手机客户端普遍会剥离 ``<script>``，Canvas 也不可靠，
    余额小图用静态表格绘制，详细趋势图使用预先渲染的位图。

中文渲染策略（重点）：
    matplotlib 默认字体不含 CJK，直接写中文会变成一排「豆腐块」。
    这里按优先级探测系统字体（微软雅黑 / 黑体 / Noto CJK / 文泉驿 / 苹方），
    找到一个就用；**一个都没有时整体切换英文标签**，宁可英文也不要乱码。
    容器里要中文请装 ``fonts-noto-cjk``（Dockerfile 已带）。

失败隔离：
    matplotlib 未安装、字体缓存损坏、后端异常都由调用方捕获，
    省略详细趋势图，不影响余额小图和余额预警。
"""

from __future__ import annotations

import io
from .models import number, money_text
import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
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

KWH_COLOR = "#2567c8"
FEE_COLOR = "#07857f"
MUTED = "#435b73"
GRID = "#e5edf4"
EMPTY = "#b5c6d7"


@dataclass(frozen=True)
class ChartImage:
    cid: str
    filename: str
    data: bytes

    def as_tuple(self) -> tuple[str, bytes]:
        return self.cid, self.data


@dataclass(frozen=True)
class CompactBalanceChart:
    points: tuple[tuple[datetime, Decimal], ...]
    ticks: tuple[Decimal, Decimal, Decimal]  # 从上到下，单位元
    breaks: frozenset[datetime] = frozenset()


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


def _style(ax, *, title: str, ylabel: str) -> None:
    # 把单位放在图题旁，留出横向空间给手机上容易挤在一起的日期和值。
    ax.set_title(title, fontsize=12, color="#112d45", pad=10, loc="left")
    ax.set_title(ylabel, fontsize=10, color=MUTED, pad=10, loc="right")
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=10, length=0, pad=5)
    ax.locator_params(axis="y", nbins=3)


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
    try:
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
                    ha="center", va="bottom", fontsize=10, color=MUTED,
                )

        top = peak if peak > 0 else 1.0
        for rect, value in zip(bars, values):
            if value is None:
                continue
            ax.text(
                rect.get_x() + rect.get_width() / 2,
                float(value) + top * 0.02,
                _fmt(value),
                ha="center", va="bottom", fontsize=10, color="#112d45",
            )

        ax.set_xticks(xs)
        ax.set_xticklabels(labels)
        ax.set_ylim(0, top * 1.22 if top > 0 else 1.0)
        _style(
            ax,
            title=title_cn if cjk else title_en,
            ylabel=ylabel_cn if cjk else ylabel_en,
        )
        if not numbers:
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
    finally:
        plt.close(fig)
    return buf.getvalue()


def build_charts(
    series: Sequence[Any],
    *,
    width: float = 5.5,
    height: float = 2.2,
    dpi: int = 110,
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


BALANCE_COLOR = "#165fc6"


def build_compact_balance_chart(
    points: Sequence[tuple[datetime, Any]], *, max_gap_minutes: float = 180,
) -> CompactBalanceChart | None:
    """整理时间顺序和金额刻度，供邮件正文绘制折线。"""
    values = {at: number(v) for at, v in points if isinstance(at, datetime)}
    clean = {}
    breaks = set()
    previous = None
    for at, amount in sorted(values.items()):
        if amount is None:
            previous = None
            continue
        if clean and (previous is None or (at - previous).total_seconds() > max_gap_minutes * 60):
            breaks.add(at)
        clean[at] = amount
        previous = at
    if len(clean) < 3:
        return None

    amounts = list(clean.values())
    low, high = min(amounts), max(amounts)
    spread = high - low
    resolution = Decimal(1).scaleb(max(spread.adjusted(), -2)) if spread else Decimal("0.01")
    lower = (low / resolution).to_integral_value(rounding=ROUND_FLOOR) * resolution
    if not spread and lower > 0:
        lower -= resolution
    steps = ((high - lower) / (2 * resolution)).to_integral_value(rounding=ROUND_CEILING)
    middle = lower + max(1, steps) * resolution
    upper = middle + (middle - lower)

    return CompactBalanceChart(
        points=tuple(sorted(clean.items())),
        ticks=(upper, middle, lower), breaks=frozenset(breaks),
    )


def build_balance_chart(
    points: Sequence[tuple[datetime, Any]],
    *,
    width: float = 5.5,
    height: float = 1.9,
    dpi: int = 110,
    days: int = 7,
    max_gap_minutes: float = 180,
) -> ChartImage | None:
    """余额历史折线图（可选图）。

    ``points`` 是 ``[(时间, 余额)]`` 的升序序列。少于 3 个点、或时间跨度为 0 时
    返回 ``None``——**不画一张只有两个点的「趋势图」冒充分析**，模板会直接不显示
    这一块，读者不会看到一张毫无信息量的空图。

    与柱状图共用同一套配色与字体策略：中文字体缺失时整体切英文标签。
    """
    data = build_compact_balance_chart(points, max_gap_minutes=max_gap_minutes)
    if data is None:
        return None
    clean = [(stamp, float(value)) for stamp, value in data.points]
    span_hours = (clean[-1][0] - clean[0][0]).total_seconds() / 3600.0
    if span_hours <= 0:
        return None

    import matplotlib

    matplotlib.use("Agg", force=False)
    from matplotlib import pyplot as plt

    font = _cjk_font()
    cjk = font is not None
    if cjk:
        plt.rcParams["font.family"] = [font]
    plt.rcParams["axes.unicode_minus"] = False

    start = clean[0][0]
    xs = [(stamp - start).total_seconds() / 3600.0 for stamp, _ in clean]
    ys = [value for _, value in clean]

    fig, ax = plt.subplots(figsize=(width, height), dpi=dpi)
    try:
        fig.patch.set_facecolor("#ffffff")
        ax.set_facecolor("#ffffff")

        left = 0
        for right in range(1, len(xs) + 1):
            if right == len(xs) or clean[right][0] in data.breaks:
                ax.plot(xs[left:right], ys[left:right], color=BALANCE_COLOR, linewidth=2.2, zorder=3,
                        marker="." if right - left == 1 else None)
                ax.fill_between(xs[left:right], ys[left:right], min(ys), color=BALANCE_COLOR, alpha=0.10, zorder=2)
                left = right
        ax.scatter([xs[-1]], [ys[-1]], color=BALANCE_COLOR, s=18, zorder=4)
        ax.annotate(
            money_text(data.points[-1][1]),
            xy=(xs[-1], ys[-1]),
            xytext=(-4, 8), textcoords="offset points",
            ha="right", fontsize=10, color="#112d45", zorder=5,
        )

        # 最多 4 个刻度：手机端 351px 宽时 6 个「12-03 00:00」会挤成一片
        # 按实际时长均分，最后两个读数很接近时也不会重叠。
        ticks = [span_hours * i / 3 for i in range(4)]
        stamp_fmt = "%m-%d" if span_hours > 48 else "%H:%M"
        duration = clean[-1][0] - start
        ax.set_xticks(ticks)
        ax.set_xticklabels([(start + duration * i / 3).strftime(stamp_fmt) for i in range(4)])

        low, high = min(ys), max(ys)
        pad = max((high - low) * 0.18, 0.05)
        ax.set_ylim(max(0.0, low - pad) if low >= 0 else low - pad, high + pad * 2)
        _style(
            ax,
            title=f"近 {days} 天余额变化" if cjk else f"{days}-Day Balance",
            ylabel="余额（元）" if cjk else "CNY",
        )

        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor="#ffffff", bbox_inches="tight",
                    pad_inches=0.12)
    finally:
        plt.close(fig)
    return ChartImage(cid="chart_balance", filename="balance.png", data=buf.getvalue())


def build_weekly_charts(review: dict) -> list[ChartImage]:
    """同一组滚动日绘制两张独立 CID 图片，白色格表示未知。"""
    if not any(review.get("daily", [])):
        return []
    from matplotlib.figure import Figure
    from matplotlib.colors import LinearSegmentedColormap

    images = []

    def save(fig, cid):
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=175, bbox_inches="tight", pad_inches=.13)
        images.append(ChartImage(cid, cid + ".png", buf.getvalue()))

    fig = Figure(figsize=(6.3, 2.45))
    ax = fig.subplots()
    _style(ax, title="", ylabel="")
    paired = any(review["prior"])
    daily = review["daily"]
    high = max(float(x) for x in daily if x)
    for i, (today, before) in enumerate(zip(daily, review["prior"])):
        if before:
            ax.bar(i - .18, float(before), .33, color=EMPTY)
        if today:
            x = i + (.18 if paired else 0)
            color = "#c65c18" if float(today) == high and high > 0 and daily.count(today) == 1 else KWH_COLOR
            ax.bar(x, float(today), .33 if paired else .56, color=color)
            ax.annotate(today, (i, max(float(today), float(before or 0))), xytext=(0, 4), textcoords="offset points",
                        ha="center", color=color, fontsize=11, weight="bold",
                        bbox=dict(facecolor="white", edgecolor="none", pad=.4))
    if all(daily):
        ax.axhline(sum(map(float, daily)) / 7, color=FEE_COLOR, ls="--", lw=1)
    ax.set_xticks(range(7), review["labels"])
    ax.set_ylim(0, max(.1, ax.get_ylim()[1] * 1.2))
    save(fig, "week_days")

    heat = [[float(v) if v else float("nan") for v in row] for row in review["heat"]]
    if not any(any(row) for row in review["heat"]):
        return images
    fig = Figure(figsize=(6.3, 2.35))
    ax = fig.subplots()
    cmap = LinearSegmentedColormap.from_list("usage", ["#e7f0fa", "#7ccfca", KWH_COLOR, "#123461"])
    ax.pcolormesh(heat, cmap=cmap, edgecolors="white", linewidth=.85, vmin=0)
    ax.invert_yaxis()
    ax.set_yticks([i + .5 for i in range(7)], review["labels"])
    hour, minute = review["cutoff"].split(":")
    ax.set_xticks(range(0, 25, 4), [f"{(int(hour)+i)%24:02d}:{minute}" for i in range(0, 25, 4)])
    ax.tick_params(colors=MUTED, length=0, pad=6, labelsize=10)
    for spine in ax.spines.values():
        spine.set_visible(False)
    save(fig, "week_heat")
    return images
