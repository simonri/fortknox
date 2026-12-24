"""Port of src/lib/payments/__tests__/batch-eligibility.test.ts (23 cases): evaluateInvoiceForBatch
(api.transactions.payments.batch_eligibility). The luhn and domestic-account owner stubs are faked (payments_fakes)."""

from decimal import Decimal
from typing import Any

from api.tests.banking.payments_fakes import luhn_check_digit
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES, evaluate_invoice_for_batch

VALID_OCR = f"1234567{luhn_check_digit('1234567')}"
TODAY = "2026-08-10"

SUPPLIER: dict[str, Any] = {
  "bankgiro": "5050-1055",
  "plusgiro": None,
  "bank_account": None,
  "clearing_number": None,
  "account_number": None,
  "city": "Stockholm",
}


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "status": "approved",
    "approved_at": "2026-08-01T10:00:00Z",
    "due_date": "2026-08-20",
    "remaining_amount": 737.5,
    "currency": "SEK",
    "is_credit_note": False,
    "payment_reference": VALID_OCR,
    "supplier_invoice_number": "CD3014794407",
    **overrides,
  }


def evaluate(inv: dict[str, Any], supplier: dict[str, Any] = SUPPLIER, **options: Any) -> dict[str, Any]:
  return evaluate_invoice_for_batch(inv, supplier, {"today": TODAY, **options})


class TestEvaluateInvoiceForBatch:
  def test_accepts_every_payable_status_and_rejects_the_rest(self) -> None:
    for status in PAYABLE_SUPPLIER_INVOICE_STATUSES:
      assert evaluate(invoice(status=status))["eligible"] is True, status
    for status in ["paid", "disputed", "credited", "reversed"]:
      assert evaluate(invoice(status=status)) == {"eligible": False, "reason": "not_payable"}

  def test_excludes_an_invoice_its_stated_bank_details_hold_back_before_the_supplier_card_is_read(self) -> None:
    assert evaluate(invoice(payee_hold="payee_unconfirmed")) == {"eligible": False, "reason": "payee_unconfirmed"}
    # Even with an empty card, the reason a person acts on is the hold.
    assert evaluate(invoice(payee_hold="payee_rejected"), {**SUPPLIER, "bankgiro": None}) == {"eligible": False, "reason": "payee_rejected"}
    assert evaluate(invoice(payee_hold=None))["eligible"] is True

  def test_rejects_credit_notes_before_anything_else(self) -> None:
    assert evaluate(invoice(is_credit_note=True, status="paid")) == {"eligible": False, "reason": "credit_note"}

  def test_rejects_a_settled_remainder_at_the_epsilon_boundary(self) -> None:
    assert evaluate(invoice(remaining_amount=0.005)) == {"eligible": False, "reason": "nothing_remaining"}
    assert evaluate(invoice(remaining_amount=0.01))["eligible"] is True

  def test_excludes_an_invoice_the_supplier_debits_itself_which_a_payment_would_pay_twice(self) -> None:
    """crm#1463"""
    assert evaluate(invoice(auto_debit=True)) == {"eligible": False, "reason": "auto_debit"}
    assert evaluate(invoice(auto_debit=False))["eligible"] is True

  def test_rejects_foreign_currency(self) -> None:
    assert evaluate(invoice(currency="EUR")) == {"eligible": False, "reason": "foreign_currency"}

  def test_rejects_a_supplier_without_payment_details(self) -> None:
    result = evaluate(invoice(), {"bankgiro": None, "plusgiro": None, "bank_account": None})
    assert result == {"eligible": False, "reason": "payee_missing"}

  def test_rejects_a_supplier_with_an_invalid_bankgiro(self) -> None:
    assert evaluate(invoice(), {**SUPPLIER, "bankgiro": "1234-5678"}) == {"eligible": False, "reason": "payee_invalid"}

  def test_defaults_the_payment_date_to_the_due_date_when_it_is_in_the_future(self) -> None:
    assert evaluate(invoice(due_date="2026-08-20"))["defaults"]["payment_date"] == "2026-08-20"

  def test_pays_a_weekend_or_holiday_due_date_on_the_banking_day_before_it_never_after(self) -> None:
    """crm#1595: a bank pays a non-banking day on the next banking day, so a Saturday due date paid on Monday is late."""

    def due(due_date: str, today: str) -> str:
      return evaluate_invoice_for_batch(invoice(due_date=due_date), SUPPLIER, {"today": today})["defaults"]["payment_date"]

    assert due("2026-11-07", "2026-11-02") == "2026-11-06"  # Saturday: Friday
    assert due("2026-11-08", "2026-11-02") == "2026-11-06"  # Sunday: Friday
    assert due("2026-12-25", "2026-12-01") == "2026-12-23"  # juldagen: julafton is no banking day either
    assert due("2026-11-06", "2026-11-02") == "2026-11-06"  # a banking day stays
    assert due("2026-11-07", "2026-11-06") == "2026-11-06"  # its Friday is today: today
    assert due("2026-11-08", "2026-11-07") == "2026-11-07"  # its Friday has passed: today, as an overdue invoice

  def test_defaults_the_payment_date_to_today_when_the_due_date_has_passed(self) -> None:
    assert evaluate(invoice(due_date="2026-07-07", status="overdue"))["defaults"]["payment_date"] == TODAY

  def test_defaults_the_amount_to_the_rounded_remaining_amount(self) -> None:
    assert evaluate(invoice(remaining_amount=199.291))["defaults"]["amount"] == Decimal("199.29")

  def test_warns_on_an_un_attested_invoice_instead_of_blocking_it(self) -> None:
    assert "unattested" in evaluate(invoice(status="registered", approved_at=None))["warnings"]

  # crm#1141: kontantmetoden has no attest step, so "not attested" is every invoice there and the warning said nothing.
  def test_does_not_warn_on_an_un_attested_invoice_where_the_company_has_no_attest_step(self) -> None:
    for status in PAYABLE_SUPPLIER_INVOICE_STATUSES:
      result = evaluate(invoice(status=status, approved_at=None), company_attests=False)
      assert result["eligible"] is True, status
      assert result["warnings"] == [], status

  def test_warns_on_an_un_attested_invoice_where_the_company_attests_as_before(self) -> None:
    for status in PAYABLE_SUPPLIER_INVOICE_STATUSES:
      assert evaluate(invoice(status=status, approved_at=None), company_attests=True)["warnings"] == ["unattested"], status
    # An attested invoice carries no warning under either method.
    for company_attests in (True, False):
      assert evaluate(invoice(), company_attests=company_attests)["warnings"] == []

  def test_keeps_the_other_warnings_under_kontantmetoden(self) -> None:
    result = evaluate(
      invoice(status="registered", approved_at=None, payment_reference="1234568"),
      {**SUPPLIER, "city": None},
      company_attests=False,
      active_batch_id_by_invoice={"inv-1": "batch-9"},
    )
    assert result["warnings"] == ["already_batched", "ocr_invalid", "payee_city_missing"]

  def test_excludes_an_invoice_the_attest_policy_waits_on_and_only_that_one(self) -> None:
    waiting = invoice(status="registered", approved_at=None)
    assert evaluate(waiting, attest_blocked={"inv-1"}) == {"eligible": False, "reason": "attest_required"}
    assert "unattested" in evaluate(waiting, attest_blocked={"inv-2"})["warnings"]

  def test_warns_when_the_invoice_already_sits_in_an_active_batch(self) -> None:
    result = evaluate(invoice(), active_batch_id_by_invoice={"inv-1": "batch-9"})
    assert "already_batched" in result["warnings"]
    assert result["active_batch_id"] == "batch-9"

  def test_warns_on_an_invalid_ocr_and_falls_back_to_the_invoice_number(self) -> None:
    result = evaluate(invoice(payment_reference="1234568"))
    assert "ocr_invalid" in result["warnings"]
    assert result["reference"] == {"type": "invoice_number", "value": "CD3014794407"}

  def test_warns_when_the_supplier_has_no_town(self) -> None:
    assert "payee_city_missing" in evaluate(invoice(), {**SUPPLIER, "city": None})["warnings"]

  def test_carries_a_clean_ocr_through_as_the_structured_reference(self) -> None:
    result = evaluate(invoice())
    assert result["reference"] == {"type": "ocr", "value": VALID_OCR}
    assert result["warnings"] == []

  # crm#1039: a supplier invoice may lack the supplier's number.
  def test_pays_a_number_less_invoice_by_its_ocr(self) -> None:
    assert evaluate(invoice(supplier_invoice_number=None))["reference"] == {"type": "ocr", "value": VALID_OCR}

  def test_leaves_out_an_invoice_with_neither_a_valid_ocr_nor_a_number(self) -> None:
    for payment_reference in (None, "1234568"):
      result = evaluate(invoice(supplier_invoice_number=None, payment_reference=payment_reference))
      assert result == {"eligible": False, "reason": "reference_missing"}
