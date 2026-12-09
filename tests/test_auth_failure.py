"""Token 失效提醒：渲染、节流去重与恢复后重置。"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

from cli import AUTH_FAILURE_KEY, clear_auth_failure_flag, notify_auth_failure
from dezhi.config import DEFAULTS
from dezhi.errors import AuthError
from dezhi.notify import render_auth_failure
from dezhi.store import ReadingStore


class FakeNotifier:
    def __init__(self, ready: bool = True, why: str = "ok"):
        self.ready = ready
        self.why = why
        self.sent: list[tuple[str, str, str | None]] = []

    def readiness(self) -> tuple[bool, str]:
        return self.ready, self.why

    def send(self, subject: str, body: str, html: str | None = None) -> None:
        self.sent.append((subject, body, html))


class FakeService:
    def __init__(self, store: ReadingStore):
        self.store = store


def make_cfg(**auth_failure) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["alert"]["auth_failure"] = {
        "enabled": True,
        "min_interval_hours": 6,
        **auth_failure,
    }
    cfg["alert"]["webhook"] = ""
    cfg["room"]["name"] = "1-101"
    cfg["room"]["code"] = "TEST000000001"
    return cfg


def at(hour: int = 12) -> datetime:
    return datetime(2026, 12, 7, hour, tzinfo=timezone(timedelta(hours=8)))


def auth_error() -> AuthError:
    return AuthError(103, "请先登录", path="api/applet/user/bill/overview")


def test_render_auth_failure_has_actionable_fields():
    subject, body, html = render_auth_failure(auth_error(), make_cfg(), when=at())
    assert "Token" in subject and "监控暂停" in subject
    for token in ("TEST000000001", "[103] 请先登录", "2026-12-07 12:00:00",
                  "pc_capture.py", "DEZHI_TOKEN"):
        assert token in body, f"邮件正文缺少 {token}"
    assert "余额告警、日报、周报都不会触发" in body
    assert "Token" in html


def test_notify_sends_every_time(tmp_path):
    """已取消 6 小时节流：每次 token 失效都立即发一封。"""
    svc = FakeService(ReadingStore(tmp_path / "readings.db"))
    notifier = FakeNotifier()
    cfg = make_cfg()

    first = notify_auth_failure(svc, cfg, notifier, auth_error(), now=at(12))
    assert first.startswith("已发送 Token 失效提醒"), first
    assert len(notifier.sent) == 1
    assert svc.store.meta_get(AUTH_FAILURE_KEY) is not None

    second = notify_auth_failure(
        svc, cfg, notifier, auth_error(), now=at(12) + timedelta(hours=1)
    )
    assert second.startswith("已发送"), second
    assert len(notifier.sent) == 2, "1 小时后仍应再次发送"

    third = notify_auth_failure(
        svc, cfg, notifier, auth_error(), now=at(12) + timedelta(hours=7)
    )
    assert third.startswith("已发送"), third
    assert len(notifier.sent) == 3


def test_legacy_min_interval_key_is_ignored(tmp_path):
    """配置里残留 min_interval_hours 也会被忽略，不再拦截发送。"""
    svc = FakeService(ReadingStore(tmp_path / "readings.db"))
    notifier = FakeNotifier()
    cfg = make_cfg(min_interval_hours=999)

    notify_auth_failure(svc, cfg, notifier, auth_error(), now=at(12))
    again = notify_auth_failure(
        svc, cfg, notifier, auth_error(), now=at(12) + timedelta(minutes=1)
    )
    assert again.startswith("已发送"), again
    assert len(notifier.sent) == 2


def test_clear_flag_allows_immediate_reminder(tmp_path):
    svc = FakeService(ReadingStore(tmp_path / "readings.db"))
    notifier = FakeNotifier()
    cfg = make_cfg()

    notify_auth_failure(svc, cfg, notifier, auth_error(), now=at(12))
    clear_auth_failure_flag(svc.store)
    assert svc.store.meta_get(AUTH_FAILURE_KEY) is None

    again = notify_auth_failure(
        svc, cfg, notifier, auth_error(), now=at(12) + timedelta(minutes=30)
    )
    assert again.startswith("已发送"), again
    assert len(notifier.sent) == 2


def test_reminder_disabled_or_not_ready(tmp_path):
    svc = FakeService(ReadingStore(tmp_path / "readings.db"))
    disabled = make_cfg(enabled=False)
    notifier = FakeNotifier()
    message = notify_auth_failure(svc, disabled, notifier, auth_error(), now=at(12))
    assert "已关闭" in message
    assert not notifier.sent
    assert svc.store.meta_get(AUTH_FAILURE_KEY) is None

    cfg = make_cfg()
    message = notify_auth_failure(
        svc, cfg, FakeNotifier(ready=False, why="缺少收件人"),
        auth_error(), now=at(12),
    )
    assert "未发送" in message and "缺少收件人" in message
    assert svc.store.meta_get(AUTH_FAILURE_KEY) is None
