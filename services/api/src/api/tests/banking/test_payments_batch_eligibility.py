"""Port of src/lib/payments/__tests__/batch-eligibility.test.ts (14 cases): evaluateInvoiceForBatch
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

  def test_rejects_credit_notes_before_anything_else(self) -> None:
    assert evaluate(invoice(is_credit_note=True, status="paid")) == {"eligible": False, "reason": "credit_note"}

  def test_rejects_a_settled_remainder_at_the_epsilon_boundary(self) -> None:
    assert evaluate(invoice(remaining_amount=0.005)) == {"eligible": False, "reason": "nothing_remaining"}
    assert evaluate(invoice(remaining_amount=0.01))["eligible"] is True

  def test_rejects_foreign_currency(self) -> None:
    assert evaluate(invoice(currency="EUR")) == {"eligible": False, "reason": "foreign_currency"}

  def test_rejects_a_supplier_without_payment_details(self) -> None:
    result = evaluate(invoice(), {"bankgiro": None, "plusgiro": None, "bank_account": None})
    assert result == {"eligible": False, "reason": "payee_missing"}

  def test_rejects_a_supplier_with_an_invalid_bankgiro(self) -> None:
    assert evaluate(invoice(), {**SUPPLIER, "bankgiro": "1234-5678"}) == {"eligible": False, "reason": "payee_invalid"}

  def test_defaults_the_payment_date_to_the_due_date_when_it_is_in_the_future(self) -> None:
    assert evaluate(invoice(due_date="2026-08-20"))["defaults"]["payment_date"] == "2026-08-20"

  def test_defaults_the_payment_date_to_today_when_the_due_date_has_passed(self) -> None:
    assert evaluate(invoice(due_date="2026-07-07", status="overdue"))["defaults"]["payment_date"] == TODAY

  def test_defaults_the_amount_to_the_rounded_remaining_amount(self) -> None:
    assert evaluate(invoice(remaining_amount=199.291))["defaults"]["amount"] == Decimal("199.29")

  def test_warns_on_an_un_attested_invoice_instead_of_blocking_it(self) -> None:
    assert "unattested" in evaluate(invoice(status="registered", approved_at=None))["warnings"]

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
