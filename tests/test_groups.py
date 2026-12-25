"""邮件分组：admin 收全部，member 不收早晚报，默认也收周报/月报。"""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from dezhi.config import DEFAULTS
from dezhi.errors import ConfigError
from dezhi.groups import (
    EVENT_ALERT,
    EVENT_DAILY,
    EVENT_MORNING,
    EVENT_MONTHLY,
    EVENT_WEEKLY,
    GROUP_ADMIN,
    GROUP_MEMBER,
    load_registry,
)
from dezhi.notify import EmailNotifier

ADMIN = "boss@example.invalid"
MEMBER = "reader@example.invalid"


def make_cfg(tmp_path, *, admin=(ADMIN,), member=(MEMBER,), events=("weekly", "monthly")):
    cfg = deepcopy(DEFAULTS)
    email = cfg["notify"]["email"]
    email.update(
        enabled=True,
        username="from@example.invalid",
        auth_code="unused",
        recipients=[],
        retry_delay_seconds=0,
        max_retries=0,
        groups_file=str(tmp_path / "mail_groups.json"),
    )
    email["groups"] = {
        GROUP_ADMIN: {"recipients": list(admin)},
        GROUP_MEMBER: {"recipients": list(member), "events": list(events)},
    }
    return cfg


def test_admin_receives_every_category(tmp_path):
    registry = load_registry(make_cfg(tmp_path))
    for event in (EVENT_ALERT, EVENT_MORNING, EVENT_DAILY, EVENT_WEEKLY, EVENT_MONTHLY):
        assert ADMIN in registry.recipients_for(event)


def test_member_receives_weekly_and_monthly_reports(tmp_path):
    registry = load_registry(make_cfg(tmp_path))
    assert registry.recipients_for(EVENT_WEEKLY) == [ADMIN, MEMBER]
    assert registry.recipients_for(EVENT_MONTHLY) == [ADMIN, MEMBER]
    assert registry.recipients_for(EVENT_DAILY) == [ADMIN]
    assert registry.recipients_for(EVENT_MORNING) == [ADMIN]
    assert registry.recipients_for(EVENT_ALERT) == [ADMIN]


def test_member_events_are_configurable(tmp_path):
    registry = load_registry(make_cfg(tmp_path, events=["weekly"]))
    assert registry.recipients_for(EVENT_WEEKLY) == [ADMIN, MEMBER]
    assert registry.recipients_for(EVENT_MONTHLY) == [ADMIN]


def test_legacy_recipients_all_become_admin(tmp_path):
    cfg = deepcopy(DEFAULTS)
    email = cfg["notify"]["email"]
    email.update(recipients=["a@example.invalid", "b@example.invalid"],
                 groups_file=str(tmp_path / "mail_groups.json"))
    email.pop("groups", None)
    # 遗留分配文件不应影响未启用分组的旧部署。
    (tmp_path / "mail_groups.json").write_text(
        json.dumps({"version": 1, "groups": {"member": ["stale@example.invalid"]}}),
        encoding="utf-8",
    )

    registry = load_registry(cfg)
    assert registry.recipients_for(EVENT_ALERT) == ["a@example.invalid", "b@example.invalid"]
    assert registry.recipients_for(EVENT_WEEKLY) == ["a@example.invalid", "b@example.invalid"]


def test_assign_persists_and_moves_between_groups(tmp_path):
    cfg = make_cfg(tmp_path)
    registry = load_registry(cfg)
    assert registry.group_of(ADMIN) == GROUP_ADMIN

    previous = registry.assign(MEMBER, GROUP_ADMIN)
    assert previous == GROUP_MEMBER
    saved = registry.save()
    assert saved.exists()

    reloaded = load_registry(cfg)
    assert reloaded.group_of(MEMBER) == GROUP_ADMIN
    assert reloaded.recipients_for(EVENT_ALERT) == [ADMIN, MEMBER]
    assert reloaded.recipients_for(EVENT_WEEKLY) == [ADMIN, MEMBER]

    data = json.loads(saved.read_text(encoding="utf-8"))
    assert MEMBER in data["groups"][GROUP_ADMIN]
    assert MEMBER not in data["groups"][GROUP_MEMBER]


def test_unassign_falls_back_to_configured_group(tmp_path):
    cfg = make_cfg(tmp_path)
    registry = load_registry(cfg)
    registry.assign(MEMBER, GROUP_ADMIN)
    registry.save()

    registry = load_registry(cfg)
    assert registry.unassign(MEMBER) is True
    registry.save()

    registry = load_registry(cfg)
    assert registry.group_of(MEMBER) == GROUP_MEMBER
    assert registry.recipients_for(EVENT_ALERT) == [ADMIN]


def test_assigned_address_outside_config_is_delivered(tmp_path):
    cfg = make_cfg(tmp_path)
    registry = load_registry(cfg)
    registry.assign("new@example.invalid", GROUP_MEMBER)
    registry.save()

    reloaded = load_registry(cfg)
    assert reloaded.recipients_for(EVENT_WEEKLY) == [ADMIN, MEMBER, "new@example.invalid"]
    assert reloaded.recipients_for(EVENT_ALERT) == [ADMIN]


def test_invalid_group_and_address_are_rejected(tmp_path):
    registry = load_registry(make_cfg(tmp_path))
    with pytest.raises(ConfigError):
        registry.assign("no-at-sign", GROUP_MEMBER)
    with pytest.raises(ConfigError):
        registry.assign(MEMBER, "vip")
    with pytest.raises(ConfigError):
        registry.recipients_for("unknown")


def test_notifier_category_selects_recipients(tmp_path):
    cfg = make_cfg(tmp_path)
    alert = EmailNotifier(cfg)
    weekly = EmailNotifier(cfg, category=EVENT_WEEKLY)
    everyone = EmailNotifier(cfg, category=None)

    assert alert.recipients == [ADMIN]
    assert weekly.recipients == [ADMIN, MEMBER]
    assert everyone.recipients == [ADMIN, MEMBER]

    assert MEMBER not in alert.build_message("s", "b")["To"]
    assert MEMBER in weekly.build_message("s", "b")["To"]


def test_send_uses_category_recipients(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    notifier = EmailNotifier(cfg, category=EVENT_WEEKLY)
    captured = {}

    def fake_send_once(message):
        captured["to"] = message["To"]
        return {}

    monkeypatch.setattr(notifier, "_send_once", fake_send_once)
    receipt = notifier.send("周报", "正文")

    assert receipt.state == "accepted"
    assert captured["to"] == f"{ADMIN}, {MEMBER}"


def test_member_only_config_ready_for_weekly_but_not_alert(tmp_path):
    cfg = make_cfg(tmp_path, admin=())
    alert = EmailNotifier(cfg)
    weekly = EmailNotifier(cfg, category=EVENT_WEEKLY)

    assert alert.readiness()[0] is False
    assert "管理员" in alert.readiness()[1]
    assert weekly.readiness() == (True, "ok")


def test_env_recipients_override_config_groups(tmp_path, monkeypatch):
    from dezhi.config import load_config

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "notify:\n  email:\n    groups:\n      admin:\n        recipients: ['old@example.invalid']\n"
        "      member:\n        recipients: ['oldm@example.invalid']\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DEZHI_ENV_FILE", str(tmp_path / "absent"))
    monkeypatch.setenv("DEZHI_MAIL_TO", "boss@example.invalid,ops@example.invalid")
    monkeypatch.setenv("DEZHI_MAIL_TO_MEMBER", "reader@example.invalid")

    cfg = load_config(config_path)
    registry = load_registry(cfg)
    assert registry.recipients_for(EVENT_ALERT) == ["boss@example.invalid", "ops@example.invalid"]
    assert registry.recipients_for(EVENT_WEEKLY) == [
        "boss@example.invalid", "ops@example.invalid", "reader@example.invalid",
    ]
