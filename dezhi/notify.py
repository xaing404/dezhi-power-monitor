"""通知渠道：本期落地 QQ 邮箱（SMTP），保留 webhook 扩展位。

设计取舍：
    * 只用标准库（smtplib + email），不引入新依赖；
    * 465 走 SMTPS；587 需显式配置 use_ssl=False 走 STARTTLS（QQ 邮箱两者都支持）；
    * 认证失败单独报错，提示「授权码 ≠ 登录密码」——这是最常见的坑；
    * 邮件内容同时给纯文本与 HTML，QQ 邮箱两个版本都能正常显示。

视觉与结构：
    所有模板共用 :mod:`dezhi.mailui` 的设计令牌与 table 布局组件，
    统一成「品牌头 → 核心数字 → 数据卡片 → 图表 → 提示条 → 页脚」六段式。
    纯文本与 HTML 由**同一份字段列表**渲染，保证两个版本的核心信息完全一致 ——
    只美化 HTML 而不同步纯文本，等于给不支持 HTML 的客户端埋了个信息缺失的坑。
"""

from __future__ import annotations

import html as html_mod
import logging
import smtplib
import ssl
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import Any, Sequence

from . import mailui as ui
from .errors import NotifyError
from .levels import KIND_RECOVERED, LevelSpec
from .summary import format_runtime

log = logging.getLogger("dezhi.notify")

# 标题统一前缀。模板负责生成带品牌的完整标题，发送层发现已经带品牌就不再叠加
# ``subject_prefix``，避免出现「[德智用电] 【德智用电】…」这种叠buff。
BRAND_MARK = "【德智用电】"
BRAND_ALIASES = ("【德智用电】", "[德智用电]", "德智用电")


def _mask_email(address: str) -> str:
    """日志脱敏：只保留本地部分前 4 位，如 12345678@qq.com -> 1234***@qq.com。"""
    text = (address or "").strip()
    if not text:
        return "<未配置>"
    if "@" not in text:
        return f"{text[:2]}***" if len(text) > 2 else "***"
    local, domain = text.rsplit("@", 1)
    if not local:
        masked = "***"
    elif len(local) <= 2:
        masked = f"{local[:1]}***"
    else:
        masked = f"{local[:4]}***"
    return f"{masked}@{domain}"


class EmailNotifier:
    def __init__(self, cfg: dict[str, Any]):
        section = (cfg or {}).get("notify", {}).get("email", {})
        self.cfg = section
        self.enabled = bool(section.get("enabled", False))
        self.host = str(section.get("smtp_host") or "smtp.qq.com")
        self.port = int(section.get("smtp_port") or 465)
        self.use_ssl = bool(section.get("use_ssl", True))
        self.username = str(section.get("username") or "").strip()
        self.auth_code = str(section.get("auth_code") or "").strip()
        self.sender = str(section.get("sender") or self.username).strip()
        self.recipients = [x for x in (section.get("recipients") or []) if x]
        self.prefix = str(section.get("subject_prefix") or "")
        self.timeout = float(section.get("timeout") or 15)
        self.max_retries = max(0, int(section.get("max_retries", 2) or 0))
        self.retry_delay = max(0.0, float(section.get("retry_delay_seconds", 1.0) or 0))

    # ------------------------------------------------------------------ 校验
    def readiness(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "notify.email.enabled = false"
        if not self.username:
            return False, "缺少发件账号（DEZHI_SMTP_USER）"
        if not self.auth_code:
            return False, "缺少授权码（DEZHI_SMTP_AUTH_CODE，不是登录密码）"
        if not self.recipients:
            return False, "缺少收件人（DEZHI_MAIL_TO）"
        return True, "ok"

    def mask(self) -> str:
        """日志里用的脱敏描述：不打印授权码，也不打印完整邮箱地址。"""
        to = ", ".join(_mask_email(x) for x in self.recipients) or "<未配置>"
        sender = _mask_email(self.username) if self.username else "<未配置>"
        return f"{sender} -> {to} via {self.host}:{self.port}"

    def subject_line(self, subject: str) -> str:
        """标题最终形态：模板已带品牌标记时不再叠加配置前缀。

        ``subject_prefix`` 是给「裸标题」兜底用的（例如 CLI 直接 send 的自检邮件），
        模板自己生成的标题已经含 ``【德智用电】``，再叠一层会变成
        ``[德智用电] 【德智用电】YOUR_ROOM_NAME …``，收件箱里非常难看。

        品牌检测扫**整串**而不是只看开头 8 个字符：实发验收时给标题加 ``[测试]``
        前缀，只查开头就会漏判，结果变成 ``[德智用电] [测试] 【德智用电】…``。
        """
        text = (subject or "").strip()
        if not self.prefix or text.startswith(self.prefix):
            return text
        if any(alias in text for alias in BRAND_ALIASES):
            return text
        return f"{self.prefix} {text}".strip()

    # ------------------------------------------------------------------ 发送
    def send(
        self,
        subject: str,
        body: str,
        html: str | None = None,
        images: Sequence[tuple[str, bytes]] | None = None,
    ) -> None:
        """发送邮件；``images`` 为 ``[(cid, png_bytes)]``，用 CID 内嵌进 HTML。

        失败重试只针对网络类错误：认证失败重试多少次都是错，直接抛。
        """
        ok, why = self.readiness()
        if not ok:
            raise NotifyError(f"邮件未配置：{why}")

        attempts = self.max_retries + 1
        last_exc: NotifyError | None = None
        for attempt in range(attempts):
            try:
                self._send_once(subject, body, html, images)
                if attempt:
                    log.info("邮件第 %d 次重试成功", attempt + 1)
                log.info("邮件已发送 %s", self.mask())
                return
            except NotifyError as exc:
                last_exc = exc
                auth_failed = "认证失败" in str(exc)
                if auth_failed or attempt >= attempts - 1:
                    raise
                delay = self.retry_delay * (attempt + 1)
                log.warning(
                    "邮件发送失败（第 %d/%d 次）：%s；%.0fs 后重试",
                    attempt + 1, attempts, exc, delay,
                )
                if delay:
                    time.sleep(delay)
        if last_exc is not None:  # pragma: no cover - 循环必然 return 或 raise
            raise last_exc

    def _send_once(
        self,
        subject: str,
        body: str,
        html: str | None,
        images: Sequence[tuple[str, bytes]] | None,
    ) -> None:
        message = self.build_message(subject, body, html, images)
        context = ssl.create_default_context()
        try:
            if self.use_ssl:
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    self.host, self.port, timeout=self.timeout, context=context
                )
            else:
                server = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
                server.starttls(context=context)
            with server:
                server.login(self.username, self.auth_code)
                server.send_message(message)
        except smtplib.SMTPAuthenticationError as exc:
            raise NotifyError(
                f"SMTP 认证失败（{self.host}:{self.port}）：QQ 邮箱要用「授权码」而不是登录密码；{exc}"
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise NotifyError(
                f"SMTP 发送失败（{self.host}:{self.port}）：{type(exc).__name__}: {exc}"
            ) from exc

    def build_message(
        self,
        subject: str,
        body: str,
        html: str | None = None,
        images: Sequence[tuple[str, bytes]] | None = None,
    ) -> EmailMessage:
        """按发送格式组装 ``EmailMessage``，不联网。

        单独抽出来是为了让「实发前先验收 MIME 结构」成为可能：
        脚本可以先检查 multipart 层级、CID 与图片数量，再决定要不要真的发出去；
        测试里也能断言结构而不碰 SMTP。
        """
        message = EmailMessage()
        message["Subject"] = self.subject_line(subject)
        message["From"] = formataddr(("德智用电", self.sender))
        message["To"] = ", ".join(self.recipients)
        message["Date"] = formatdate(localtime=True)
        message.set_content(body, charset="utf-8")
        if html:
            message.add_alternative(html, subtype="html", charset="utf-8")
            if images:
                # 把 text/html 部分升级成 multipart/related，图片以 CID 挂在它下面，
                # 收件端直接从邮件内部解析，不需要任何外链或图床。
                html_part = message.get_payload()[1]
                for cid, data in images:
                    # disposition 必须显式写 inline：add_related 一旦带 filename
                    # 就会退化成 attachment，部分客户端会把它列成附件而不是正文图。
                    html_part.add_related(
                        data,
                        maintype="image",
                        subtype="png",
                        cid=f"<{cid}>",
                        filename=f"{cid}.png",
                        disposition="inline",
                    )
        return message


# ---------------------------------------------------------------------- 渲染
FONT = ui.FONT


def _rows_text(rows: Sequence[tuple[str, str]]) -> str:
    """纯文本正文：``标签：值`` 一行一个，与 HTML 卡片同源。"""
    return "\n".join(f"{k}：{v}" for k, v in rows)


def _runtime_unknown_text(avg_window: dict[str, Any] | None) -> str:
    """「预计可用」算不出来时的占位文案：写清缺什么、什么时候能恢复。

    旧实现直接 ``if days_left is not None or hours_left is not None`` 才追加整行，
    两个值都是 None 时整行消失。线上看到的效果就是「邮件少了一个字段」，
    而真实原因是 7 天窗口覆盖率不足（冷启动前 5.25 天必然发生）。
    """
    info = avg_window or {}
    coverage = info.get("coverage_hours")
    required = info.get("required_hours")
    days = float(info.get("window_days") or 7.0)
    if coverage is not None and required:
        return (
            f"数据不足（近 {days:.0f} 天仅覆盖 {float(coverage) / 24.0:.1f} 天，"
            f"需 ≥{float(required) / 24.0:.1f} 天；读数继续积累后自动恢复）"
        )
    return "数据不足（本地有效读数不足 2 条或覆盖不足，暂无法推算日均消费）"


def _estimate_rows(runtime: dict[str, Any], *, note: str = "") -> list[tuple[str, str]]:
    """把 ``runtime``（``RuntimeEstimate.as_dict()``）渲染成「预计可用 + 估算依据」。

    ``note`` 追加到「估算依据」行，用来说明这封邮件为什么走了备用口径。
    """
    hours_p50 = float(runtime["hours_p50"])
    days_p50 = runtime.get("days_p50")
    if days_p50 is None:
        days_p50 = round(hours_p50 / 24.0, 1)
    if runtime.get("truncated"):
        # docs/14 §P0-3：触达积分上限时给的是下限值，必须标「≥」，不能当精确值展示
        text = f"≥ {hours_p50:.1f} 小时（≥ {float(days_p50):.1f} 天，积分上限）"
    else:
        text = f"约 {hours_p50:.1f} 小时（{float(days_p50):.1f} 天）"
    hours_cons = runtime.get("hours_cons")
    if hours_cons is not None:
        text += f"，保守 {float(hours_cons):.1f} 小时"
    basis = (
        f"{runtime.get('method') or '-'} / 置信度 {runtime.get('confidence') or '-'}"
        f"（按近期速率与小时画像估算）"
    )
    if note:
        basis += f"；{note}"
    return [("预计可用", text), ("估算依据", basis)]


def _room_meta(room_name: str, code: str, device: str = "") -> list[str]:
    meta = [f"房间 {room_name}"]
    if device and device != "-":
        meta.append(f"电表 {device}")
    if code and code != "-":
        meta.append(f"编码 {code}")
    return meta


def _footer_lines(*, stamp: str, room: str = "", code: str = "", device: str = "",
                  extra: Sequence[str] = ()) -> list[str]:
    lines: list[str] = []
    if stamp:
        lines.append(f"数据更新时间：{stamp}")
    parts = [p for p in (room, f"编码 {code}" if code and code != "-" else "",
                         f"电表 {device}" if device and device != "-" else "") if p]
    if parts:
        lines.append(" · ".join(parts))
    lines.extend(extra)
    lines.append("本邮件由德智用电余额监控自动发送，请勿直接回复。")
    return lines


def _stamp_text(value: Any) -> str:
    """统一时间展示：``2026-12-09 22:00``。

    汇总模块给的是 ``isoformat(timespec="seconds")`` 字符串（``2026-12-09T22:00:00+08:00``），
    直接塞进邮件会带 ``T`` 和时区后缀——读者要的是「几点」，不是机器时间戳。
    """
    if value in (None, ""):
        return "-"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M")


def _subject(room: str, text: str, detail: str = "") -> str:
    """统一标题：``【德智用电】房间 通知类型（关键信息）``。

    品牌前缀只出现一次（发送层见到品牌标记就不再叠加 ``subject_prefix``），
    关键信息放括号里，收件箱列表里能直接看到「哪个房间、多少钱」。
    """
    head = f"{BRAND_MARK}{room} {text}" if room else f"{BRAND_MARK}{text}"
    return f"{head}（{detail}）" if detail else head


def _short_stamp(value: Any) -> str:
    """``MM-DD HH:MM``：卡片里够用，且不会把三列布局挤成四行。"""
    text = str(value or "").replace("T", " ")
    if len(text) >= 16 and text[4] == "-" and text[7] == "-":
        return text[5:16]
    return text or "-"


def _delta_tone(pct: Any) -> str:
    """环比方向 → 语义色：电费上涨是坏消息（橙），下降是好消息（绿）。"""
    if pct is None:
        return ""
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return ""
    if value >= 1.0:
        return "alert"
    if value <= -1.0:
        return "ok"
    return "neutral"


# ------------------------------------------------------------------ 余额告警
def render_alert(
    reading,
    cfg: dict[str, Any],
    *,
    level: str,
    rate=None,
    days_left: float | None = None,
    hours_left: float | None = None,
) -> tuple[str, str, str]:
    """余额告警邮件。level: warn（10 元线，仅日志时也用得上）/ critical（5 元线）。"""
    threshold = float(
        cfg["alert"].get("mail_threshold" if level == "critical" else "threshold", 0)
    )
    room_name = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    device = (reading.room.device_id if reading.room else "") or "-"
    amount = f"{reading.amount:.2f}" if reading.amount is not None else "-"
    stamp = reading.fetched_at.strftime("%Y-%m-%d %H:%M:%S")

    is_critical = level == "critical"
    title = "电费余额紧急告警" if is_critical else "电费余额偏低提醒"
    status = "danger" if is_critical else "warn"
    subject = _subject(room_name, title, f"余额 {amount} 元")

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("当前余额", f"{amount} 元"),
        ("告警阈值", f"{threshold:.2f} 元"),
    ]
    if reading.today_spend is not None:
        rows.append((
            "今日已花费",
            f"{reading.today_spend} 元（{reading.today_kwh} kWh × {reading.unit_price} 元/kWh）",
        ))
    if rate is not None and getattr(rate, "rate", None) is not None:
        rows.append(("最近一小时", f"{rate.rate} 元/小时"))
    if days_left is not None or hours_left is not None:
        runtime_text = format_runtime(reading.amount, days_left, hours_left)
    else:
        # 字段缺失必须写原因，不能整行消失：读者无法区分「没有数据」和「模板漏字段」
        runtime_text = _runtime_unknown_text(None)
    rows.append(("预计可用", runtime_text))
    rows.append(("时间", stamp))

    advice = (
        "余额已低于告警线，请尽快完成充值，避免影响正常用电。"
        if is_critical else
        "余额已进入预警区间，建议在方便时充值，避免后续断电。"
    )

    blocks = [
        ui.brand_header(
            title=title,
            subtitle=f"当前余额已低于 {threshold:.2f} 元阈值",
            status=status,
            badge="紧急告警" if is_critical else "余额提醒",
            meta=_room_meta(room_name, code, device),
        ),
        ui.hero(
            label="当前电费余额",
            value=amount,
            unit="元",
            status=status,
            caption=f"告警阈值 {threshold:.2f} 元",
            sub=f"数据更新于 {stamp}",
        ),
        ui.row(ui.stat_grid([
            ("当前预警阈值", f"{threshold:.2f} 元", "余额低于此线触发本邮件"),
            ("预计剩余可用", _runtime_hours_value(days_left, hours_left),
             _runtime_hours_sub(days_left, hours_left, "按近期用电速率推算")),
        ], cols=2), padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.section("详细信息", ui.detail_table(rows))),
        ui.row(ui.callout("建议操作", advice, status=status), padding=f"0 {ui.PAD_X}px"),
        ui.row(ui.spacer(18)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp, room=room_name, code=code, device=device)),
        preheader=f"{room_name} 当前余额 {amount} 元，已低于 {threshold:.2f} 元阈值",
        # 保留原有契约：本模板返回 HTML 片段（不含 <html> 外壳），
        # 片段自带外层 table 与页面底色，邮件客户端里渲染效果与完整文档一致。
        document=False,
    )
    body = _rows_text(rows) + f"\n\n建议：{advice}"
    return subject, body, html


# ------------------------------------------------------------------ 短时高耗
def render_spike(
    reading,
    cfg: dict[str, Any],
    rate,
    *,
    baseline: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """短时高耗告警邮件。

    ``baseline`` 是「平时用电水平」，由调用方按近 7 天余额净额斜率折算成
    ``{"avg_daily": Decimal, "days": 7}``。历史不足时传 ``None``，
    模板会明确写「暂无法对比」，而不是编一个不存在的正常值。
    """
    spike = cfg["alert"].get("spike", {})
    threshold = float(spike.get("threshold", 4.0))
    room_name = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    device = (reading.room.device_id if reading.room else "") or "-"
    amount = f"{reading.amount:.2f}" if reading.amount is not None else "-"
    stamp = reading.fetched_at.strftime("%Y-%m-%d %H:%M:%S")
    gap = float(rate.gap_minutes or 0)
    window = f"{gap:.0f} 分钟"
    title = "短时异常高耗"
    subject = _subject(room_name, f"{title}提醒", f"{rate.rate} 元/小时")

    # 超出量：rate 可能不是 Decimal（测试里会传字符串），算不出就不展示
    excess = ""
    try:
        excess = f"{float(rate.rate) - threshold:+.2f}"
    except (TypeError, ArithmeticError, ValueError):
        excess = ""
    # 前后两次余额变化：上一次余额可由「当前余额 + 窗口花费」反推，公式成立的前提是
    # 窗口内没有充值；HourlyRate 只在 delta > 0 时构造，所以这里一定成立。
    previous_amount = ""
    try:
        previous_amount = f"{(reading.amount + Decimal(str(rate.delta))):.2f}"
    except (TypeError, ArithmeticError, InvalidOperation):  # 兜底：算不出就留空
        previous_amount = ""

    # 平时水平：元/天 ÷ 24 = 元/小时。只有调用方给了基线才算倍数。
    base_hourly: float | None = None
    multiple: float | None = None
    if baseline:
        try:
            avg_daily = float(baseline.get("avg_daily"))
            if avg_daily > 0:
                base_hourly = avg_daily / 24.0
                multiple = float(rate.rate) / base_hourly
        except (TypeError, ValueError, ArithmeticError):
            base_hourly = None

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("当前余额", f"{amount} 元"),
        ("异常速率", f"{rate.rate} 元/小时"),
        ("告警阈值", f"{threshold:.2f} 元/小时"),
    ]
    if excess:
        rows.append(("超出阈值", f"{excess} 元/小时"))
    rows.append(("检测窗口", f"{window}" + (f"（{rate.prev_at:%H:%M} → {rate.at:%H:%M}）"
                                        if rate.prev_at else "")))
    rows.append(("窗口花费", f"{rate.delta} 元"))
    if previous_amount:
        rows.append(("上一次余额", f"约 {previous_amount} 元（按当前余额 + 窗口花费反推）"))
    if base_hourly is not None:
        rows.append(("近 7 天平均", f"{base_hourly:.2f} 元/小时"))
        if multiple is not None:
            rows.append(("相当于平时", f"{multiple:.1f} 倍"))
    rows.append(("检测时间", stamp))

    # 第一组卡片：异常本身
    detect_cards = [
        ("检测窗口", window,
         f"{rate.prev_at:%H:%M} → {rate.at:%H:%M}" if rate.prev_at else "最近两次读数"),
        ("窗口内花费", f"{rate.delta} 元", f"折合 {rate.rate} 元/小时"),
        ("当前余额", f"{amount} 元",
         f"上一次约 {previous_amount} 元" if previous_amount else "上一次读数未知"),
    ]
    # 第二组卡片：与平时对比（有基线才出）
    compare_cards: list[Sequence[str | None]] = []
    if base_hourly is not None:
        compare_cards = [
            ("近 7 天平均速率", f"{base_hourly:.2f} 元/小时", "按近 7 天余额净额折算"),
            ("本次异常速率", f"{rate.rate} 元/小时",
             f"超出阈值 {excess} 元/小时" if excess else "本次检测值"),
            ("相当于平时", f"{multiple:.1f} 倍" if multiple is not None else "-",
             "当前速率 ÷ 平时速率"),
        ]

    advice = (
        "本次检测发现短时间内用电消耗较高，建议检查宿舍内的用电设备。"
        "本邮件只提示速率异常，具体原因需结合实际用电情况判断。"
    )

    blocks = [
        ui.brand_header(
            title=title,
            subtitle=f"最近 {window} 用电速率 {rate.rate} 元/小时，高于 {threshold:.2f} 元/小时阈值",
            status="alert",
            badge="异常高耗",
            meta=_room_meta(room_name, code, device),
        ),
        ui.hero(
            label="异常用电速率",
            value=f"{rate.rate}",
            unit="元/小时",
            status="alert",
            caption=f"告警阈值 {threshold:.2f} 元/小时（超出 {excess}）" if excess
                    else f"告警阈值 {threshold:.2f} 元/小时",
            sub=f"检测时间 {stamp}",
        ),
        ui.row(ui.stat_grid(detect_cards, cols=3), padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(
            ui.section("与平时用电对比", ui.stat_grid(compare_cards, cols=3))
            if compare_cards else
            ui.section("与平时用电对比", ui.empty_data_box(
                "历史读数不足，暂无法对比平时用电水平。",
                detail="积累 7 天以上读数后自动恢复对比。",
            )),
            padding=f"0 {ui.PAD_X - 6}px",
        ),
        ui.row(ui.callout("建议操作", advice, status="alert"), padding=f"0 {ui.PAD_X}px"),
        ui.row(ui.spacer(18)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp, room=room_name, code=code, device=device)),
        preheader=f"{room_name} 最近 {window} 用电速率 {rate.rate} 元/小时，超过阈值",
        document=False,
    )
    body = _rows_text(rows) + f"\n\n{advice}"
    return subject, body, html


# ------------------------------------------------------------------ Token 失效
def _safe_error_text(exc: Any) -> str:
    """给用户看的错误摘要：只留业务码与文案，不带路径、栈和内部变量。

    完整异常留在本地日志（``logging``），邮件里只给「发生了什么」，不给
    「代码哪一行炸了」——收件人并不需要，也看不懂。
    """
    code = getattr(exc, "code", None)
    msg = getattr(exc, "msg", None)
    if code is not None and msg:
        return f"[{code}] {msg}"
    text = str(exc or "").strip().splitlines()[0] if str(exc or "").strip() else "未知错误"
    return text[:200]


def render_auth_failure(
    exc: Any,
    cfg: dict[str, Any],
    *,
    when: datetime | None = None,
) -> tuple[str, str, str]:
    """Token 失效通知：登录态 103 时监控已无法查询，需要人工重新抓包。"""
    room = (cfg or {}).get("room", {}) or {}
    room_name = room.get("name") or "房间"
    code = room.get("code") or "-"
    device = room.get("device_id") or "-"
    stamp = (when or datetime.now().astimezone()).strftime("%Y-%m-%d %H:%M:%S")
    title = "系统 Token 失效提醒"
    subject = _subject("", title, "余额监控暂停")

    error_text = _safe_error_text(exc)
    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("异常类型", "登录态失效（Token 过期或被平台吊销）"),
        ("错误摘要", error_text),
        ("发生时间", stamp),
    ]

    steps = [
        "电脑版微信打开小程序，首页下拉刷新一次，重新抓包",
        "Docker 部署时用新 token 重建容器",
        "token 更新后监控自动恢复，无需修改其他配置",
    ]
    commands = ui.command_block([
        "python recon/pc_capture.py --save-token",
        "docker rm -f dezhi-electricity",
        "docker run -d --name dezhi-electricity --restart unless-stopped \\",
        '  -e TZ=Asia/Shanghai -e DEZHI_TOKEN="<新 token>" \\',
        "  -v dezhi-state:/app/.state <镜像>",
    ])
    impact = "在恢复之前，余额告警、日报、周报都不会触发。"

    blocks = [
        ui.brand_header(
            title=title,
            subtitle="余额监控已暂停，需要手动更新 Token",
            status="danger",
            badge="系统异常",
            meta=_room_meta(room_name, code, device),
        ),
        ui.row(ui.notice(
            "监控已无法查询余额，请在处理完成前不要依赖本系统的告警。",
            status="danger", label="当前状态",
        ), padding=f"{ui.PAD_Y}px {ui.PAD_X}px 0"),
        ui.row(ui.stat_grid([
            ("异常类型", "Token 失效", "登录态被平台拒绝"),
            ("发生时间", stamp[:16], "本次检测到的时间"),
            ("影响范围", "告警 / 日报 / 周报", "全部暂停"),
        ], cols=3)),
        ui.row(ui.section("详细信息", ui.detail_table([
            ("房间", f"{room_name}（{code}）"),
            ("错误摘要", error_text),
        ]))),
        ui.row(ui.callout("需要你做的操作", impact, status="danger", actions=steps,
                          extra_html=commands),
               padding=f"0 {ui.PAD_X}px"),
        ui.row(ui.spacer(18)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(
            stamp=stamp, room=room_name, code=code, device=device,
            extra=("完整技术细节请查看本地运行日志。",),
        )),
        preheader="余额监控已暂停，需要重新抓包更新 Token",
        document=False,
    )
    text_steps = [
        "电脑版微信打开小程序，首页下拉刷新一次，重新抓包：\n"
        "   python recon/pc_capture.py --save-token",
        "Docker 部署时用新 token 重建容器：\n"
        "   docker rm -f dezhi-electricity\n"
        "   docker run -d --name dezhi-electricity --restart unless-stopped \\\n"
        '     -e TZ=Asia/Shanghai -e DEZHI_TOKEN="<新 token>" \\\n'
        "     -v dezhi-state:/app/.state <镜像>",
        "token 更新后监控自动恢复，无需修改其他配置。",
    ]
    body = _rows_text(rows) + "\n\n处理步骤：\n" + "\n".join(
        f"{index}. {step}" for index, step in enumerate(text_steps, start=1)
    ) + f"\n\n{impact}"
    return subject, body, html


# ------------------------------------------------------------------ 用量文案
def _usage_text(usage: dict[str, Any] | None) -> str:
    """窗口用量文案：区分「读数不足」「覆盖不足」「完整」三种情况。

    旧版在只有 1 条读数时输出「数据不足（实际覆盖 0.0 小时）」，把「窗口内根本没有
    第二条读数」说成「覆盖了 0 小时」，掩盖了真实原因（采集断档 / 轮询间隔大于窗口）。
    """
    if not usage:
        return "无数据"
    samples = usage.get("samples")
    coverage = float(usage.get("coverage_hours") or 0)
    window_hours = float(usage.get("window_hours") or 0)
    target = f"目标 {window_hours:.1f} 小时" if window_hours else ""
    if usage.get("spend_text") is None:
        if samples is not None and int(samples) < 2:
            prev_gap = usage.get("prev_gap_minutes")
            if prev_gap:
                gap = float(prev_gap)
                gap_text = (
                    f"{gap / 60.0:.1f} 小时前" if gap >= 90 else f"{gap:.0f} 分钟前"
                )
                # 只有明显超出窗口（> 1.5 倍）才叫断档；差几秒被挤出窗口属于边界抖动
                outage = gap > max(window_hours * 60.0 * 1.5, 90.0)
                tail = "，采集断档" if outage else "，刚好落在窗口外"
                return f"读数不足（窗口内仅 {int(samples)} 条；上一条读数在 {gap_text}{tail}）"
            return f"读数不足（窗口内仅 {int(samples)} 条，无法计算{target and '，' + target}）"
        return f"数据不足（实际覆盖 {coverage:.1f} 小时{target and ' / ' + target}）"
    text = f"{usage['spend_text']} 元"
    if usage.get("kwh_text") is not None:
        text += f" / {usage['kwh_text']} kWh"
    if not usage.get("sufficient"):
        text += f"（仅覆盖 {coverage:.1f} 小时{target and ' / ' + target}）"
    return text


def _delta_text(delta_text: Any, pct: Any) -> str:
    if delta_text is None:
        return "数据不足，暂不比较"
    if pct is None:
        return f"{delta_text} 元"
    return f"{delta_text} 元（{float(pct):+.1f}%）"


# ------------------------------------------------------------------ 重复提醒
def render_repeat(
    reading,
    cfg: dict[str, Any],
    *,
    usage: dict[str, Any] | None = None,
    avg7: dict[str, Any] | None = None,
    days_left: float | None = None,
    hours_left: float | None = None,
    runtime: dict[str, Any] | None = None,
    avg_window: dict[str, Any] | None = None,
    last_alert: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """低余额高频提醒邮件（≤3 元，每 30 分钟）。

    ``runtime`` 为 ``summary.repeat_context()`` 返回的优化估算块：
    ``mode=on`` 且 P50 可用时展示「P50 + 保守值 + 置信度」；
    ``mode=shadow`` 时**旧口径有值就保持旧展示**（不改变上线前的观感）。

    展示优先级（自上而下，命中即止）：

    1. ``mode=on`` 且 P50 可用 → 新口径 P50 + 保守值 + 估算依据；
    2. 旧口径给不出数、但 ``runtime`` 算出 P50（shadow 也会算）→ 用新口径补位，
       并在估算依据里注明「备用估算」——**不能让整行消失**；
    3. 旧口径有值（``days_left`` / ``hours_left``，可能来自 ``daily_burn`` 兜底）→ 旧格式；
    4. 都没有 → 明确写「数据不足（覆盖 X 天 / 需 Y 天）」。

    第 2 条是 2026-12-09 线上缺字段的直接修复：冷启动前 5.25 天 7 天窗口覆盖率
    永远达不到 75%，旧口径恒为 None，而 shadow 模式又禁止展示新口径，
    两个分支同时不命中就把「预计可用」整行静默丢掉了。

    ``last_alert`` 是上一条**已发送**的同类型提醒（``{"amount", "at", "minutes"}``），
    用来展示「距离上一次通知的状态变化」——重复提醒最需要回答的问题不是
    「现在多少钱」，而是「比刚才又少了多少」。

    正文已不再展示「近 7 天日均」与「提醒频率」两行。``avg7`` 仍保留为入参，
    以兼容 ``summary.repeat_context()`` 的返回结构（``cli.py`` 用 ``**context`` 展开传入）。

    视觉上刻意比普通余额告警更紧凑：高频邮件每天会收到很多封，
    把详情表格收成一张卡片 + 一个提示条即可，不需要重复堆砌历史数据。
    """
    repeat = cfg.get("alert", {}).get("repeat", {}) or {}
    threshold = float(repeat.get("threshold", 3.0))
    room_name = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    device = (reading.room.device_id if reading.room else "") or "-"
    amount = f"{reading.amount:.2f}" if reading.amount is not None else "-"
    stamp = reading.fetched_at.strftime("%Y-%m-%d %H:%M:%S")
    title = "低余额提醒"
    subject = _subject(room_name, title, f"余额 {amount} 元")

    show_new = bool(runtime) and runtime.get("mode") == "on" \
        and runtime.get("hours_p50") is not None
    # 旧口径（近 7 天日均）在部署初期必然算不出数：7 天窗口要求 75% 覆盖，
    # 冷启动前 5.25 天永远不达标。此时若新算法已经算出 P50（shadow 也会算），
    # 就拿它补位并标注「备用估算」——字段可以降级，但不能消失。
    show_backup = (
        not show_new
        and days_left is None
        and hours_left is None
        and bool(runtime)
        and runtime.get("hours_p50") is not None
    )

    window_minutes = float((usage or {}).get("window_minutes") or 60)
    window_key = f"最近 {window_minutes:.0f} 分钟"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("当前余额", f"{amount} 元"),
        ("触发阈值", f"{threshold:.2f} 元"),
        (window_key, _usage_text(usage)),
    ]
    if show_new:
        rows.extend(_estimate_rows(runtime))
    elif show_backup:
        rows.extend(_estimate_rows(
            runtime, note="旧口径 7 天覆盖不足，本行为备用估算，仅供参考",
        ))
    elif days_left is not None or hours_left is not None:
        rows.append(("预计可用", format_runtime(reading.amount, days_left, hours_left)))
    else:
        rows.append(("预计可用", _runtime_unknown_text(avg_window)))

    # 距上一次提醒的状态变化：优先用上一条已发送提醒的余额，退化为「较上一条读数」
    change_card: Sequence[str | None] | None = None
    try:
        if last_alert and last_alert.get("amount") is not None:
            last_amount = Decimal(str(last_alert["amount"]))
            delta = Decimal(amount) - last_amount
            minutes = last_alert.get("minutes")
            when_text = f"{float(minutes):.0f} 分钟前" if minutes is not None else "上次提醒"
            rows.append((
                "较上次提醒",
                f"{delta:+.2f} 元（上次 {last_amount:.2f} 元，{when_text}）",
            ))
            change_card = (
                "较上次提醒", f"{delta:+.2f} 元",
                f"{when_text} {last_amount:.2f} 元",
                "alert" if delta < 0 else "ok",
            )
    except (InvalidOperation, TypeError, ValueError):
        change_card = None

    if change_card is None:
        spend_text = (usage or {}).get("spend_text")
        try:
            spend = Decimal(str(spend_text))
            delta = -spend
            prev_gap = (usage or {}).get("prev_gap_minutes")
            gap_text = (f"{float(prev_gap):.0f} 分钟前" if prev_gap else "上一条读数")
            rows.append(("较上一条读数", f"{delta:+.2f} 元（{gap_text}）"))
            change_card = ("较上一条读数", f"{delta:+.2f} 元", f"{gap_text}的窗口花费",
                           "alert" if delta < 0 else "ok")
        except (InvalidOperation, TypeError, ValueError):
            change_card = ("较上一条读数", "暂无数据", "需要至少两条有效读数")

    rows.append(("时间", stamp))

    runtime_row = next((v for k, v in rows if k == "预计可用"), "暂无数据")
    usage_row = next((v for k, v in rows if k == window_key), "无数据")

    prev_gap = (usage or {}).get("prev_gap_minutes")
    gap_note = ""
    if last_alert and last_alert.get("minutes") is not None:
        gap_note = f"距上次提醒 {float(last_alert['minutes']):.0f} 分钟"
    elif prev_gap:
        gap = float(prev_gap)
        gap_note = f"距上一条读数 {gap:.0f} 分钟" if gap < 90 else f"距上一条读数 {gap / 60.0:.1f} 小时"

    advice = "余额已低于阈值，请尽快充值，避免停电。"

    blocks = [
        ui.brand_header(
            title=title,
            subtitle=f"余额 {amount} 元，低于 {threshold:.2f} 元阈值",
            status="alert",
            badge="高频提醒",
            meta=_room_meta(room_name, code, device),
        ),
        ui.hero(
            label="当前电费余额",
            value=amount,
            unit="元",
            status="alert",
            caption=f"触发阈值 {threshold:.2f} 元",
            sub=gap_note or f"数据更新于 {stamp}",
        ),
        ui.row(ui.stat_grid([
            ("预计可用", runtime_row, "按近期用电速率推算"),
            (window_key, usage_row, "本窗口内的用电与花费"),
            change_card,
        ], cols=3), padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.callout("建议操作", advice, status="alert"), padding=f"0 {ui.PAD_X}px"),
        ui.row(ui.spacer(14)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp, room=room_name, code=code, device=device)),
        preheader=f"{room_name} 余额 {amount} 元，请尽快充值",
        document=False,
    )
    body = _rows_text(rows) + f"\n\n{advice}"
    return subject, body, html


# ------------------------------------------------------------------ 日报
def _daily_avg_text(report: dict[str, Any], key: str) -> str:
    amount = report.get(f"{key}_text")
    if amount is None:
        return "数据不足"
    text = f"{amount} 元/天"
    kwh = report.get(f"{key}_kwh_text")
    if kwh is not None:
        text += f"（{kwh} kWh/天）"
    return text


def _runtime_hours_value(days: Any, hours: Any) -> str:
    """卡片数值：只放小时数，避免整串括号在窄屏被拆行。"""
    if hours is None:
        return "暂无数据"
    return f"{float(hours):.1f} 小时"


def _runtime_hours_sub(days: Any, hours: Any, note: str) -> str:
    """卡片副标题：天数 + 口径说明。"""
    if hours is None:
        return "数据不足，继续采集后自动恢复"
    if days is not None and float(days) >= 1.0:
        return f"约 {float(days):.1f} 天 · {note}"
    return f"不足 1 天 · {note}"


def _runtime_card(report: dict[str, Any]) -> tuple[str, str]:
    """卡片里的「预计可用」：数值只放小时，天数进副标题。

    整串「307.3 小时（12.8 天）」在 375px 手机的三列卡片里会被拆成
    「307.3 小时（12.8 / 天）」，括号断行比换行本身更难看。
    """
    hours = report.get("hours_left")
    days = report.get("days_left")
    return (_runtime_hours_value(days, hours),
            _runtime_hours_sub(days, hours, "按日均消费推算"))


def _daily_avg_card(report: dict[str, Any], key: str) -> tuple[str, str]:
    """卡片里的日均消费：金额做数值，电量做副标题。"""
    amount = report.get(f"{key}_text")
    if amount is None:
        return "数据不足", "有效读数不足 2 天"
    kwh = report.get(f"{key}_kwh_text")
    return f"{amount} 元/天", (f"{kwh} kWh/天 · 按覆盖天数折算" if kwh else "按覆盖天数折算")


def render_daily_summary(
    report: dict[str, Any],
    *,
    charts: Sequence[Any] | None = None,
) -> tuple[str, str, str]:
    """每日 22:00 汇总。

    ``charts`` 是 :class:`dezhi.charts.ChartImage` 列表（可选）；
    传了就按 CID 内嵌进 HTML，调用方需把同一批图片交给
    :meth:`EmailNotifier.send` 的 ``images`` 参数。

    信息层级：今日电费（Hero）→ 今日三项卡片 → 24 小时对比 → 消费分析 → 趋势图 →
    明细。``report["today"]`` 是 00:00 起的窗口，与「最近 24 小时」是两个口径，
    两者都给：日报 22:00 发出时，今日只覆盖 22 小时，24 小时窗口会带上前一晚。
    """
    room = report.get("room") or {}
    room_name = room.get("name") or "房间"
    code = room.get("room_code") or "-"
    device = room.get("device_id") or "-"
    stamp = _stamp_text(report.get("at"))
    title = "每日用电报告"
    subject = _subject(room_name, title, stamp[5:10] if len(stamp) >= 10 else "")

    usage = report.get("usage") or {}
    prev_usage = report.get("prev_usage") or {}
    today = report.get("today") or {}
    price = report.get("unit_price")
    balance_text = report.get("balance_text") or "-"

    # Hero：优先「今日」，覆盖不足时退回「最近 24 小时」并说明原因
    if today.get("sufficient") and today.get("spend_text") is not None:
        hero_label = "今日累计电费"
        hero_value = today["spend_text"]
        hero_caption = "00:00 至本次统计时间"
    elif usage.get("spend_text") is not None:
        hero_label = "最近 24 小时电费"
        hero_value = usage["spend_text"]
        hero_caption = (
            f"今日数据覆盖不足，展示最近 24 小时"
            + (f"（{usage['kwh_text']} kWh）" if usage.get("kwh_text") else "")
        )
    else:
        hero_label = "今日累计电费"
        hero_value = "-"
        hero_caption = "读数不足，继续采集后自动恢复"

    delta_text = _delta_text(report.get("delta_prev_text"), report.get("delta_prev_pct"))
    delta_tone = _delta_tone(report.get("delta_prev_pct"))
    avg7_text = _daily_avg_text(report, "avg7")
    runtime_text = report.get("runtime_text") or "数据不足"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("统计时间", stamp),
        ("当前余额", f"{balance_text} 元"),
        ("今日累计用电", f"{today['kwh_text']} kWh" if today.get("kwh_text") else "数据不足"),
        ("今日累计电费", f"{today['spend_text']} 元" if today.get("spend_text") else "数据不足"),
        ("最近 24 小时", _usage_text(usage)),
        ("前 24 小时", _usage_text(prev_usage)),
        ("较前 24 小时", delta_text),
        ("近 7 天平均日消费", avg7_text),
        ("预计可用", runtime_text),
        ("电价", f"{price} 元/kWh" if price else "未配置"),
    ]

    caliber = (
        "统计口径：本地读数相邻下降额累加，充值区间会被低估；"
        "「今日」为 00:00 至本次统计时间，覆盖不足时标注数据不足。"
    )

    today_cards = [
        ("今日用电量",
         f"{today['kwh_text']} kWh" if today.get("kwh_text") else "数据不足",
         "00:00 至今"),
        ("今日电费",
         f"{today['spend_text']} 元" if today.get("spend_text") else "数据不足",
         "按电价折算"),
        ("当前电费余额", f"{balance_text} 元", "本次读数"),
    ]
    compare_cards = [
        ("最近 24 小时电费",
         f"{usage['spend_text']} 元" if usage.get("spend_text") else "数据不足",
         f"{usage.get('kwh_text')} kWh" if usage.get("kwh_text") else "无用电量数据"),
        ("前 24 小时电费",
         f"{prev_usage['spend_text']} 元" if prev_usage.get("spend_text") else "数据不足",
         f"{prev_usage.get('kwh_text')} kWh" if prev_usage.get("kwh_text") else "无用电量数据"),
        ("较前 24 小时", delta_text, "环比变化", delta_tone),
    ]
    avg7_value, avg7_sub = _daily_avg_card(report, "avg7")
    runtime_value, runtime_sub = _runtime_card(report)
    analysis_cards = [
        ("近 7 天平均日消费", avg7_value, avg7_sub),
        ("预计剩余可用", runtime_value, runtime_sub),
    ]

    chart_html = _charts_html(charts)

    blocks = [
        ui.brand_header(
            title=title,
            subtitle="今日与最近 24 小时用电分析",
            status="brand",
            badge="每日报告",
            meta=_room_meta(room_name, code, device),
        ),
        ui.hero(
            label=hero_label,
            value=hero_value,
            unit="元",
            status="brand",
            caption=hero_caption,
            sub=f"统计时间 {stamp}",
        ),
        ui.row(ui.stat_grid(today_cards, cols=3), padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.section("最近 24 小时对比", ui.stat_grid(compare_cards, cols=3)),
               padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.section("消费分析", ui.stat_grid(analysis_cards, cols=2)),
               padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.section("近 7 天趋势", chart_html) if chart_html else ""),
        ui.row(ui.section("详细信息", ui.detail_table([
            ("房间", f"{room_name}（{code}）"),
            ("电价", f"{price} 元/kWh" if price else "未配置"),
            ("最近 24 小时读数", f"{int(usage.get('samples') or 0)} 条"),
        ]))),
        ui.row(ui.spacer(18)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp, room=room_name, code=code,
                                            device=device, extra=(caliber,))),
        preheader=f"{room_name} 今日用电 {today.get('kwh_text') or '-'} kWh，"
                  f"花费 {today.get('spend_text') or '-'} 元",
        document=False,
    )
    body = _rows_text(rows) + f"\n\n{caliber}"
    return subject, body, html


# ------------------------------------------------------------------ 周报
def render_weekly_summary(
    report: dict[str, Any],
    *,
    charts: Sequence[Any] | None = None,
) -> tuple[str, str, str]:
    """每周日 22:00 用电周报。``charts`` 语义同 :func:`render_daily_summary`。

    与日报的区别不只是周期更长：周报要给「趋势 + 结论」，所以用 Hero 锚定
    近 7 天电费、用带方向的环比卡片标出涨跌、用文字结论收尾，
    明细表只保留区间与口径，避免把同一批数字重复三遍。
    """
    room = report.get("room") or {}
    period = report.get("period") or {}
    room_name = room.get("name") or "房间"
    code = room.get("room_code") or "-"
    device = room.get("device_id") or "-"
    stamp = _stamp_text(report.get("at"))
    period_text = f"{period.get('start') or '-'} ~ {period.get('end') or '-'}"
    period_short = (
        f"{str(period.get('start'))[5:]} ~ {str(period.get('end'))[5:]}"
        if period.get("start") and period.get("end") else ""
    )
    title = "每周用电分析"
    subject = _subject(room_name, title, period_short)

    usage = report.get("usage") or {}
    prev_usage = report.get("prev_usage") or {}
    price = report.get("unit_price")
    balance_text = report.get("balance_text") or "-"

    delta_text = _delta_text(report.get("delta_text"), report.get("delta_pct"))
    delta_tone = _delta_tone(report.get("delta_pct"))
    daily_avg_text = _daily_avg_text(report, "daily_avg")
    runtime_text = report.get("runtime_text") or "数据不足"

    rows: list[tuple[str, str]] = [
        ("房间", f"{room_name}（{code}）"),
        ("统计区间", period_text),
        ("统计时间", stamp),
        ("近 7 天", _usage_text(usage)),
        ("前 7 天", _usage_text(prev_usage)),
        ("环比", delta_text),
        ("每日平均", daily_avg_text),
        ("当前余额", f"{balance_text} 元"),
        ("预计可用", runtime_text),
        ("电价", f"{price} 元/kWh" if price else "未配置"),
    ]

    caliber = "统计口径：滚动 7 天 vs 前 7 天，数据来自本地读数。"

    total_cards = [
        ("近 7 天累计用电",
         f"{usage['kwh_text']} kWh" if usage.get("kwh_text") else "数据不足",
         f"{int(usage.get('samples') or 0)} 条读数"),
        ("近 7 天累计电费",
         f"{usage['spend_text']} 元" if usage.get("spend_text") else "数据不足",
         "按电价折算"),
        ("当前电费余额", f"{balance_text} 元", "本次读数"),
    ]
    daily_avg_value, daily_avg_sub = _daily_avg_card(report, "daily_avg")
    runtime_value, runtime_sub = _runtime_card(report)
    compare_cards = [
        ("前 7 天电费",
         f"{prev_usage['spend_text']} 元" if prev_usage.get("spend_text") else "数据不足",
         f"{prev_usage.get('kwh_text')} kWh" if prev_usage.get("kwh_text") else "无用电量数据"),
        ("环比变化", delta_text, "较前 7 天", delta_tone),
        ("每日平均", daily_avg_value, daily_avg_sub),
    ]
    analysis_cards = [
        ("预计剩余可用", runtime_value, runtime_sub),
        ("统计区间", period_text, "滚动 7 天"),
    ]

    summary_text = _weekly_narrative(report, usage, prev_usage)
    chart_html = _charts_html(charts)

    hero_value = usage.get("spend_text") or "-"

    blocks = [
        ui.brand_header(
            title=title,
            subtitle="滚动 7 天 vs 前 7 天",
            status="brand",
            badge="每周分析",
            meta=_room_meta(room_name, code, device),
        ),
        ui.hero(
            label="近 7 天累计电费",
            value=hero_value,
            unit="元",
            status="brand",
            caption=f"统计区间 {period_text}",
            sub=f"统计时间 {stamp}",
        ),
        ui.row(ui.stat_grid(total_cards, cols=3), padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.section("与前 7 天对比", ui.stat_grid(compare_cards, cols=3)),
               padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(ui.section("每日趋势", chart_html) if chart_html else ""),
        ui.row(ui.callout("本周用电情况", summary_text, status="brand"),
               padding=f"{ui.GAP}px {ui.PAD_X}px 0"),
        ui.row(ui.section("详细信息", ui.detail_table([
            ("房间", f"{room_name}（{code}）"),
            ("统计区间", period_text),
            ("电价", f"{price} 元/kWh" if price else "未配置"),
            ("近 7 天读数", f"{int(usage.get('samples') or 0)} 条"),
        ]))),
        ui.row(ui.spacer(18)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp, room=room_name, code=code,
                                            device=device, extra=(caliber,))),
        preheader=f"{room_name} 近 7 天电费 {usage.get('spend_text') or '-'} 元，"
                  f"日均 {daily_avg_text}",
        document=False,
    )
    body = _rows_text(rows) + f"\n\n{summary_text}\n\n{caliber}"
    return subject, body, html


def _weekly_narrative(
    report: dict[str, Any],
    usage: dict[str, Any],
    prev_usage: dict[str, Any],
) -> str:
    """周报结论：只陈述数据能支撑的事实，不替用户判断「用电是否异常」。"""
    spend = usage.get("spend_text")
    prev = prev_usage.get("spend_text")
    delta = report.get("delta_text")
    pct = report.get("delta_pct")
    if spend is None:
        return "本周数据覆盖不足，暂不给出趋势结论；读数继续积累后自动恢复。"
    if delta is None or prev is None or pct is None:
        return f"近 7 天累计电费 {spend} 元；缺少完整的前 7 天数据，暂不做环比判断。"
    value = float(pct)
    if value >= 10:
        return (
            f"近 7 天累计电费 {spend} 元，较前 7 天增加 {abs(value):.1f}%。"
            "用电支出有所上升，具体原因请结合实际用电情况判断。"
        )
    if value <= -10:
        return (
            f"近 7 天累计电费 {spend} 元，较前 7 天减少 {abs(value):.1f}%。"
            "用电支出有所下降。"
        )
    return f"近 7 天累计电费 {spend} 元，与前 7 天基本持平（变化 {value:+.1f}%）。"


def _charts_html(charts: Sequence[Any] | None) -> str:
    """把 ChartImage 列表渲染成 HTML 片段；没有图时给出明确的占位说明。"""
    if not charts:
        return ""
    by_cid = {getattr(img, "cid", ""): img for img in charts}
    parts = [
        ui.chart_block("chart_usage" if "chart_usage" in by_cid else None,
                       "每日用电量趋势", "每日用电量趋势图", note="单位：kWh"),
        ui.chart_block("chart_cost" if "chart_cost" in by_cid else None,
                       "每日电费支出", "每日电费支出图", note="单位：元"),
        ui.chart_block("chart_balance" if "chart_balance" in by_cid else None,
                       "余额变化趋势", "余额变化趋势图", note="单位：元"),
    ]
    return "".join(part for part in parts if part)


# ------------------------------------------------------------------ 自检邮件
def render_self_test(
    *,
    sender: str,
    recipients: Sequence[str],
    when: datetime | None = None,
) -> tuple[str, str, str]:
    """邮件通道自检：确认 SMTP 配置正确、收件人是否写对。"""
    stamp = (when or datetime.now().astimezone()).strftime("%Y-%m-%d %H:%M:%S")
    title = "邮件通道自检"
    subject = _subject("", title)

    rows: list[tuple[str, str]] = [
        ("发件账号", sender or "-"),
        ("收件人", ", ".join(recipients) or "-"),
        ("发送时间", stamp),
    ]
    note = "这是一封测试邮件，收到即说明 SMTP 配置正确。"

    blocks = [
        ui.brand_header(
            title=title,
            subtitle="SMTP 通道配置验证",
            status="ok",
            badge="测试通过",
            meta=[],
        ),
        ui.row(ui.notice("邮件通道工作正常，可以正常接收余额告警、日报与周报。", status="ok"),
               padding=f"{ui.PAD_Y}px {ui.PAD_X}px 0"),
        ui.row(ui.section("通道信息", ui.detail_table(rows))),
        ui.row(ui.spacer(18)),
    ]

    html = ui.build_email(
        title=title,
        header="",
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp)),
        preheader="收到即说明 SMTP 配置正确",
        document=False,
    )
    body = _rows_text(rows) + f"\n\n{note}"
    return subject, body, html


# ---------------------------------------------------------------- 四级预警模板
RECOVERY_SPEC = LevelSpec(
    level=0,
    key="recovered",
    name="充值恢复",
    title="电费已充值，余额恢复正常",
    advice="余额已回到安全范围，监控继续运行，无需其他操作。",
    color="#059669",
    background="#ecfdf5",
)


def _esc(value: Any) -> str:
    return html_mod.escape("" if value is None else str(value))


def _money(value: Any, suffix: str = " 元") -> str:
    if value in (None, ""):
        return "暂无数据"
    try:
        return f"{float(value):.2f}{suffix}"
    except (TypeError, ValueError):
        return _esc(value)


def _signed_money(value: Any) -> str:
    if value in (None, ""):
        return "暂无历史数据"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _esc(value)
    if number > 0:
        return f"+{number:.2f} 元（充值/增加）"
    return f"{number:.2f} 元"


def _level_status(spec: LevelSpec) -> str:
    """等级 → 语义状态色。等级越高越红，恢复用绿色。"""
    if not spec.level:
        return "ok"
    return {1: "warn", 2: "alert", 3: "danger", 4: "critical"}.get(spec.level, "warn")


def _level_theme(decision) -> tuple[LevelSpec, str, str]:
    """返回 (等级定义, 主色, 浅底)。恢复通知用绿色主题。"""
    if getattr(decision, "kind", "") == KIND_RECOVERED or getattr(decision, "level", None) == 0:
        return RECOVERY_SPEC, RECOVERY_SPEC.color, RECOVERY_SPEC.background
    spec = getattr(decision, "spec", None)
    if spec is None:
        from .levels import LEVEL_BY_NUMBER
        spec = LEVEL_BY_NUMBER.get(int(getattr(decision, "level", 1) or 1), RECOVERY_SPEC)
    return spec, spec.color, spec.background


def _digest_text(reading, digest: dict[str, Any], spec: LevelSpec, decision) -> list[str]:
    """纯文本正文：图看不了也能拿到全部数字。"""
    change = digest.get("change") or {}
    today = digest.get("today") or {}
    avg = digest.get("avg") or {}
    usage = digest.get("usage") or {}
    runtime = digest.get("runtime") or {}
    room = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    amount = _money(reading.amount)
    threshold = digest.get("threshold")

    lines = [
        f"{BRAND_MARK}{room}（{code}）{spec.title}",
        "",
        f"当前余额：{amount}",
    ]
    if threshold is not None:
        lines.append(f"预警等级：{spec.level} 级 · {spec.name}（阈值 {_money(threshold)}）")
    else:
        lines.append(f"通知类型：{spec.name}")
    lines.append(f"电表编号：{digest.get('device_no') or '-'}")
    lines.append(f"预计可用：{runtime.get('text') or '暂无数据'}")
    lines.append(f"估算依据：{runtime.get('basis') or '-'}")
    lines.append("")

    if change.get("status") == "ok":
        lines.append(f"上一次余额：{_money(change.get('previous'))}")
        lines.append(f"本次余额变化：{_signed_money(change.get('delta'))}")
    else:
        lines.append("上一次余额：暂无历史数据")
        lines.append("本次余额变化：暂无历史数据")
    lines.append("")

    if today:
        kwh = today.get("kwh")
        lines.append(f"今日累计用电：{kwh} kWh" if kwh else "今日累计用电：数据不足")
        lines.append(f"今日累计电费：{_money(today.get('spend'))}")
    else:
        lines.append("今日累计用电：暂无数据")
        lines.append("今日累计电费：暂无数据")
    window = float(digest.get("window_minutes") or 60)
    lines.append(f"最近 {window:.0f} 分钟：{usage.get('spend_text') or '数据不足'} 元"
                 + (f" / {usage.get('kwh_text')} kWh" if usage.get("kwh_text") else ""))
    lines.append("")

    if avg.get("value_text"):
        # 优先用 basis 说明口径：覆盖不足时 avg 来自「余额净额斜率」备用口径，
        # 这时写「0 天有效数据」会和前面的数字自相矛盾。
        note = avg.get("basis") or f"{avg.get('valid_days', 0)} 天有效数据"
        lines.append(f"近 7 天平均日消费：{avg['value_text']} 元（{note}）")
        if avg.get("kwh_text"):
            lines.append(f"近 7 天日均用电：{avg['kwh_text']} kWh")
    else:
        lines.append(f"近 7 天平均日消费：数据不足（有效 {avg.get('valid_days', 0)} 天）")
    lines.append("")

    if digest.get("stale"):
        lines.append(f"⚠ 数据提示：{digest.get('stale_reason')}")
        lines.append("")
    if digest.get("chart_error"):
        lines.append(f"图表未生成：{digest['chart_error']}")
        lines.append("")

    lines.append(f"提醒：{spec.advice}")
    lines.append("")
    stamp = digest.get("updated_at")
    lines.append(f"数据更新时间：{stamp:%Y-%m-%d %H:%M:%S}" if stamp else "数据更新时间：-")
    lines.append("本邮件由德智用电余额监控自动发送，请勿直接回复。")
    return lines


def render_level_alert(
    reading,
    cfg: dict[str, Any],
    decision,
    digest: dict[str, Any],
) -> tuple[str, str, str, list[tuple[str, bytes]]]:
    """四级预警 / 恢复通知：卡片式 HTML + CID 图表 + 纯文本兜底。

    返回 ``(subject, body, html, images)``，``images`` 直接传给
    :meth:`EmailNotifier.send`。
    """
    spec, color, background = _level_theme(decision)
    status = _level_status(spec)
    room = (reading.room.name if reading.room else "") or "房间"
    code = (reading.room.room_code if reading.room else "") or "-"
    device = digest.get("device_no") or "-"
    amount = _money(reading.amount)
    threshold = digest.get("threshold")
    change = digest.get("change") or {}
    today = digest.get("today") or {}
    avg = digest.get("avg") or {}
    usage = digest.get("usage") or {}
    runtime = digest.get("runtime") or {}
    window = float(digest.get("window_minutes") or 60)
    stamp = digest.get("updated_at")
    stamp_text = f"{stamp:%Y-%m-%d %H:%M:%S}" if stamp else "-"

    if spec.level:
        subject = _subject(room, spec.title, f"余额 {amount}")
    else:
        subject = _subject(room, "电费已充值", f"余额 {amount}")

    header = ui.brand_header(
        title=spec.title,
        subtitle=f"房间 {room} · 电表 {device}",
        status=status,
        badge=f"{spec.level} 级 · {spec.name}" if spec.level else spec.name,
        meta=[f"编码 {code}"],
    )

    # ---- 核心余额
    hero_block = ui.hero(
        label="当前电费余额",
        value=amount.replace(" 元", ""),
        unit="元",
        status=status,
        caption=f"预警阈值 {_money(threshold)}" if threshold is not None else "",
        sub=f"数据更新于 {stamp_text}",
    )

    threshold_text = _money(threshold) if threshold is not None else "-"
    # 卡片里塞「约 26.3 小时（1.1 天）」会挤成两行；数值只留小时，天数放副标题
    runtime_hours = runtime.get("hours")
    runtime_days = runtime.get("days")
    if runtime_hours is None:
        runtime_card_value = "暂无数据"
        runtime_card_sub = runtime.get("basis") or "数据不足，继续采集后自动恢复"
    else:
        runtime_card_value = f"{float(runtime_hours):.1f} 小时"
        if runtime_days is not None and float(runtime_days) >= 1.0:
            runtime_card_sub = f"约 {float(runtime_days):.1f} 天 · 按日均消费推算"
        else:
            runtime_card_sub = "不足 1 天 · 按日均消费推算"
    # 顶部只放两张卡：375px 手机宽度下三列会把「26.3 小时」断成「26.3 小 / 时」。
    # 今日花费在「今日用电情况」里已经有完整口径，不需要在这里再重复一次。
    top_cards = ui.stat_grid([
        ("当前预警阈值", threshold_text, spec.name if spec.level else "已恢复正常"),
        ("预计剩余可用", runtime_card_value, runtime_card_sub),
    ], cols=2)

    # ---- 余额变化
    if change.get("status") == "ok":
        previous_at = _short_stamp(change.get("previous_at"))
        try:
            delta_number = float(change.get("delta"))
            delta_value = f"{delta_number:+.2f} 元"
        except (TypeError, ValueError):
            delta_value = "暂无数据"
        change_items = [
            ("上一次余额", _money(change.get("previous")), previous_at),
            ("当前余额", _money(change.get("current")), "本次读数"),
            ("余额变化", delta_value,
             "充值" if change.get("recharged") else "电费消耗"),
        ]
    else:
        change_items = [
            ("上一次余额", "暂无历史数据", "首次采集或历史已清理"),
            ("当前余额", _money(reading.amount), "本次读数"),
            ("本次余额变化", "暂无历史数据", "需要至少两条有效读数"),
        ]

    # ---- 今日用电
    # 窗口按实测采样间隔自适应（60 分钟轮询 → 125 分钟窗口），固定 60 分钟窗口内
    # 只有 1 条读数、根本算不出用量。标签写明是「最近一个采样窗口」，避免被读成
    # 精确的整 60 分钟口径。
    window_note = (
        f"按实测轮询间隔自适应（{window:.0f} 分钟）"
        if abs(window - 60.0) >= 1.0 else "最近 60 分钟"
    )
    today_items = [
        ("今日累计用电", f"{today.get('kwh')} kWh" if today.get("kwh") else "数据不足",
         "00:00 至今" if today.get("sufficient") else "采集覆盖不足"),
        ("今日累计电费", _money(today.get("spend")), "按电价折算"),
        (f"最近 {window:.0f} 分钟用电", f"{usage.get('kwh_text')} kWh"
         if usage.get("kwh_text") else "数据不足",
         f"{int(usage.get('samples') or 0)} 条读数"),
        (f"最近 {window:.0f} 分钟电费", f"{usage.get('spend_text')} 元"
         if usage.get("spend_text") else "数据不足", window_note),
    ]

    # ---- 图表
    chart_html = ""
    if digest.get("charts"):
        chart_html = _charts_html(digest["charts"])
    elif digest.get("chart_error"):
        chart_html = ui.empty_data_box(
            "本次图表未能生成，以上文字数据仍然有效。",
            detail=f"原因：{digest.get('chart_error')}",
        )

    # ---- 消费分析
    avg_text = (f"{avg.get('value_text')} 元/天" if avg.get("value_text")
                else "数据不足")
    avg_sub = (
        f"基于 {avg.get('valid_days')} 天有效数据"
        if avg.get("value_text") else f"有效数据 {avg.get('valid_days', 0)} 天，继续采集后自动恢复"
    )
    analysis_cards = ui.stat_grid([
        ("近 7 天平均日消费", avg_text, avg_sub),
        ("近 7 天日均用电",
         f"{avg.get('kwh_text')} kWh/天" if avg.get("kwh_text") else "数据不足",
         "按电价折算"),
    ], cols=2)
    analysis_note = (
        "折算依据：余额 ÷ 日均消费。预计时间基于历史日均消费线性推算，"
        "实际可用时间会随用电量变化；数据覆盖不足或采集中断时不做预测。"
    )

    # ---- 提示条
    advice_block = ui.row(
        ui.callout(spec.name, spec.advice, status=status),
        padding=f"{ui.GAP}px {ui.PAD_X}px 0",
    )
    stale_block = ""
    if digest.get("stale"):
        stale_block = ui.row(
            ui.notice(
                f"{digest.get('stale_reason')}，本次不提供可用时长预测。",
                status="warn", label="数据提示",
            ),
            padding=f"{ui.GAP}px {ui.PAD_X}px 0",
        )

    blocks = [
        hero_block,
        ui.row(top_cards, padding=f"0 {ui.PAD_X - 6}px"),
        ui.row(
            ui.section("余额变化", ui.stat_grid(change_items, cols=3))
            + ui.section("今日用电情况", ui.stat_grid(today_items, cols=2))
            + (ui.section("历史用电趋势", chart_html) if chart_html else "")
            + ui.section("消费分析", analysis_cards, note=analysis_note),
            padding=f"0 {ui.PAD_X - 6}px",
        ),
        stale_block,
        advice_block,
        ui.row(ui.spacer(20)),
    ]

    html = ui.build_email(
        title=spec.title,
        header=header,
        blocks=blocks,
        footer_html=ui.footer(_footer_lines(stamp=stamp_text, room=room, code=code,
                                            device=device)),
        preheader=f"{room} 当前余额 {amount}，{spec.name}",
        document=True,
    )

    body = "\n".join(_digest_text(reading, digest, spec, decision))
    images = [img.as_tuple() for img in digest.get("charts") or []]
    return subject, body, html, images
