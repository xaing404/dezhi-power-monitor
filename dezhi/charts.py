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
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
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


@dataclass(frozen=True)
class CompactBalanceChart(ChartImage):
    start_at: datetime
    end_at: datetime
    start_balance: str
    end_balance: str
    ticks: tuple[str, str, str]  # 从上到下，单位元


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


BALANCE_COLOR = "#0ea5e9"


def build_compact_balance_chart(
    points: Sequence[tuple[datetime, Any]],
) -> CompactBalanceChart | None:
    """生成透明小折线。刻度文字交给邮件 HTML，以适应邮箱的深色模式。"""
    clean: dict[datetime, Decimal] = {}
    for stamp, value in points:
        if not isinstance(stamp, datetime):
            continue
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            continue
        if amount.is_finite():
            clean[stamp] = amount
    if len(clean) < 3:
        return None

    ordered = sorted(clean.items())
    start, first = ordered[0]
    end, last = ordered[-1]
    xs = [(stamp - start).total_seconds() for stamp, _ in ordered]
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

    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    figure = Figure(figsize=(2.56, 0.84), dpi=100)
    figure.patch.set_visible(False)
    # 三条刻度线与邮件中三个 14px 行的中心对齐。
    ax = figure.add_axes((0.02, 1 / 6, 0.96, 2 / 3))
    ax.set_axis_off()
    ax.patch.set_visible(False)
    ax.set_xlim(-0.02 * xs[-1], 1.02 * xs[-1])
    ax.set_ylim(float(lower), float(upper))
    for tick in (lower, middle, upper):
        ax.axhline(float(tick), linewidth=0.75, color="#8795ab", alpha=0.62, clip_on=False)
    ys = [float(amount) for _, amount in ordered]
    ax.fill_between(xs, ys, float(lower), color=KWH_COLOR, alpha=0.13)
    ax.plot(xs, ys, color=KWH_COLOR, linewidth=2.2, clip_on=False)
    ax.scatter([xs[-1]], [ys[-1]], color=KWH_COLOR, s=15, clip_on=False, zorder=4)
    buf = io.BytesIO()
    FigureCanvasAgg(figure).print_png(buf)

    return CompactBalanceChart(
        cid="chart_balance_compact", filename="balance-compact.png", data=buf.getvalue(),
        start_at=start, end_at=end, start_balance=f"{first:.2f}", end_balance=f"{last:.2f}",
        ticks=(format(upper.normalize(), "f"), format(middle.normalize(), "f"),
               format(lower.normalize(), "f")),
    )


def build_balance_chart(
    points: Sequence[tuple[datetime, Any]],
    *,
    width: float = 5.5,
    height: float = 1.9,
    dpi: int = 110,
    days: int = 7,
) -> ChartImage | None:
    """余额历史折线图（可选图）。

    ``points`` 是 ``[(时间, 余额)]`` 的升序序列。少于 3 个点、或时间跨度为 0 时
    返回 ``None``——**不画一张只有两个点的「趋势图」冒充分析**，模板会直接不显示
    这一块，读者不会看到一张毫无信息量的空图。

    与柱状图共用同一套配色与字体策略：中文字体缺失时整体切英文标签。
    """
    clean: list[tuple[datetime, float]] = []
    for stamp, value in points:
        if stamp is None or value is None:
            continue
        try:
            clean.append((stamp, float(value)))
        except (TypeError, ValueError):
            continue
    if len(clean) < 3:
        return None
    clean.sort(key=lambda item: item[0])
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
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#ffffff")

    ax.plot(xs, ys, color=BALANCE_COLOR, linewidth=1.8, zorder=3)
    ax.fill_between(xs, ys, min(ys) * 0.98 if min(ys) > 0 else 0,
                    color=BALANCE_COLOR, alpha=0.10, zorder=2)
    ax.scatter([xs[-1]], [ys[-1]], color=BALANCE_COLOR, s=18, zorder=4)
    ax.annotate(
        f"{ys[-1]:.2f}",
        xy=(xs[-1], ys[-1]),
        xytext=(-4, 8), textcoords="offset points",
        ha="right", fontsize=8, color="#111827", zorder=5,
    )

    # 最多 4 个刻度：手机端 351px 宽时 6 个「12-03 00:00」会挤成一片
    step = max(1, len(clean) // 4)
    ticks = list(range(0, len(clean), step))
    if ticks[-1] != len(clean) - 1:
        ticks.append(len(clean) - 1)
    stamp_fmt = "%m-%d" if span_hours > 48 else "%H:%M"
    ax.set_xticks([xs[i] for i in ticks])
    ax.set_xticklabels([clean[i][0].strftime(stamp_fmt) for i in ticks])

    low, high = min(ys), max(ys)
    pad = max((high - low) * 0.18, 0.05)
    ax.set_ylim(max(0.0, low - pad), high + pad)
    _style(
        ax,
        title=f"近 {days} 天余额变化" if cjk else f"{days}-Day Balance",
        ylabel="余额（元）" if cjk else "CNY",
        cjk=cjk,
    )

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="#ffffff", bbox_inches="tight",
                pad_inches=0.12)
    plt.close(fig)
    return ChartImage(cid="chart_balance", filename="balance.png", data=buf.getvalue())
