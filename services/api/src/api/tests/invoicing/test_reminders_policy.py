"""Port of src/lib/reminders/__tests__/policy.test.ts (its random sweep: tests/parity/invoicing/test_parity_reminders.py)."""

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from api.invoices.reminders_policy import (
  DEFAULT_REMINDER_DAYS,
  ReminderHistoryEntry,
  ReminderInvoiceFacts,
  ReminderLevel,
  decide_reminder,
  reminder_schedule,
  sends_automatically,
)

SCHEDULE = reminder_schedule({"reminder_days_level_1": 15, "reminder_days_level_2": 30, "reminder_days_level_3": 45})
INVOICE = ReminderInvoiceFacts(
  kind="invoice",
  status="sent",
  invoice_date="2026-11-02",
  due_date="2026-12-02",
  remaining=Decimal(1250),
  credited=False,
  delivery="delivered",
  imported=False,
  autogiro=False,
  recipient="kund@example.se",
  customer_excluded=False,
  with_collections=False,
)


def sent(level: ReminderLevel, sent_on: str | None, **overrides: Any) -> ReminderHistoryEntry:
  entry = ReminderHistoryEntry(level=level, status="sent", sent_on=sent_on, provider_status=None, response_type=None, legacy=False)
  return replace(entry, **overrides)


def decide(**overrides: Any) -> Any:
  # Reminders went on 2026-11-01 (Stockholm); the invoice is dated after it.
  return decide_reminder(**{"today": "2026-12-17", "schedule": SCHEDULE, "enabled_at": "2026-11-01T09:00:00Z", "invoice": INVOICE, "history": [], **overrides})


def remind(level: int) -> dict[str, Any]:
  return {"kind": "remind", "level": level}


def skip(reason: str, **rest: str) -> dict[str, Any]:
  return {"kind": "skip", "reason": reason, **rest}


class TestTheLadder:
  def test_sends_level_1_on_the_day_it_falls_due_never_before(self) -> None:
    assert decide(today="2026-12-16") == skip("not_due", nextOn="2026-12-17")
    assert decide(today="2026-12-17") == remind(1)

  def test_takes_one_level_at_a_time_each_after_its_day_and_its_gap(self) -> None:
    # Level 1 went out late: level 2 waits 15 days from it, not for due + 30, which has passed.
    history = [sent(1, "2027-01-20")]
    assert decide(today="2027-01-21", history=history) == skip("not_due", nextOn="2027-02-04")
    assert decide(today="2027-02-04", history=history) == remind(2)
    assert decide(today="2027-01-01", history=[sent(1, "2026-12-17")]) == remind(2)

  def test_ends_after_level_3(self) -> None:
    history = [sent(1, "2026-12-17"), sent(2, "2027-01-01"), sent(3, "2027-01-16")]
    assert decide(today="2027-06-01", history=history) == skip("complete")

  def test_starts_at_level_1_however_long_overdue(self) -> None:
    assert decide(today="2027-09-01") == remind(1)


class TestWhoJoinsTheLadder:
  def test_only_an_invoice_dated_on_or_after_the_day_reminders_went_on(self) -> None:
    assert decide(invoice=replace(INVOICE, invoice_date="2026-10-31")) == skip("before_enabled")
    assert decide(invoice=replace(INVOICE, invoice_date="2026-11-01")) == remind(1)
    assert decide(enabled_at=None) == skip("before_enabled")

  def test_never_an_imported_invoice_one_with_no_delivery_history_or_one_that_did_not_arrive(self) -> None:
    assert decide(invoice=replace(INVOICE, imported=True)) == skip("imported")
    assert decide(invoice=replace(INVOICE, delivery="no_history")) == skip("imported")
    assert decide(invoice=replace(INVOICE, delivery="not_delivered")) == skip("not_delivered")

  def test_a_picked_invoice_gets_level_1_now_and_the_ladder_from_then_on(self) -> None:
    old = replace(INVOICE, invoice_date="2026-03-01", due_date="2026-03-31", imported=True)
    assert decide(invoice=old, picked=True, today="2026-11-10") == remind(1)
    history = [sent(1, "2026-11-10")]
    assert decide(invoice=old, history=history, today="2026-11-24") == skip("not_due", nextOn="2026-11-25")
    assert decide(invoice=old, history=history, today="2026-11-25") == remind(2)
    # Picking again does not skip the gap.
    assert decide(invoice=old, history=history, today="2026-11-11", picked=True)["reason"] == "not_due"

  def test_leaves_an_invoice_the_old_sender_reminded_to_a_person(self) -> None:
    assert decide(history=[sent(1, "2026-05-21", legacy=True)]) == skip("earlier_reminders")
    assert decide(history=[sent(2, "2026-05-21", legacy=True)], picked=True) == skip("earlier_reminders")


class TestStops:
  @pytest.mark.parametrize(
    ("overrides", "reason"),
    [
      ({"kind": "other"}, "not_invoice"),
      ({"credited": True}, "credited"),
      ({"status": "paid"}, "paid"),
      ({"status": "draft"}, "not_sent"),
      ({"status": "cancelled"}, "not_sent"),
      ({"remaining": Decimal(0)}, "paid"),
      ({"with_collections": True}, "collections"),
      ({"customer_excluded": True}, "customer_excluded"),
      ({"autogiro": True}, "autogiro"),
      ({"recipient": None}, "no_email"),
    ],
  )
  @pytest.mark.parametrize("picked", [False, True])
  def test_stops_even_when_picked(self, overrides: dict[str, Any], reason: str, picked: bool) -> None:
    assert decide(invoice=replace(INVOICE, **overrides), picked=picked) == skip(reason)

  def test_reminds_a_partly_paid_invoice_for_what_is_left(self) -> None:
    assert decide(invoice=replace(INVOICE, status="partially_paid", remaining=Decimal(250))) == remind(1)

  def test_never_before_the_day_after_the_due_date_even_when_picked(self) -> None:
    assert decide(today="2026-12-02", picked=True) == skip("not_overdue")
    assert decide(today="2026-12-03", picked=True) == remind(1)

  def test_stops_on_a_customer_answer_a_send_in_flight_or_failed_and_a_bounce(self) -> None:
    for response in ("marked_paid", "disputed"):
      assert decide(today="2027-01-01", history=[sent(1, "2026-12-17", response_type=response)]) == skip("response")
    assert decide(history=[sent(1, None, status="reserved")]) == skip("in_flight")
    assert decide(history=[sent(1, None, status="failed")]) == skip("send_failed")
    for status in ("bounced", "complained", "failed", "suppressed"):
      assert decide(today="2027-01-01", history=[sent(1, "2026-12-17", provider_status=status)]) == skip("undelivered"), status
    # Delivered or merely delayed does not stop it.
    assert decide(today="2027-01-01", history=[sent(1, "2026-12-17", provider_status="delayed")]) == remind(2)

  def test_stops_on_a_failed_send_whose_outcome_is_unknown_or_not_on_record(self) -> None:
    unknown = sent(1, None, status="failed", outcome_unknown=True)
    assert decide(history=[unknown]) == skip("send_failed")
    assert decide(history=[replace(unknown, outcome_unknown=None)]) == skip("send_failed")
    assert decide(history=[unknown], picked=True) == skip("send_failed")

  def test_makes_the_level_due_again_after_a_send_the_provider_refused(self) -> None:
    refused = sent(1, None, status="failed", outcome_unknown=False)
    assert decide(history=[refused]) == remind(1)
    # Level 2 refused after level 1 went out: level 2 again, on its usual day.
    history = [sent(1, "2026-12-17"), replace(refused, level=2)]
    assert decide(today="2026-12-31", history=history) == skip("not_due", nextOn="2027-01-01")
    assert decide(today="2027-01-01", history=history) == remind(2)


def test_sends_automatically_only_an_invoice_issued_and_delivered_from_here() -> None:
  assert sends_automatically(INVOICE) is True
  assert sends_automatically(replace(INVOICE, imported=True)) is False
  assert sends_automatically(replace(INVOICE, delivery="not_delivered")) is False
  assert sends_automatically(replace(INVOICE, delivery="no_history")) is False


def test_reads_a_strictly_increasing_schedule_and_falls_back_to_the_defaults_otherwise() -> None:
  def days(*levels: int | None) -> list[int]:
    return list(reminder_schedule({f"reminder_days_level_{n}": day for n, day in enumerate(levels, 1)}))

  assert days(7, 21, 35) == [7, 21, 35]
  for bad in ((30, 20, 45), (0, 30, 45), (15, 30, 366), (None, 30, 45), ()):
    assert days(*bad) == list(DEFAULT_REMINDER_DAYS), bad
