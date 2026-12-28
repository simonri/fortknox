"""Port of src/lib/invoices/counterparty-setoff/__tests__/plan.test.ts (32 cases): what a set-off may take, what each invoice is left
with, and the refusals with their codes."""

from decimal import Decimal
from typing import Any

import pytest
from api.invoices.counterparty_setoff import setoff_preview
from api.invoices.counterparty_setoff_plan import (
  PlannedInvoice,
  PlannedSupplierInvoice,
  SetoffNet,
  SetoffPlan,
  SetoffRefusal,
  customer_invoice_ineligibility,
  plan_setoff,
  setoff_default_amount,
  supplier_invoice_ineligibility,
)
from api.tests.invoicing.setoff_facts import PARTY, TODAY, d, invoice, supplier_invoice


def plan(**over: Any) -> SetoffPlan:
  result = plan_setoff(**{"invoice": invoice(), "supplier_invoice": supplier_invoice(), "setoff_date": TODAY, "today": TODAY, **over})
  assert isinstance(result, SetoffPlan), result
  return result


def refusal(**over: Any) -> SetoffRefusal:
  result = plan_setoff(**{"invoice": invoice(), "supplier_invoice": supplier_invoice(), "setoff_date": TODAY, "today": TODAY, **over})
  assert isinstance(result, SetoffRefusal), result
  return result


def settled(planned: PlannedInvoice) -> tuple[Decimal, str, Decimal, Decimal, Decimal]:
  return planned.remaining_after, planned.status_after, planned.applied, planned.receivable_cleared, planned.ore_rounding


class TestPlanSetoff:
  def test_sets_off_the_july_invoices_the_customer_invoice_is_paid_and_we_pay_the_net(self) -> None:
    assert plan(setoff_date="2026-09-30") == SetoffPlan(
      amount=d(1388),
      setoff_date="2026-09-30",
      party_id=PARTY,
      invoice=PlannedInvoice("inv-1", "2631", d(1388), d(0), "paid", d(1388), d(1388), d(0)),
      supplier_invoice=PlannedSupplierInvoice("si-1", "SF-CE-202607", 41, d(4504), d(3116), "partially_paid"),
      net=SetoffNet("we_pay", d(3116)),
    )

  def test_takes_the_smaller_remaining_amount_by_default_either_side(self) -> None:
    assert setoff_default_amount(d(1388), d(4504)) == 1388
    assert setoff_default_amount(d("5000.5"), d("4504.25")) == d("4504.25")
    planned = plan(invoice=invoice(remaining=d(5000)))
    assert planned.net == SetoffNet("they_pay", d(496))
    assert planned.supplier_invoice.status_after == "paid"

  def test_settles_both_when_the_remaining_amounts_are_equal(self) -> None:
    assert plan(invoice=invoice(remaining=d(4504))).net == SetoffNet("settled", d(0))

  def test_takes_a_partial_amount_exact_to_the_ore(self) -> None:
    planned = plan(amount=d("1000.55"))
    assert (planned.invoice.remaining_after, planned.supplier_invoice.remaining_after) == (d("387.45"), d("3503.45"))
    assert planned.invoice.status_after == "partially_paid"

  def test_refuses_an_amount_that_is_zero_negative_not_whole_ore_or_above_either_remaining_amount(self) -> None:
    for amount in ("0", "-1", "10.005", "NaN", "Infinity"):
      assert refusal(amount=d(amount)).code == "SETOFF_INVALID_AMOUNT"
    assert refusal(amount=d(1389)).code == "SETOFF_AMOUNT_EXCEEDS_REMAINING"
    assert refusal(amount=d("4504.01"), invoice=invoice(remaining=d(5000))).code == "SETOFF_AMOUNT_EXCEEDS_REMAINING"

  def test_settles_an_invoice_rounded_down_when_its_rounded_att_betala_is_set_off(self) -> None:
    """crm#1644: the öre on 3740 and the right net."""
    planned = plan(
      invoice=invoice(total=d("3136.18"), remaining=d("3136.18")), supplier_invoice=supplier_invoice(total=d("4012.13"), remaining=d("4012.13")), amount=d(3136)
    )
    assert settled(planned.invoice) == (0, "paid", d("3136.18"), d("3136.18"), d("0.18"))
    assert planned.supplier_invoice.remaining_after == d("876.13")
    assert planned.net == SetoffNet("we_pay", d("876.13"))

  def test_settles_an_invoice_rounded_up_though_the_amount_is_above_the_remaining_amount(self) -> None:
    planned = plan(
      invoice=invoice(total=d("3135.82"), remaining=d("3135.82")), supplier_invoice=supplier_invoice(total=d("4012.13"), remaining=d("4012.13")), amount=d(3136)
    )
    assert settled(planned.invoice) == (0, "paid", d("3135.82"), d("3135.82"), d("-0.18"))
    assert planned.net == SetoffNet("we_pay", d("876.13"))

  def test_leaves_a_gap_of_a_krona_or_more_open_and_sets_off_the_exact_remaining_amount_without_rounding(self) -> None:
    assert settled(plan(amount=d(1387)).invoice) == (1, "partially_paid", 1387, 1387, 0)
    exact = plan(invoice=invoice(total=d("3136.18"), remaining=d("3136.18")))
    assert settled(exact.invoice) == (0, "paid", d("3136.18"), d("3136.18"), 0)
    assert exact.amount == d("3136.18")

  def test_clears_what_1510_carries_when_the_issue_verifikat_booked_the_ore_and_books_no_second_3740(self) -> None:
    rounded_up = invoice(total=d("999.75"), remaining=d("999.75"), carried_sek=d(1000))
    assert settled(plan(invoice=rounded_up, amount=d(1000)).invoice) == (0, "paid", d("999.75"), 1000, 0)
    assert settled(plan(invoice=rounded_up).invoice) == (0, "paid", d("999.75"), 1000, d("0.25"))
    rounded_down = invoice(total=d("1000.4"), remaining=d("1000.4"), carried_sek=d(1000))
    assert settled(plan(invoice=rounded_down, amount=d(1000)).invoice) == (0, "paid", d("1000.4"), 1000, 0)
    # A part set-off clears its own kronor; the öre wait for the settlement.
    assert settled(plan(invoice=rounded_up, amount=d(500)).invoice) == (d("499.75"), "partially_paid", 500, 500, 0)

  def test_previews_the_lines_the_booking_posts_balanced(self) -> None:
    planned = plan(invoice=invoice(total=d("999.75"), remaining=d("999.75"), carried_sek=d(1000)))
    assert setoff_preview(planned, customer_name=None, supplier_name=None, note=None)["lines"] == [
      {"account_number": "2440", "debit_amount": 999.75, "credit_amount": 0},
      {"account_number": "1510", "debit_amount": 0, "credit_amount": 1000},
      {"account_number": "3740", "debit_amount": 0.25, "credit_amount": 0},
    ]

  def test_refuses_a_date_in_the_future_or_before_either_invoice(self) -> None:
    for day, reason in (("2026-10-22", "future"), ("2026-09-10", "before_invoice")):
      assert refusal(setoff_date=day) == SetoffRefusal("SETOFF_DATE_INVALID", {"reason": reason, "setoff_date": day})

  def test_refuses_two_invoices_of_different_counterparties(self) -> None:
    assert refusal(supplier_invoice=supplier_invoice(party_id="other")) == SetoffRefusal("SETOFF_PARTY_MISMATCH")

  @pytest.mark.parametrize(
    ("over", "code"),
    [
      ({"document_type": "proforma"}, "SETOFF_INVOICE_NOT_ELIGIBLE"),
      ({"credited_invoice_id": "inv-0"}, "SETOFF_INVOICE_NOT_ELIGIBLE"),
      ({"status": "paid"}, "SETOFF_INVOICE_NOT_OPEN"),
      ({"status": "draft"}, "SETOFF_INVOICE_NOT_OPEN"),
      ({"status": "written_off"}, "SETOFF_INVOICE_NOT_OPEN"),
      ({"remaining": d(0)}, "SETOFF_INVOICE_NOT_OPEN"),
      ({"currency": "EUR"}, "SETOFF_CURRENCY_UNSUPPORTED"),
      ({"deduction_total": d(500)}, "SETOFF_DEDUCTION_UNSUPPORTED"),
      ({"booked": False}, "SETOFF_INVOICE_NOT_BOOKED"),
      ({"party_id": None}, "SETOFF_NO_PARTY"),
      ({"collection_open": True}, "SETOFF_COLLECTION_OPEN"),
    ],
  )
  def test_refuses_the_customer_invoice(self, over: dict[str, Any], code: str) -> None:
    refused = refusal(invoice=invoice(**over))
    assert (refused.code, (refused.details or {})["side"]) == (code, "customer")

  @pytest.mark.parametrize(
    ("over", "code"),
    [
      ({"is_credit_note": True}, "SETOFF_SUPPLIER_INVOICE_NOT_ELIGIBLE"),
      ({"status": "paid"}, "SETOFF_SUPPLIER_INVOICE_NOT_OPEN"),
      ({"status": "credited"}, "SETOFF_SUPPLIER_INVOICE_NOT_OPEN"),
      ({"currency": "EUR"}, "SETOFF_CURRENCY_UNSUPPORTED"),
      ({"booked": False}, "SETOFF_INVOICE_NOT_BOOKED"),
      ({"party_id": None}, "SETOFF_NO_PARTY"),
      ({"payment_in_flight": True}, "SETOFF_PAYMENT_IN_FLIGHT"),
    ],
  )
  def test_refuses_the_supplier_invoice(self, over: dict[str, Any], code: str) -> None:
    refused = refusal(supplier_invoice=supplier_invoice(**over))
    assert (refused.code, (refused.details or {})["side"]) == (code, "supplier")


def test_accepts_an_open_booked_sek_invoice_of_a_party_on_each_side() -> None:
  for customer in ({}, {"status": "overdue"}, {"status": "partially_paid", "remaining": d(100)}, {"currency": None}):
    assert customer_invoice_ineligibility(invoice(**customer)) is None
  for supplier in ({}, {"status": "approved"}, {"status": "overdue"}):
    assert supplier_invoice_ineligibility(supplier_invoice(**supplier)) is None
