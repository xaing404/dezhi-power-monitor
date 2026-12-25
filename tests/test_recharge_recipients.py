"""Offline acceptance for the balance-recovery email audience."""

import pytest

from dezhi import levels
from dezhi.store import ReadingStore
from test_blackout_member_once import ADMIN, A, B, evaluate, routed
from test_member_daily_balance_alerts import wire


@pytest.mark.parametrize("events", [None, ["weekly"], ["*"]])
def test_recovery_reaches_both_groups_once_without_exposing_recipients(routed, ledger, sample, wire, events):
    if events is not None:
        routed["notify"]["email"]["groups"]["member"]["events"] = events
    sent, _ = wire
    evaluate(routed, ledger, sample("0.3"))
    sent.clear()
    decisions, receipts = evaluate(routed, ReadingStore(ledger.path), sample("5", hours=1))
    event = next(d.alert_id for d in decisions if d.kind == levels.KIND_RECOVERED)
    evaluate(routed, ReadingStore(ledger.path), sample("10", hours=2))
    assert receipts[(event, "email")].state == "accepted"
    [(recipients, mail)] = sent
    assert recipients == [ADMIN, A, B]
    assert all(not mail.get(header) or not mail[header].addresses for header in ("To", "Cc", "Bcc"))
    assert all(address not in mail.as_string() for address in recipients)


def test_recovery_never_retries_accepted_users(routed, ledger, sample, wire):
    sent, temp = wire
    routed["notify"]["email"].update(max_retries=1, retry_delay_seconds=0)
    evaluate(routed, ledger, sample("0.3"))
    sent.clear()
    temp[B] = (450, b"retry")
    evaluate(routed, ledger, sample("8", hours=1))
    evaluate(routed, ReadingStore(ledger.path), sample("7", hours=2))
    assert [recipients for recipients, _ in sent] == [[ADMIN, A, B], [B]]
    assert len({msg["Message-ID"] for _, msg in sent}) == 1
    assert all(not msg.get("Bcc") and not msg["To"].addresses for _, msg in sent)


def test_recovery_disabled_keeps_everyone_silent(routed, ledger, sample, wire):
    routed["alert"]["levels"]["recovery_enabled"] = False
    sent, _ = wire
    evaluate(routed, ledger, sample("3"))
    sent.clear()
    evaluate(routed, ledger, sample("10", hours=1))
    assert sent == []
