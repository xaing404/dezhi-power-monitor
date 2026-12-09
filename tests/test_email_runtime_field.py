"""回归：3 元提醒邮件「预计可用」整行消失。

线上现场（2026-12-09 14:48，房间 YOUR_ROOM_CODE，余额 1.79 元）：

    房间：YOUR_ROOM_NAME（YOUR_ROOM_CODE）
    当前余额：1.79 元
    触发阈值：3.00 元
    最近 65 分钟：0.09 元 / 0.16 kWh
    时间：2026-12-09 14:48:28          ← 「预计可用」整行不见了

三条链路同时失效才导致字段消失，测试按链路拆开：

    D1  旧口径（近 7 天日均）要求 75% 覆盖 = 126h，部署仅 24.1h → avg7=None
    D2  ``stats.runtime.mode`` 默认 shadow，新算法算出 P50 但不允许上屏
    D3  ``render_repeat`` 两个分支都不命中 → 整行不追加，且没有任何提示
    D4  ``cli.deliver_email`` 调 ``render_repeat`` 时没把兜底 days_left/hours_left 传进去
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from dezhi.models import BalanceReading, Room
from dezhi.notify import render_alert, render_repeat
from dezhi.store import ReadingStore
from dezhi.summary import repeat_context

CODE = "YOUR_ROOM_CODE"
LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 9, 14, 48, 28, tzinfo=LOCAL)
CFG = {"alert": {"threshold": 10.0, "mail_threshold": 5.0,
                 "repeat": {"threshold": 3.0, "interval_minutes": 30}}}
SHADOW_EST = {
    "mode": "shadow", "hours_p50": 26.27, "days_p50": 1.1, "hours_cons": 14.93,
    "method": "recent", "confidence": "low", "truncated": False,
}


def _reading(amount: str = "1.79") -> BalanceReading:
    return BalanceReading(
        amount=Decimal(amount),
        unit="CNY",
        room=Room(room_code=CODE, name="YOUR_ROOM_NAME"),
        fetched_at=NOW,
    )


def _save(store: ReadingStore, amount: str, when: datetime) -> None:
    store.save(BalanceReading(
        amount=Decimal(amount),
        unit="CNY",
        room=Room(room_code=CODE, name="YOUR_ROOM_NAME"),
        fetched_at=when,
    ))


# ---------------------------------------------------------------- D2 / D3
def test_shadow_backup_fills_missing_runtime_row():
    """旧口径为 None 时，shadow 算出的 P50 必须补位并标注「备用估算」。"""
    _subject, body, html = render_repeat(
        _reading(), CFG,
        usage={"spend_text": "0.09", "kwh_text": "0.16", "samples": 3,
               "coverage_hours": 0.9, "window_hours": 1.08, "window_minutes": 65.0,
               "sufficient": True},
        days_left=None, hours_left=None, runtime=SHADOW_EST,
    )
    assert "预计可用：约 26.3 小时（1.1 天），保守 14.9 小时" in body
    assert "估算依据：recent / 置信度 low" in body
    assert "备用估算" in body
    assert "预计可用" in html


def test_shadow_keeps_old_display_when_old_caliber_works():
    """shadow 的本意不变：旧口径有值时仍按旧格式展示，不被新口径顶掉。"""
    _subject, body, _html = render_repeat(
        _reading(), CFG, days_left=0.4, hours_left=9.6, runtime=SHADOW_EST,
    )
    assert "预计可用：9.6 小时（0.4 天）" in body
    assert "26.3 小时" not in body
    assert "估算依据" not in body


# --------------------------------------------------------------------- D3
def test_missing_runtime_row_writes_reason_instead_of_disappearing():
    """两条链路都算不出数时，行必须在，并写清覆盖差多少。"""
    _subject, body, _html = render_repeat(
        _reading(), CFG,
        usage={"spend_text": "0.09", "samples": 3, "coverage_hours": 0.9,
               "window_hours": 1.08, "window_minutes": 65.0, "sufficient": True},
        days_left=None, hours_left=None, runtime=None,
        avg_window={"window_days": 7, "coverage_hours": 24.1,
                    "required_hours": 126.0, "samples": 33, "sufficient": False},
    )
    assert "预计可用：数据不足（近 7 天仅覆盖 1.0 天，需 ≥5.2 天" in body
    assert "读数继续积累后自动恢复" in body


def test_critical_alert_also_marks_missing_runtime():
    """5 元告警邮件同一类缺陷：算不出就写「数据不足」，不能整行消失。"""
    _subject, body, _html = render_alert(
        _reading("4.20"), CFG, level="critical", days_left=None, hours_left=None,
    )
    assert "预计可用：数据不足" in body


# --------------------------------------------------------------------- D1
def test_cold_start_repeat_email_keeps_runtime_row(tmp_path):
    """端到端复现线上：24 小时数据 + 默认 shadow，邮件仍要有「预计可用」。"""
    store = ReadingStore(tmp_path / "cold.db")
    # 33 条读数，30 分钟一条，24 小时从 6.29 元降到 1.79 元（与线上同构）
    _save(store, "6.29", NOW - timedelta(hours=24, minutes=6))
    for i in range(1, 33):
        when = NOW - timedelta(minutes=30 * (32 - i))
        _save(store, f"{1.79 + (6.29 - 1.79) * (32 - i) / 32:.2f}", when)
    _save(store, "1.79", NOW)

    reading = _reading()
    context = repeat_context(store, reading, cfg=CFG)   # 无 stats.runtime → shadow

    assert context["avg7"]["avg7"] is None               # D1：7 天覆盖不足
    assert context["days_left"] is None and context["hours_left"] is None
    assert context["runtime"]["mode"] == "shadow"
    assert context["runtime"]["hours_p50"] is not None   # 新算法仍算得出
    assert context["avg_window"]["sufficient"] is False
    assert context["avg_window"]["required_hours"] == pytest.approx(126.0, abs=0.1)

    _subject, body, _html = render_repeat(reading, CFG, **context)
    assert "预计可用" in body
    assert "数据不足" not in body
    assert "小时" in body


# --------------------------------------------------------------------- D4
def test_deliver_email_passes_fallback_into_repeat_template():
    """cli 层：context 缺 days_left/hours_left 时，兜底值必须真的进模板。"""
    from cli import deliver_email
    from dezhi.notify import EmailNotifier

    sent: dict[str, str] = {}

    class _Notifier(EmailNotifier):
        def __init__(self):
            super().__init__({"notify": {"email": {
                "enabled": True, "username": "a@qq.com", "auth_code": "x",
                "recipients": ["b@qq.com"],
            }}})

        def send(self, subject, body, html=None):
            sent.update(subject=subject, body=body)

    from dezhi.alert import AlertDecision

    decision = AlertDecision(status="sent", reason="repeat_low", amount=Decimal("1.79"),
                             threshold=3.0, room_code=CODE, room_name="YOUR_ROOM_NAME",
                             at=NOW, kind="balance_repeat", email=True)
    deliver_email(
        CFG, decision, _Notifier(), _reading(),
        days_left=0.4, hours_left=9.6,
        context={"usage": {"spend_text": "0.09", "samples": 3, "coverage_hours": 0.9,
                           "window_hours": 1.08, "window_minutes": 65.0,
                           "sufficient": True},
                 "days_left": None, "hours_left": None, "runtime": None},
    )
    assert "预计可用：9.6 小时（0.4 天）" in sent["body"]
