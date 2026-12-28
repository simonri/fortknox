"""Port of src/lib/invoices/__tests__/fx-settlement-doors.test.ts (15 cases, invoicing.delta.08).

How far a SEK payment may sit from a foreign invoice's remainder and still settle it, at both single-match doors, read
at the payment-day rate. 1000 EUR remaining, booked at 11.30, 11.40 on the payment day: 11 400 kr is the whole
remainder at the mid rate.
"""

from decimal import Decimal as D
from typing import Any

from api.invoices.apply_supplier_payment import plan_supplier_bank_match
from api.invoices.match_payment_plan import fx_paid_in_invoice_currency, plan_match_payment

INVOICE: dict[str, Any] = {
  "total": 1000,
  "paid_amount": 0,
  "remaining_amount": 1000,
  "currency": "EUR",
  "exchange_rate": D("11.3"),
  "registration_journal_entry_id": "je",
}
PAYMENT_RATE = D("11.4")


def customer(sek: Any) -> dict[str, Any]:
  return plan_match_payment(INVOICE, fx_paid_in_invoice_currency(sek, PAYMENT_RATE, INVOICE), pure_sek=False)


def match(transaction: dict[str, Any], invoice: dict[str, Any] | None = None, **args: Any) -> dict[str, Any]:
  return plan_supplier_bank_match(
    {"invoice": {**INVOICE, **(invoice or {})}, "transaction": transaction, "accountingMethod": "accrual", "paymentRate": PAYMENT_RATE, **args}
  )


def sek_row(amount: Any) -> dict[str, Any]:
  return {"amount": amount, "currency": "SEK", "amount_sek": None}


def supplier(sek: Any, overrides: dict[str, Any] | None = None, accounting_method: str = "accrual") -> dict[str, Any]:
  return match(sek_row(-sek), overrides, accountingMethod=accounting_method)


def expect_plan(result: dict[str, Any], **expected: Any) -> None:
  assert result["ok"] is True, result
  assert {k: result["plan"][k] for k in expected} == expected


def expect_booking(result: dict[str, Any], **expected: Any) -> None:
  assert result["ok"] is True, result
  assert {k: result["plan"]["booking"][k] for k in expected} == expected


def expect_refusal(result: dict[str, Any], code: str) -> None:
  assert (result["ok"], result.get("code")) == (False, code)


class TestHalfAPayment:
  def test_leaves_the_rest_open_on_the_customer_door(self) -> None:
    expect_plan(customer(5700), newStatus="partially_paid", newRemaining=500)

  def test_leaves_the_rest_open_on_the_supplier_door_with_no_gain_on_the_half_that_was_not_paid(self) -> None:
    plan = supplier(5700)
    expect_plan(plan, newStatus="partially_paid", newRemaining=500, settledAmount=500)
    expect_booking(plan, kind="clearing", paymentAmount=5650, exchangeRateDifference=-50)

  def test_is_no_settlement_of_a_kontantmetoden_invoice_never_the_whole_invoice_at_half_its_value(self) -> None:
    expect_refusal(supplier(5700, {"registration_journal_entry_id": None}, "cash"), "MATCH_SI_CASH_FX_UNSUPPORTED")

  def test_a_kontantmetoden_invoice_with_no_rate_of_its_own_is_refused_too(self) -> None:
    expect_refusal(supplier(5700, {"registration_journal_entry_id": None, "exchange_rate": None}, "cash"), "SI_CASH_PARTIAL_UNSUPPORTED")


class TestAPaymentFivePercentShort:
  def test_is_a_part_payment_on_both_doors(self) -> None:
    expect_plan(customer(10830), newStatus="partially_paid", newRemaining=50)
    expect_plan(supplier(10830), newStatus="partially_paid", newRemaining=50)


class TestAPaymentInsideTheBand:
  def test_settles_the_remainder_on_both_doors_the_difference_a_kursdifferens(self) -> None:
    expect_plan(customer(11300), newStatus="paid", newRemaining=0)
    expect_plan(supplier(11300), newStatus="paid", newRemaining=0)


class TestWithNoRateOfThePaymentDay:
  def test_reads_the_band_at_the_invoice_rate(self) -> None:
    expect_plan(match(sek_row(-5650), paymentRate=None), newStatus="partially_paid", newRemaining=500)

  def test_refuses_with_neither_rate_rather_than_guess(self) -> None:
    expect_refusal(match(sek_row(-5650), {"exchange_rate": None}, paymentRate=None), "SI_FX_RATE_MISSING")


class TestWhatASettlementClears:
  def test_a_full_settlement_clears_what_2440_carries(self) -> None:
    expect_booking(match(sek_row(-11400), carriedSek=D("11300.01")), paymentAmount=D("11300.01"), exchangeRateDifference=D("-99.99"))

  def test_a_part_payment_clears_its_share_of_it(self) -> None:
    expect_booking(match(sek_row(-5700), carriedSek=D("11300.02")), paymentAmount=D("5650.01"))

  def test_reads_a_foreign_row_by_its_sek_and_a_row_with_none_settles_at_the_booked_sek_as_before(self) -> None:
    expect_plan(match({"amount": -500, "currency": "USD", "amount_sek": -5700}), newStatus="partially_paid", newRemaining=500)
    expect_plan(match({"amount": -500, "currency": "USD", "amount_sek": None}), newStatus="paid")

  def test_reads_a_sek_invoice_paid_from_a_foreign_account_at_rate_1(self) -> None:
    plan = match({"amount": -50, "currency": "EUR", "amount_sek": -500}, {"currency": "SEK", "exchange_rate": None}, paymentRate=1)
    expect_plan(plan, newStatus="partially_paid", newRemaining=500)


class TestAPaymentAboveTheRemainder:
  def test_is_a_card_rate_on_the_supplier_door_up_to_the_limit_8_percent_over_the_mid_rate_settles(self) -> None:
    expect_plan(supplier(12312), newStatus="paid", newRemaining=0)

  def test_is_not_this_invoice_past_the_limit_refused_never_a_kursforlust_of_8_600_kr(self) -> None:
    expect_refusal(supplier(20000), "MATCH_SI_AMOUNT_EXCEEDS_REMAINING")

  def test_is_refused_on_the_customer_door_past_the_band_as_before(self) -> None:
    expect_refusal(customer(12312), "MATCH_AMOUNT_EXCEEDS_REMAINING")
