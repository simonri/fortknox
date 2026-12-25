"""Port of src/lib/supplier-invoices/__tests__/reported-status.test.ts (17). The filter's cases read the condition it
builds; GET /supplier-invoices runs the same conditions over rows (test_supplier_invoice_routes.py)."""

from datetime import date
from typing import Any

import pytest
from api.supplier_invoices.lifecycle_stages import derive_stage
from api.supplier_invoices.list_tabs import is_attested_in_list
from api.supplier_invoices.reported_status import (
  is_attested_awaiting_payment,
  is_supplier_invoice_attested,
  is_supplier_invoice_overdue,
  reported_status_filter,
)

TODAY = "2026-11-13"
ATTESTED_AT = "2026-10-20T09:00:00Z"


def inv(status: str, approved_at: str | None = None) -> dict[str, Any]:
  return {"status": status, "approved_at": approved_at}


class TestAttested:
  def test_holds_for_an_attested_invoice_whatever_the_due_date_did_to_its_status(self) -> None:
    assert is_supplier_invoice_attested(inv("approved", ATTESTED_AT)) is True
    assert is_supplier_invoice_attested(inv("overdue", ATTESTED_AT)) is True

  def test_holds_for_approved_without_a_mark(self) -> None:
    assert is_supplier_invoice_attested(inv("approved")) is True
    assert is_supplier_invoice_attested({"status": "approved"}) is True

  def test_does_not_hold_for_an_invoice_nobody_attested_past_due_or_not(self) -> None:
    for status in ("registered", "overdue", "partially_paid"):
      assert is_supplier_invoice_attested(inv(status)) is False


class TestAttestedAndNothingPaidYet:
  def test_keeps_an_attested_invoice_once_it_is_past_due(self) -> None:
    assert is_attested_awaiting_payment(inv("approved", ATTESTED_AT)) is True
    assert is_attested_awaiting_payment(inv("overdue", ATTESTED_AT)) is True
    assert is_attested_in_list(inv("overdue", ATTESTED_AT)) is True

  def test_keeps_approved_without_a_mark(self) -> None:
    assert is_attested_awaiting_payment(inv("approved")) is True
    assert is_attested_in_list(inv("approved")) is True

  def test_leaves_out_what_is_not_attested(self) -> None:
    assert is_attested_awaiting_payment(inv("registered")) is False
    assert is_attested_awaiting_payment(inv("overdue")) is False
    assert is_attested_in_list(inv("overdue")) is False

  def test_leaves_out_what_has_left_the_step(self) -> None:
    for status in ("partially_paid", "paid", "credited", "reversed", "disputed"):
      assert is_attested_awaiting_payment(inv(status, ATTESTED_AT)) is False

  def test_the_ladder_reads_the_same_attest_fact(self) -> None:
    base: Any = {"is_credit_note": False, "in_open_batch": False, "reconciled": False, "accounting_method": "accrual", "attest_policy_on": True}
    assert derive_stage({**base, **inv("overdue", ATTESTED_AT)}) == "approved"
    assert derive_stage({**base, **inv("approved")}) == "approved"
    assert derive_stage({**base, **inv("overdue")}) == "registered"


class TestOverdue:
  # 10 000 kr due 12 Nov; today is 13 Nov.
  PAST_DUE: dict[str, Any] = {"due_date": "2026-11-12", "remaining_amount": 10000, "is_credit_note": False}

  def overdue(self, status: str, **over: Any) -> bool:
    return is_supplier_invoice_overdue({**self.PAST_DUE, "status": status, **over}, TODAY)

  def test_holds_for_an_attested_invoice_past_due_which_is_attested_too(self) -> None:
    assert self.overdue("overdue", approved_at=ATTESTED_AT) is True
    assert is_attested_awaiting_payment({**self.PAST_DUE, **inv("overdue", ATTESTED_AT)}) is True

  def test_holds_for_a_part_paid_invoice_past_due(self) -> None:
    assert self.overdue("partially_paid", remaining_amount=6000) is True

  def test_holds_before_the_nightly_flip_has_stored_it(self) -> None:
    assert self.overdue("registered") is True
    assert self.overdue("approved") is True

  def test_the_due_date_itself_is_on_time(self) -> None:
    assert self.overdue("approved", due_date=TODAY) is False

  def test_does_not_hold_with_nothing_left_for_a_credit_note_or_a_settled_credited_or_disputed_invoice(self) -> None:
    assert self.overdue("overdue", remaining_amount=0) is False
    assert self.overdue("overdue", remaining_amount=0.004) is False
    assert self.overdue("overdue", is_credit_note=True) is False
    for status in ("paid", "credited", "reversed", "disputed"):
      assert self.overdue(status) is False


class TestTheStatusFilter:
  def test_approved_unsettled_with_the_mark_or_the_stored_status(self) -> None:
    condition, params = reported_status_filter("approved", TODAY, alias="si")
    assert condition == "si.status = ANY(:reported_statuses) AND (si.status = 'approved' OR si.approved_at IS NOT NULL)"
    assert params == {"reported_statuses": ["registered", "approved", "overdue"]}

  def test_overdue_payable_statuses_not_a_credit_note_money_left_due_before_today(self) -> None:
    condition, params = reported_status_filter("overdue", TODAY, alias="si")
    assert condition == "si.status = ANY(:reported_statuses) AND NOT si.is_credit_note AND si.remaining_amount > 0.005 AND si.due_date < :reported_today"
    assert params == {"reported_statuses": ["registered", "approved", "partially_paid", "overdue"], "reported_today": date(2026, 11, 13)}

  def test_every_other_status_is_the_stored_one(self) -> None:
    for status in ("registered", "paid", "partially_paid", "disputed", "credited", "reversed"):
      assert reported_status_filter(status, TODAY, alias="si") == ("si.status = :reported_status", {"reported_status": status})

  def test_refuses_a_date_that_is_not_a_date(self) -> None:
    with pytest.raises(ValueError, match="2026-11-13,id"):
      reported_status_filter("overdue", "2026-11-13,id.gt.0")
