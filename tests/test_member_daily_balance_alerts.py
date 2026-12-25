"""v1.10.5 acceptance: ordinary balance tiers and private scheduled daily delivery."""
from collections import Counter
from datetime import timedelta
from email import policy
from email.parser import BytesParser
import hashlib
import smtplib
from types import SimpleNamespace

import pytest

import cli
from dezhi.alert import AlertPolicy
from dezhi.groups import EVENT_DAILY, EVENT_MORNING, EVENT_WEEKLY, EVENT_MONTHLY, load_registry
from dezhi.notify import EmailNotifier
from dezhi.store import ReadingStore
from test_blackout_member_once import ADMIN, A, B, counts, evaluate, routed, smtp


@pytest.mark.parametrize("balance, next_amount, repeat_hours", [
    ("3.00", "2.90", 6), ("1.00", "0.90", 1), ("0.20", "0.10", 1), ("0", "-0.10", 1),
])
def test_flat_mail_does_not_consume_next_changed_reminder(routed, ledger, sample, smtp, balance, next_amount, repeat_hours):
    msgs, _ = smtp
    evaluate(routed, ledger, sample(balance))
    # 即使同级间隔已满，主查重读也不会重复发，更不能阻止补查的新扣费。
    decisions, _ = evaluate(routed, ReadingStore(ledger.path), sample(balance + "0", hours=repeat_hours))
    assert counts(msgs) == {(ADMIN,): 1, (A,): 1, (B,): 1}
    assert ledger.delivery_states(decisions[0].alert_id)["email"] == "skipped"
    evaluate(routed, ledger, sample(next_amount, hours=repeat_hours, seconds=300))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}
    evaluate(routed, ledger, sample(next_amount, hours=repeat_hours + 24))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}


def test_suppressed_change_not_mailed_later_while_balance_is_flat(routed, ledger, sample, smtp):
    msgs, _ = smtp
    for amount, hours in [("3", 0), ("2.9", 1), ("2.90", 6)]:
        evaluate(routed, ledger, sample(amount, hours=hours))
    assert counts(msgs)[(ADMIN,)] == 1
    evaluate(routed, ledger, sample("2.80", hours=7))
    assert counts(msgs)[(ADMIN,)] == 2


def test_real_level_transition_wins_even_when_rounded_amount_matches(routed, ledger, sample, smtp):
    msgs, _ = smtp
    for hour, amount in enumerate(["0.30", "0.301", "0.30", "0.30"]):
        evaluate(routed, ledger, sample(amount, hours=hour))
    assert counts(msgs) == {(ADMIN,): 3, (A,): 2, (B,): 2}


def test_flat_read_after_a_rejected_mail_waits_for_change(routed, ledger, sample, smtp):
    msgs, faults = smtp
    faults[(ADMIN,)] = {ADMIN: (450, b"temporary refusal")}
    evaluate(routed, ledger, sample("0.11"))
    evaluate(routed, ledger, sample("0.11", seconds=300))
    assert counts(msgs)[(ADMIN,)] == 1
    evaluate(routed, ledger, sample("0.09", hours=1))
    assert counts(msgs)[(ADMIN,)] == 2


def test_same_sample_and_invalid_intervening_read_cannot_repeat_mail(routed, ledger, sample, smtp):
    msgs, _ = smtp
    evaluate(routed, ledger, sample("0.20"))
    evaluate(routed, ReadingStore(ledger.path), sample("0.2"))
    evaluate(routed, ledger, sample("5.00", seconds=60, status="offline"))
    evaluate(routed, ledger, sample("0.20", seconds=300))
    assert counts(msgs) == {(ADMIN,): 1, (A,): 1, (B,): 1}
    evaluate(routed, ledger, sample("5.00", hours=1))
    evaluate(routed, ledger, sample("0.20", hours=2))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 2, (B,): 2, (ADMIN, A, B): 1}


def test_member_waits_for_normal_due_event_after_enrolment(routed, ledger, sample, smtp):
    msgs, _ = smtp
    member = routed["notify"]["email"]["groups"]["member"]
    member["recipients"] = []
    evaluate(routed, ledger, sample("3.00"))
    member["recipients"] = [A, B]
    decisions, _ = evaluate(routed, ReadingStore(ledger.path), sample("3.00", hours=1))
    assert decisions[0].status == "suppressed"
    assert counts(msgs) == {(ADMIN,): 1}
    evaluate(routed, ReadingStore(ledger.path), sample("3.00", hours=6))
    assert counts(msgs) == {(ADMIN,): 1}
    evaluate(routed, ReadingStore(ledger.path), sample("2.90", hours=7))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}


def test_separate_tiers_and_midnight_jitter_only_reset_at_recovery(routed, ledger, sample, smtp):
    msgs, _ = smtp
    first_episode = ("3.00", "1.00", "0.30", "0", "0.15", "0.45", "3.00", "4.99", "0")
    for hour, amount in enumerate(first_episode):
        evaluate(routed, ReadingStore(ledger.path), sample(amount, hours=hour))
    member_titles = [title for to, title in msgs if to == (A,)]
    assert len(member_titles) == 4 and len(set(member_titles)) == 4
    assert counts(msgs)[(B,)] == 4
    evaluate(routed, ledger, sample("5.00", hours=9))
    for hour, amount in enumerate(first_episode[:4], 10):
        evaluate(routed, ReadingStore(ledger.path), sample(amount, hours=hour))
    assert counts(msgs)[(A,)] == counts(msgs)[(B,)] == 8


def test_unknown_submission_of_new_tier_is_not_replayed(routed, ledger, sample, smtp):
    msgs, faults = smtp
    faults[(A,)] = smtplib.SMTPServerDisconnected("unknown")
    evaluate(routed, ledger, sample("1.00"))
    evaluate(routed, ReadingStore(ledger.path), sample("0.90", hours=2))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}


def test_older_l3_receipts_survive_upgrade_and_l4_has_own_slot(routed, ledger, sample, smtp):
    msgs, _ = smtp
    before = sample("0.20")
    ledger.save(before)
    event = AlertPolicy(routed, ledger).process(before)[0].alert_id
    for address, status in ((A, "accepted"), (B, "unknown")):
        key = hashlib.sha256(address.encode()).hexdigest()
        assert ledger.begin_blackout_member("sample", key, event)
        ledger.finish_blackout_member("sample", key, event, status)
    with ledger._conn() as conn:
        conn.execute("DROP TABLE IF EXISTS balance_member_delivery")
    migrated = ReadingStore(ledger.path)
    evaluate(routed, migrated, sample("0.19", hours=1))
    assert counts(msgs) == {(ADMIN,): 1}
    evaluate(routed, migrated, sample("0", hours=2))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 1, (B,): 1}
    evaluate(routed, migrated, sample("5", hours=3))
    evaluate(routed, migrated, sample("0.30", hours=4))
    assert counts(msgs) == {(ADMIN,): 3, (A,): 2, (B,): 2, (ADMIN, A, B): 1}


def test_recovery_seen_during_rollback_opens_new_episode_on_reupgrade(routed, ledger, sample, smtp):
    from dezhi import levels
    msgs, _ = smtp
    evaluate(routed, ledger, sample("3"))
    # Simulate the old collector updating its recovery watermark, but not knowing the new table.
    recovery = sample("5", hours=1)
    ledger.save(recovery)
    ledger.meta_set("alert:blackout:recovered:sample", recovery.fetched_at.isoformat(),
                    now=recovery.fetched_at)
    levels.set_notified_level(ledger, "sample", 0, now=recovery.fetched_at)
    evaluate(routed, ReadingStore(ledger.path), sample("3", hours=2))
    assert counts(msgs) == {(ADMIN,): 2, (A,): 2, (B,): 2}


@pytest.fixture
def wire(routed, monkeypatch):
    """Run real stdlib SMTP.send_message, faking only socket-level sendmail."""
    delivered, temporary = [], {}
    class LocalWire(smtplib.SMTP):
        def __init__(self, *_a, **_kw):
            pass

        def ehlo_or_helo_if_needed(self):
            pass

        def login(self, *_a):
            pass

        def __exit__(self, *_a):
            pass

        def sendmail(self, from_addr, to_addrs, msg, mail_options=(), rcpt_options=()):
            delivered.append((list(to_addrs), BytesParser(policy=policy.default).parsebytes(msg)))
            return {address: temporary.pop(address) for address in to_addrs if address in temporary}

    monkeypatch.setattr(smtplib, "SMTP_SSL", LocalWire)
    return delivered, temporary


@pytest.mark.parametrize("events", [None, ["weekly", "monthly"], ["morning", "daily"], ["*"]])
def test_daily_excludes_members_without_changing_other_scope_choices(routed, events):
    block = routed["notify"]["email"]["groups"]["member"]
    if events is not None:
        block["events"] = events
    g = load_registry(routed)
    assert g.recipients_for(EVENT_DAILY) == [ADMIN]
    assert g.recipients_for(EVENT_MORNING) == [ADMIN]
    expected = {
        None: (False, False, True, True),
        ("weekly", "monthly"): (False, False, True, True),
        ("morning", "daily"): (False, False, False, False),
        ("*",): (True, False, True, True),
    }[tuple(events) if events is not None else None]
    assert tuple(A in g.recipients_for(x) for x in ("alert", EVENT_MORNING, EVENT_WEEKLY, EVENT_MONTHLY)) == expected


def test_scheduled_daily_real_envelope_is_private_and_not_repeated(routed, ledger, sample, wire):
    delivered, _ = wire
    routed["notify"]["email"]["groups"]["member"]["events"] = ["weekly", "monthly"]
    for key in ("weekly_summary", "morning_summary"):
        routed["stats"][key]["enabled"] = False
    due = sample("6.0")
    ledger.save(due)
    for seconds in (-1, 0, 1200):
        db = ReadingStore(ledger.path)
        svc = SimpleNamespace(store=db, notifier_for=lambda kind: EmailNotifier(routed, category=kind))
        cli._maybe_summaries(svc, routed, sample("6.0", seconds=seconds))
    assert len(delivered) == 1
    recipients, msg = delivered[0]
    assert Counter(recipients) == Counter([ADMIN])
    assert all(not msg.get(h) or not msg[h].addresses for h in ("To", "Cc", "Bcc"))
    assert all(addr not in msg.as_string() for addr in (ADMIN, A, B))
    assert "每日用电报告" in str(msg["Subject"]) and msg.get_body().get_content()


def test_daily_retry_targets_only_temporary_refusal_and_keeps_addresses_hidden(routed, wire):
    delivered, temporary = wire
    routed["notify"]["email"]["max_retries"] = 1
    routed["notify"]["email"]["groups"]["admin"]["recipients"].append("second@example.invalid")
    temporary["second@example.invalid"] = (450, b"retry later")
    result = EmailNotifier(routed, category=EVENT_DAILY).send("Daily fixture", "offline")
    assert result.state == "accepted"
    assert [group for group, _ in delivered] == [[ADMIN, "second@example.invalid"], ["second@example.invalid"]]
    assert all(not msg.get("Bcc") and not msg["To"].addresses for _, msg in delivered)


def test_late_upgrade_does_not_send_a_daily_report_already_recorded(routed, ledger, sample, wire):
    delivered, _ = wire
    routed["stats"]["weekly_summary"]["enabled"] = False
    routed["stats"]["morning_summary"]["enabled"] = False
    reading = sample("6")
    ticket = ledger.start_summary(*cli.summary_mod._dedup_value("daily", reading.fetched_at), reading.fetched_at)
    assert ledger.advance_summary(ticket, "submitting", reading.fetched_at)
    assert ledger.advance_summary(ticket, "accepted", reading.fetched_at)
    svc = SimpleNamespace(store=ReadingStore(ledger.path),
                          notifier_for=lambda kind: EmailNotifier(routed, category=kind))
    cli._maybe_summaries(svc, routed, sample("6", seconds=10))
    assert not delivered
    cli._maybe_summaries(svc, routed, sample("6", at=reading.fetched_at + timedelta(days=1)))
    assert len(delivered) == 1 and delivered[0][0] == [ADMIN]
