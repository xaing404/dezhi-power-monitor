"""Exercise level-3 delivery via the shared balance/watch entrypoint, offline."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
import smtplib

import cli
from dezhi.alert import AlertPolicy
from dezhi.groups import GROUP_MEMBER, load_registry
from dezhi.notify import Delivery, EmailNotifier
from dezhi.store import ReadingStore


ADMIN = "admin@example.invalid"
A = "member1@members.example.invalid"
B = "member2@members.example.invalid"


@pytest.fixture
def routed(review_cfg, monkeypatch):
    cfg = review_cfg
    cfg["alert"]["levels"]["enabled"] = True
    cfg["alert"]["spike"]["enabled"] = False
    cfg["notify"]["email"].update(
        recipients=[], max_retries=0,
        groups={"admin": {"recipients": [ADMIN]}, "member": {"recipients": [A, B]}},
    )
    return cfg


@pytest.fixture
def smtp(routed, monkeypatch):
    """Keep the real sender, MIME construction and SMTP error mapping; fake only the server."""
    msgs, faults = [], {}
    class Server:
        def login(self, *_):
            pass

        def __exit__(self, *_):
            pass

        def send_message(self, msg, to_addrs=None):
            to = tuple(to_addrs or (a.addr_spec for a in msg["To"].addresses))
            assert not msg.get("Cc")
            if to_addrs is None:
                assert not msg.get("Bcc")
            else:
                assert not msg["To"].addresses
            assert msg.get_body(preferencelist=("plain",)).get_content()
            msgs.append((to, str(msg["Subject"])))
            response = faults.pop(to, None)
            if isinstance(response, Exception):
                raise response
            return response or {}

    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *_a, **_kw: Server())
    return msgs, faults


def evaluate(cfg, store, reading):
    store.save(reading)
    return cli.process_saved_reading(
        SimpleNamespace(store=store), cfg, AlertPolicy(cfg, store), reading, EmailNotifier(cfg),
    )


def counts(messages):
    return Counter(to for to, _ in messages)


@pytest.mark.parametrize("recovery_enabled", [True, False])
def test_level3_only_once_per_member_until_real_recovery(routed, ledger, sample, smtp, recovery_enabled):
    msgs, _ = smtp
    routed["alert"]["levels"]["recovery_enabled"] = recovery_enabled
    daily = ["0.30", "0.29", "0.50", "0.01", "0.00", "0.01", "4.99", "0.22", "5.00", "0.12"]
    for hour, balance in enumerate(daily):
        db = ReadingStore(ledger.path)
        evaluate(routed, db, sample(balance, hours=hour))
        level3 = counts([(to, subject) for to, subject in msgs if "即将耗尽" in subject])
        assert level3[(A,)] == level3[(B,)] == (1 if hour < 9 else 2)
    expected = {(ADMIN,): 8, (A,): 4, (B,): 4}
    if recovery_enabled:
        expected[(ADMIN, A, B)] = 1
    assert counts(msgs) == expected


def test_custom_alert_scope_cannot_bypass_member_limit(routed, ledger, sample, smtp):
    msgs, _ = smtp
    routed["notify"]["email"]["groups"]["member"]["events"] = ["*"]
    evaluate(routed, ledger, sample("0.30"))
    evaluate(routed, ledger, sample("0.20", hours=1))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}
    evaluate(routed, ledger, sample("0.00", hours=2))
    evaluate(routed, ledger, sample("0.00", hours=3))
    assert counts(msgs) == {(ADMIN,): 3, (A,): 2, (B,): 2}
    # Other alert-category emails still honor the explicit opt-in.
    assert EmailNotifier(routed).recipients == [ADMIN, A, B]


def test_member_only_even_without_a_ready_admin_notifier(routed, ledger, sample, smtp):
    msgs, _ = smtp
    routed["notify"]["email"]["groups"]["admin"]["recipients"] = []
    assert not EmailNotifier(routed).readiness()[0]
    decisions, receipts = evaluate(routed, ledger, sample("0.21"))
    assert counts(msgs) == {(A,): 1, (B,): 1}
    event = decisions[0].alert_id
    assert receipts[(event, "email")].state in ("skipped", "unavailable")
    assert ledger.delivery_states(event)["webhook"] == "skipped"


def test_member_receipts_isolated_from_admin_and_webhook(routed, ledger, sample, smtp, monkeypatch):
    msgs, faults = smtp
    faults[(ADMIN,)] = {ADMIN: (450, b"PRIVATE")}
    monkeypatch.setattr(cli, "push", lambda *_: Delivery("accepted"))
    decisions, receipts = evaluate(routed, ledger, sample("0.14"))
    assert counts(msgs) == {(ADMIN,): 1, (A,): 1, (B,): 1}
    event = decisions[0].alert_id
    assert receipts[(event, "email")].state == "failed"
    assert ledger.delivery_states(event) == {"email": "failed", "webhook": "accepted"}


def test_unknown_member_not_replayed_after_restart(routed, ledger, sample, smtp, caplog):
    msgs, faults = smtp
    caplog.set_level("INFO")
    faults[(A,)] = smtplib.SMTPServerDisconnected("PRIVATE " + A)
    evaluate(routed, ledger, sample("0.10"))
    evaluate(routed, ReadingStore(ledger.path), sample("0.12", hours=1))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}
    assert "PRIVATE" not in caplog.text and "members.example.invalid" not in caplog.text
    assert A.encode() not in ledger.path.read_bytes() and B.encode() not in ledger.path.read_bytes()


def test_definite_rejection_retries_only_unaccepted_member(routed, ledger, sample, smtp):
    msgs, faults = smtp
    faults[(B,)] = {B: (450, b"temporary refusal")}
    evaluate(routed, ledger, sample("0.12"))
    evaluate(routed, ReadingStore(ledger.path), sample("0.07", hours=1))
    evaluate(routed, ReadingStore(ledger.path), sample("0.06", hours=2))
    assert counts(msgs) == {(ADMIN,): 3, (A,): 1, (B,): 2}


def test_legacy_recipients_keep_admin_cadence(routed, ledger, sample, smtp, tmp_path):
    msgs, _ = smtp
    email = routed["notify"]["email"]
    email.update(recipients=[ADMIN, A], groups_file=str(tmp_path / "mail_groups.json"))
    email.pop("groups")
    (tmp_path / "mail_groups.json").write_text(
        '{"version":1,"groups":{"member":["unrelated@example.invalid"]}}', encoding="utf-8",
    )
    evaluate(routed, ledger, sample("0.12"))
    evaluate(routed, ledger, sample("0.11", hours=1))
    assert counts(msgs) == {(ADMIN, A): 2}


def test_overlap_is_admin_unless_explicitly_assigned_member(routed, ledger, sample, smtp, tmp_path):
    msgs, _ = smtp
    email = routed["notify"]["email"]
    email["groups_file"] = str(tmp_path / "mail_groups.json")
    email["groups"]["member"]["recipients"] = [" " + ADMIN.upper() + " ", B, A]
    registry = load_registry(routed)
    registry.assign(B, GROUP_MEMBER)
    registry.save()
    evaluate(routed, ledger, sample("0.12"))
    evaluate(routed, ledger, sample("0.11", hours=1))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}

    msgs.clear()
    registry.assign(ADMIN, GROUP_MEMBER)
    registry.save()
    evaluate(routed, ledger, sample("0.12", hours=2))
    evaluate(routed, ledger, sample("0.11", hours=3))
    assert counts(msgs) == {(ADMIN,): 1}


def test_rooms_are_independent(routed, ledger, sample, smtp):
    msgs, _ = smtp
    evaluate(routed, ledger, sample("0.12"))
    reading = sample("0.11", hours=1)
    reading.room.room_code = "sample2"
    evaluate(routed, ledger, reading)
    assert counts(msgs) == {(ADMIN,): 2, (A,): 2, (B,): 2}


def test_quiet_recovery_resets_but_invalid_recovery_does_not(routed, ledger, sample, smtp):
    msgs, _ = smtp
    routed["alert"]["quiet_hours"] = "23:00-07:00"
    routed["alert"]["levels"]["ignore_quiet_hours"] = False
    evaluate(routed, ledger, sample("0.12"))
    evaluate(routed, ledger, sample("5.00", seconds=60, status="offline"))
    evaluate(routed, ledger, sample("0.11", seconds=120))
    assert counts(msgs)[(A,)] == 1
    evaluate(routed, ledger, sample("5.00", hours=2))  # valid midnight sample, no recovery email
    evaluate(routed, ledger, sample("0.11", hours=10))
    assert counts(msgs) == {(ADMIN,): 3, (A,): 2, (B,): 2}


def test_late_reads_cannot_resend_or_clear_a_new_episode(routed, ledger, sample, smtp):
    msgs, _ = smtp
    evaluate(routed, ledger, sample("5.00", hours=2))
    evaluate(routed, ledger, sample("0.11", hours=1))  # delayed pre-recovery L3
    assert counts(msgs)[(A,)] == 0
    evaluate(routed, ledger, sample("0.11", hours=3))
    assert counts(msgs)[(A,)] == 1
    evaluate(routed, ledger, sample("5.00", hours=1, seconds=60))  # older than recovery watermark
    evaluate(routed, ledger, sample("0.11", hours=4))
    assert counts(msgs)[(A,)] == 1


@pytest.mark.parametrize("spacing", [0, 60])
def test_two_workers_send_same_balance_once(routed, ledger, sample, smtp, spacing):
    msgs, _ = smtp
    gate = Barrier(2)
    def collect(index):
        db = ReadingStore(ledger.path)
        gate.wait(timeout=5)
        evaluate(routed, db, sample("0.12", seconds=index * spacing))
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(collect, (0, 1)))
    assert counts(msgs) == {(ADMIN,): 1, (A,): 1, (B,): 1}


def test_watch_path_reopens_after_crash_without_resending_members(routed, ledger, sample, smtp, monkeypatch):
    msgs, _ = smtp
    for key in ("daily_summary", "weekly_summary", "morning_summary"):
        routed["stats"].setdefault(key, {})["enabled"] = False
    readings = [sample("0.30"), sample("0.10", seconds=1200), sample("0", seconds=1800)]
    def watch_once(readings):
        db = ReadingStore(ledger.path)
        it = iter(readings)
        def collect(**_):
            item = next(it, None)
            if item is None:
                raise KeyboardInterrupt
            db.save(item)
            return item
        svc = SimpleNamespace(store=db, notifier=EmailNotifier(routed), balance=collect)
        monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
        monkeypatch.setattr(cli, "load_config", lambda _: routed)
        monkeypatch.setattr(cli.time, "sleep", lambda _: None)
        assert cli.cmd_watch(cli.build_parser().parse_args(["watch"])) == 0
    watch_once(readings[:1])
    watch_once(readings[1:])
    assert counts(msgs) == {(ADMIN,): 3, (A,): 2, (B,): 2}


def test_acceptance_survives_ledger_write_failure(routed, ledger, sample, smtp, monkeypatch):
    import sqlite3
    msgs, _ = smtp
    finish = ledger.finish_blackout_member
    first = True
    def blocked_finish(*args):
        nonlocal first
        if first:
            first = False
            raise sqlite3.OperationalError("simulated crash after SMTP acceptance")
        return finish(*args)
    monkeypatch.setattr(ledger, "finish_blackout_member", blocked_finish)
    evaluate(routed, ledger, sample("0.12"))
    evaluate(routed, ReadingStore(ledger.path), sample("0.11", hours=1))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}


def test_v1_10_3_schema_upgrades_without_rewriting_previous_events(routed, ledger, sample, smtp):
    msgs, _ = smtp
    block = routed["notify"]["email"]["groups"]["member"]
    block["recipients"] = []
    evaluate(routed, ledger, sample("2.45"))
    block["recipients"] = [A, B]
    prior = ledger.alerts("sample")
    prior_receipts = ledger.delivery_states(prior[0]["id"])
    with ledger._conn() as conn:
        # This schema is absent in the old image. Only this disposable fixture is touched.
        conn.execute("DROP TABLE blackout_member_delivery")
        conn.execute("DROP TABLE balance_member_delivery")
    upgraded = ReadingStore(ledger.path)
    assert upgraded.alerts("sample") == prior
    assert upgraded.delivery_states(prior[0]["id"]) == prior_receipts
    evaluate(routed, upgraded, sample("0.11", hours=2))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}


def test_member_dedup_survives_alert_history_purge(routed, ledger, sample, smtp, instant):
    from datetime import timedelta
    msgs, _ = smtp
    evaluate(routed, ledger, sample("0.12"))
    ledger.purge(days=90, now=instant + timedelta(days=100), vacuum=False)
    assert not ledger.alerts("sample")
    evaluate(routed, ledger, sample("0.11", hours=100 * 24))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}
