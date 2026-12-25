"""模拟传输层和持久化故障。所有发送器均为测试替身。"""

from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock
import smtplib
import sqlite3

import pytest

import cli
from dezhi import levels, summary
from dezhi.alert import AlertPolicy
from dezhi.errors import NotifyError, DeliveryUnknown
from dezhi.notify import Delivery, EmailNotifier
from dezhi.store import ReadingStore


def mail():
    return SimpleNamespace(enabled=True, readiness=Mock(return_value=(True, "ok")),
                           mask=lambda: "test", send=Mock(return_value=Delivery("accepted")))


def test_accepted_data_survives_bad_quit(review_cfg, monkeypatch):
    server = MagicMock()
    server.send_message.return_value = {}
    server.__exit__.side_effect = smtplib.SMTPResponseException(500, b"private")
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=server))
    receipt = EmailNotifier(review_cfg).send("sample", "text")
    assert receipt.state == "accepted"
    assert server.send_message.call_count == 1


def test_unknown_submission_never_replayed(review_cfg, monkeypatch):
    server = MagicMock()
    server.send_message.side_effect = smtplib.SMTPServerDisconnected("private")
    monkeypatch.setattr(smtplib, "SMTP_SSL", Mock(return_value=server))
    with pytest.raises(DeliveryUnknown):
        EmailNotifier(review_cfg).send("sample", "text")
    assert server.send_message.call_count == 1


def test_partial_retries_only_temporary_recipient(review_cfg, caplog):
    targets = ["one@example.invalid", "two@example.invalid", "three@example.invalid"]
    review_cfg["notify"]["email"]["recipients"] = targets
    transport = EmailNotifier(review_cfg)
    calls = []

    def submit(message):
        calls.append((str(message["To"]), message["Message-ID"]))
        if len(calls) == 1:
            return {targets[1]: (450, b"SECRET"), targets[2]: (550, b"SECRET")}
        return {}

    transport._send_once = submit
    result = transport.send("sample", "text")
    assert result.state == "partial" and "#3=550" in result.result
    assert calls == [(", ".join(targets), calls[0][1]), (targets[1], calls[0][1])]
    assert all(s not in result.result + caplog.text for s in targets + ["SECRET"])


def test_all_refused_permanent_is_not_retried(review_cfg):
    transport = EmailNotifier(review_cfg)
    address = transport.recipients[0]
    transport._send_once = Mock(side_effect=smtplib.SMTPRecipientsRefused(
        {address: (550, b"SECRET")}))
    with pytest.raises(NotifyError) as err:
        transport.send("sample", "text")
    assert "550" in str(err.value) and address not in str(err.value) and "SECRET" not in str(err.value)
    assert transport._send_once.call_count == 1


@pytest.mark.parametrize("code,body,kind,expected", [
    (400, {}, "generic", "failed"), (301, {}, "wecom", "failed"),
    (200, {"errcode": 1}, "wecom", "failed"), (200, {}, "dingtalk", "failed"),
    (200, {"errcode": 0}, "wecom", "accepted"), (200, {"code": 0}, "serverchan", "accepted"),
])
def test_webhook_receipts_and_logs(review_cfg, code, body, kind, expected, monkeypatch, caplog):
    review_cfg["alert"].update(webhook="https://example.invalid/SECRET", webhook_kind=kind)
    response = SimpleNamespace(status_code=code, json=lambda: body)
    post = Mock(return_value=response)
    monkeypatch.setattr(cli.requests, "post", post)
    assert cli.push(review_cfg, "fixture").state == expected
    post.side_effect = cli.requests.ConnectionError("SECRET")
    assert cli.push(review_cfg, "fixture").state == "unknown"
    assert "SECRET" not in caplog.text


def test_build_lease_expiry_cannot_release_or_replay_unknown(ledger, instant):
    key, value = summary._dedup_value("daily", instant)
    first = ledger.start_summary(key, value, instant)
    later = instant + timedelta(minutes=15)
    other = ReadingStore(ledger.path)
    assert other.start_summary(key, value, later - timedelta(seconds=1)) is None
    second = other.start_summary(key, value, later)
    assert second[1] != first[1] and second[2] == first[2]
    assert not ledger.advance_summary(first, "submitting", later)
    assert not ledger.advance_summary(first, "build_failed", later)
    assert other.advance_summary(second, "submitting", later)
    assert not summary.release_summary("daily", ledger, later)
    assert ledger.start_summary(key, value, later + timedelta(hours=1)) is None
    with ledger._conn() as conn:
        assert conn.execute("SELECT stage FROM summary_delivery").fetchone()[0] == "unknown"


@pytest.mark.parametrize("state,calls,final", [("unknown", 1, "unknown"), ("partial", 1, "partial"),
                                               ("failed", 2, "accepted"), ("accepted", 1, "accepted")])
def test_summary_delivery_restart(review_cfg, ledger, sample, state, calls, final, monkeypatch):
    sender = mail()
    svc = SimpleNamespace(store=ledger, notifier=sender,
                          notifier_for=lambda kind: sender)
    ledger.save(sample(8))
    monkeypatch.setattr(cli, "_summary_charts", lambda *_: ([], None))
    value = {"failed": NotifyError("SECRET"), "unknown": DeliveryUnknown("SECRET")}.get(state, Delivery(state))
    sender.send.side_effect = [value, Delivery("accepted")]
    for minute in (0, 30, 60):
        svc.store = ReadingStore(ledger.path)
        cli._maybe_summaries(svc, review_cfg, sample(8, seconds=minute * 60))
    assert sender.send.call_count == calls
    with ledger._conn() as conn:
        row = conn.execute("SELECT stage,result FROM summary_delivery").fetchone()
        assert row["stage"] == final and "SECRET" not in row["result"]


def test_failed_recovery_only_retries_missing_channel(review_cfg, ledger, sample, monkeypatch):
    review_cfg["alert"]["levels"]["enabled"] = True
    sender = mail()
    sender.send.side_effect = [Delivery("accepted"), NotifyError("SECRET"), Delivery("accepted")]
    hook = Mock(return_value=Delivery("accepted"))
    monkeypatch.setattr(cli, "push", hook)
    monkeypatch.setattr(cli, "build_digest", Mock(side_effect=ValueError("SECRET")))
    for i, amount in enumerate([1, 8, 9, 9]):
        db = ReadingStore(ledger.path)
        svc = SimpleNamespace(store=db)
        item = sample(amount, seconds=i * 60)
        db.save(item)
        decisions, _ = cli.process_saved_reading(svc, review_cfg, AlertPolicy(review_cfg, db), item, sender)
        if i == 1:
            event = next(d.alert_id for d in decisions if d.kind == levels.KIND_RECOVERED)
            assert db.delivery_states(event) == {"email": "failed", "webhook": "accepted"}
    assert db.delivery_states(event) == {"email": "accepted", "webhook": "accepted"}
    assert sender.send.call_count == 3 and hook.call_count == 2
    for call in sender.send.call_args_list[1:]:
        assert "恢复" in call.args[0] and "紧急" not in call.args[0] and "SECRET" not in call.args[1]


@pytest.mark.parametrize("valid,age", [(False, 1), (True, 24)])
def test_stale_or_superseded_recovery_is_expired(review_cfg, ledger, sample, instant, valid, age):
    review_cfg["alert"]["levels"]["enabled"] = True
    policy = AlertPolicy(review_cfg, ledger)
    policy.process(sample(1, hours=-1))
    recovery = policy.process(sample(7))[0]
    assert ledger.recovery_event("sample", instant + timedelta(hours=age), valid=valid, retry=True) is None
    assert set(ledger.delivery_states(recovery.alert_id).values()) == {"expired"}


def test_log_only_suppresses_all_transports(review_cfg, ledger, sample, monkeypatch):
    review_cfg["notify"]["channels"] = ["log"]
    review_cfg["alert"]["webhook"] = "https://example.invalid"
    sender = EmailNotifier(review_cfg)
    post = Mock()
    monkeypatch.setattr(cli.requests, "post", post)
    sender.send = Mock()
    svc = SimpleNamespace(store=ledger, notifier=sender,
                          notifier_for=lambda kind: sender)
    item = sample(0)
    ledger.save(item)
    cli.process_saved_reading(svc, review_cfg, AlertPolicy(review_cfg, ledger), item, sender)
    cli._maybe_summaries(svc, review_cfg, item)
    cli.notify_auth_failure(svc, review_cfg, sender, ValueError("SECRET"))
    assert ledger.meta_get(cli.AUTH_FAILURE_KEY) is None
    sender.send.assert_not_called()
    post.assert_not_called()


def test_timezone_floor_and_processing_time(review_cfg, instant, ledger):
    before = (instant - timedelta(seconds=20)).astimezone(timezone.utc)
    assert cli._sleep_seconds(review_cfg, before, 7, 1800, 0) == 13
    assert cli._sleep_seconds(review_cfg, before, 7, 1800, 60) == 53
    assert cli._sleep_seconds(review_cfg, before, 21, 1800, 0) == 0
    assert summary.daily_due(review_cfg, instant.astimezone(timezone.utc), ledger)
    assert AlertPolicy(review_cfg, ledger).in_quiet_hours(before + timedelta(hours=2))


def test_cli_exclusive_send_and_all_alert_kinds():
    parser = cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["summary", "daily", "--json", "--send"])
    for kind in [levels.KIND_RECOVERED, *(s.kind for s in levels.LEVEL_SPECS)]:
        assert parser.parse_args(["alerts", "--kind", kind]).kind == kind


def test_real_sqlite_lock_recovery_and_no_replay(review_cfg, ledger, sample, monkeypatch):
    review_cfg["stats"]["daily_summary"]["enabled"] = False
    sender = mail()
    db = sqlite3.connect(ledger.path)
    db.execute("BEGIN EXCLUSIVE")
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **{**kw, "timeout": 0.01}))
    samples = iter([sample(2, seconds=i * 30) for i in range(4)])

    def collect(**kw):
        item = next(samples, None)
        if not item:
            raise KeyboardInterrupt
        ledger.save(item)
        return item

    sleeps = []
    def advance(delay):
        if delay < 1:
            return
        sleeps.append(delay)
        if len(sleeps) == 2:
            db.rollback()

    svc = SimpleNamespace(store=ledger, notifier=sender, balance=collect)
    monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    monkeypatch.setattr(cli.time, "sleep", advance)
    try:
        assert cli.cmd_watch(cli.build_parser().parse_args(["watch"])) == 0
    finally:
        db.close()
    assert len(ledger.history("sample")) == 2
    assert len(ledger.alerts("sample", kind="balance_repeat")) == 2
    assert ledger.meta_get("watch:failure") is None
    assert sender.send.call_count == 3  # 失联、恢复、一次低余额提醒
    assert cli.cmd_health(SimpleNamespace(config=None)) == 1  # 固定历史时间已过期


@pytest.mark.parametrize("mail_state, retry", [
    ("failed", True), ("unavailable", True), ("accepted", False),
    ("partial", False), ("unknown", False), ("skipped", False),
])
def test_low_cooldown_retries_only_known_failure(ledger, review_cfg, sample, mail_state, retry):
    review_cfg["alert"]["levels"]["enabled"] = True
    policy = AlertPolicy(review_cfg, ledger)
    event = policy.process(sample("2.80"))[0]
    for channel, state in (("email", mail_state), ("webhook", "skipped")):
        assert ledger.begin_delivery(event.alert_id, channel)
        ledger.finish_delivery(event.alert_id, channel, Delivery(state))
    assert policy.process(sample("2.70", seconds=1800))[0].notify is retry


def test_watch_repeat_cooldowns_do_not_slow_polling(review_cfg, ledger, sample, monkeypatch):
    review_cfg["alert"]["levels"]["enabled"] = True
    review_cfg["alert"]["spike"]["enabled"] = False
    for key in ("daily_summary", "weekly_summary", "morning_summary"):
        review_cfg["stats"].setdefault(key, {})["enabled"] = False
    amounts = iter(
        ["3.00"] + ["2.70"] * 11 + ["1.80", "1.00", "0.85", "0.70", "0.60", "0.30", "0.20", "0.00"]
    )
    delays = []
    sender = mail()

    def collect(**kw):
        amount = next(amounts, None)
        if amount is None:
            raise KeyboardInterrupt
        item = sample(amount, seconds=sum(delays))
        ledger.save(item)
        return item

    svc = SimpleNamespace(store=ledger, notifier=sender, balance=collect)
    monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=delays.append))
    assert cli.cmd_watch(cli.build_parser().parse_args(["watch", "--interval", "1800"])) == 0
    assert delays == [1800] * 13 + [1200] * 5 + [600, 600]
    assert [r["amount"] for r in reversed(ledger.alerts("sample"))] == [
        "3.00", "1.80", "1.00", "0.60", "0.30", "0.20", "0.00",
    ]
    assert sender.send.call_count == 7


@pytest.mark.parametrize("floor,expected", [
    (0, [1800, 1800, 1200, 1200, 600, 600, 600, 1800]),
    (900, [1800, 1800, 1200, 1200, 900, 900, 900, 1800]),
])
def test_watch_changes_poll_and_email_cadence(review_cfg, ledger, sample, monkeypatch, floor, expected):
    review_cfg["watch"]["min_interval_seconds"] = floor
    review_cfg["alert"]["levels"]["enabled"] = True
    review_cfg["alert"]["spike"]["enabled"] = False
    review_cfg["stats"]["daily_summary"]["enabled"] = False
    review_cfg["stats"]["weekly_summary"]["enabled"] = False
    amounts = iter(["6", "1.01", "1", "0.30", "0.29", "0.29", "0", "5"])
    delays = []
    sender = mail()

    def collect(**kw):
        amount = next(amounts, None)
        if amount is None:
            raise KeyboardInterrupt
        item = sample(amount, seconds=sum(delays))
        ledger.save(item)
        return item

    svc = SimpleNamespace(store=ledger, notifier=sender, balance=collect)
    monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=delays.append))
    assert cli.cmd_watch(cli.build_parser().parse_args(["watch"])) == 0
    assert delays == expected
    events = ledger.alerts("sample")
    assert [event["kind"] for event in reversed(events)] == [
        levels.kind_for(1), levels.kind_for(2), levels.kind_for(3), levels.kind_for(3),
        levels.kind_for(3), levels.kind_for(4), levels.KIND_RECOVERED,
    ]
    assert sender.send.call_count == len(events) - 1
    assert [ledger.delivery_states(event["id"])["email"] for event in reversed(events)] == [
        "accepted", "accepted", "accepted", "accepted", "skipped", "accepted", "accepted",
    ]


@pytest.mark.parametrize("switch", [True, False])
def test_recharge_or_policy_switch_cancels_deferred(review_cfg, ledger, sample, switch):
    first = AlertPolicy(review_cfg, ledger).process(sample(4, hours=1))[0]
    assert first.status == "deferred"
    review_cfg["alert"]["levels"]["enabled"] = switch
    policy = AlertPolicy(review_cfg, ledger)
    policy.process(sample(2 if switch else 12, hours=2))
    if switch:
        policy.process(sample(6, hours=9))
    review_cfg["alert"]["levels"]["enabled"] = False
    final = AlertPolicy(review_cfg, ReadingStore(ledger.path)).process(sample(4, hours=10))
    assert len([d for d in final if d.notify]) == 1
    assert not any(d.reason == "deferred_flushed" for d in final)
    assert ledger.alerts("sample", status="cancelled")[0]["id"] == first.alert_id


@pytest.mark.parametrize("prior,change", [("3.20", "-0.30"), ("1.10", "+1.80")])
def test_repeat_compares_previous_reading_not_total(review_cfg, ledger, sample, prior, change):
    ledger.save(sample(4, hours=-1))
    ledger.save(sample(prior, seconds=-1800))
    current = sample("2.90")
    ledger.save(current)
    context = summary.repeat_context(ledger, current, cfg=review_cfg)
    _, text, html = cli.render_repeat(current, review_cfg, **context)
    assert f"较上一条读数：{change} 元" in text and change in html


def test_failed_auth_webhook_is_not_success(review_cfg, ledger, monkeypatch, caplog):
    review_cfg["alert"]["webhook"] = "https://example.invalid/SECRET"
    review_cfg["notify"]["email"]["enabled"] = False
    monkeypatch.setattr(cli.requests, "post", Mock(return_value=SimpleNamespace(status_code=500)))
    result = cli.notify_auth_failure(SimpleNamespace(store=ledger), review_cfg, EmailNotifier(review_cfg),
                                    ValueError("SECRET"))
    assert "未发送" in result and ledger.meta_get(cli.AUTH_FAILURE_KEY) is None
    assert ledger.meta_get("alert:auth_failure:last_attempt")
    assert "SECRET" not in caplog.text + result


def test_purge_discards_orphan_error_and_delivery_details(review_cfg, ledger, instant, sample):
    event = AlertPolicy(review_cfg, ledger).process(sample(1))[0]
    ledger.meta_set(f"alert:last_error:{event.alert_id}", "legacy-detail")
    assert ledger.delivery_states(event.alert_id)
    ledger.purge(days=90, now=instant + timedelta(days=100))
    assert not ledger.delivery_states(event.alert_id)
    assert ledger.meta_get(f"alert:last_error:{event.alert_id}") is None


def test_post_save_failure_does_not_replay_accepted_alert(review_cfg, ledger, sample, monkeypatch):
    sender = mail()
    items = [sample(1), sample(9, hours=1)]
    def collect(**kw):
        if not items:
            raise KeyboardInterrupt
        reading = items.pop(0)
        ledger.save(reading)
        return reading

    svc = SimpleNamespace(store=ledger, notifier=sender, balance=collect)
    monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    monkeypatch.setattr(cli, "_maybe_summaries", Mock(side_effect=[sqlite3.OperationalError(), None]))
    assert cli.cmd_watch(cli.build_parser().parse_args(["watch"])) == 0
    assert len(ledger.history("sample")) == 2 and sender.send.call_count == 1


def test_health_readonly_stale_failed_and_fresh(review_cfg, ledger, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    args = SimpleNamespace(config=None)
    assert cli.cmd_health(args) == 1
    ledger.meta_set("watch:last_success", datetime.now(timezone.utc).isoformat())
    ledger.meta_set("watch:interval_seconds", 1800)
    before = ledger.path.read_bytes()
    assert cli.cmd_health(args) == 0 and ledger.path.read_bytes() == before
    ledger.meta_set("watch:failure", "2 ParseError")
    assert cli.cmd_health(args) == 1
