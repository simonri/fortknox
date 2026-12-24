"""Port of src/lib/invoices/__tests__/amount-due.test.ts (13 cases): what an invoice still asks the customer to pay,
the one figure the PDF payment box and every payment QR (Swish, payment link, bank app) share."""

from decimal import Decimal

from api.invoices.amount_due import invoice_amount_due, is_invoice_payable_status, partly_paid_remainder
from api.tests.fixtures.accounted_rows import make_invoice

COMPANY = {"ore_rounding": True}


class TestIsInvoicePayableStatus:
  def test_is_true_for_a_real_invoice_that_is_a_draft_sent_overdue_or_partly_paid(self) -> None:
    for status in ("draft", "sent", "overdue", "partially_paid"):
      assert is_invoice_payable_status(make_invoice(status=status)) is True, status

  def test_is_false_once_the_invoice_is_paid_cancelled_or_credited(self) -> None:
    for status in ("paid", "cancelled", "credited"):
      assert is_invoice_payable_status(make_invoice(status=status)) is False, status

  def test_is_false_for_a_credit_note_whatever_its_status(self) -> None:
    assert is_invoice_payable_status(make_invoice(status="sent", credited_invoice_id="inv-orig")) is False

  def test_is_false_for_documents_that_are_not_payment_requests(self) -> None:
    for document_type in ("proforma", "quote", "delivery_note"):
      assert is_invoice_payable_status(make_invoice(status="sent", document_type=document_type)) is False, document_type

  def test_treats_a_missing_status_or_document_type_as_a_payable_invoice(self) -> None:
    assert is_invoice_payable_status({}) is True
    assert is_invoice_payable_status({"status": None, "document_type": None, "credited_invoice_id": None}) is True


class TestInvoiceAmountDue:
  def test_is_att_betala_on_an_unpaid_invoice(self) -> None:
    assert invoice_amount_due(make_invoice(status="sent", total=12500), COMPANY) == 12500

  def test_applies_oresavrundning_then_the_rot_rut_deduction_like_the_pdf_totals_block(self) -> None:
    assert invoice_amount_due(make_invoice(status="sent", total=Decimal("1250.49")), COMPANY) == 1250
    assert invoice_amount_due(make_invoice(status="sent", total=Decimal("1250.49")), {"ore_rounding": False}) == 1250.49
    assert invoice_amount_due(make_invoice(status="sent", total=Decimal("1250.49"), deduction_total=625), COMPANY) == 625

  def test_is_the_remainder_on_a_partly_paid_invoice(self) -> None:
    partly = make_invoice(status="partially_paid", total=12500, paid_amount=5000, remaining_amount=7500)
    assert invoice_amount_due(partly, COMPANY) == 7500

  def test_falls_back_to_att_betala_minus_what_was_paid_when_the_row_has_no_remaining_amount(self) -> None:
    partly = make_invoice(status="partially_paid", total=12500, deduction_total=2500, paid_amount=Decimal("4000.1"), remaining_amount=None)
    assert invoice_amount_due(partly, COMPANY) == 5999.9

  def test_is_0_once_nothing_is_asked_for(self) -> None:
    assert invoice_amount_due(make_invoice(status="paid", paid_amount=12500, remaining_amount=0), COMPANY) == 0
    assert invoice_amount_due(make_invoice(status="cancelled"), COMPANY) == 0
    assert invoice_amount_due(make_invoice(status="credited"), COMPANY) == 0
    assert invoice_amount_due(make_invoice(status="sent", credited_invoice_id="inv-orig", total=-12500), COMPANY) == 0
    for document_type in ("proforma", "quote", "delivery_note"):
      assert invoice_amount_due(make_invoice(status="sent", document_type=document_type), COMPANY) == 0

  def test_is_0_when_a_deduction_covers_the_whole_invoice_and_never_negative(self) -> None:
    assert invoice_amount_due(make_invoice(status="sent", total=1250, deduction_total=1250), COMPANY) == 0
    assert invoice_amount_due(make_invoice(status="sent", total=-100), COMPANY) == 0


class TestPartlyPaidRemainder:
  def test_prefers_the_ledger_figure_floors_at_zero_and_rounds_to_ore(self) -> None:
    assert partly_paid_remainder({"paid_amount": 100, "remaining_amount": Decimal("250.004")}, 1000) == 250
    assert partly_paid_remainder({"paid_amount": 100, "remaining_amount": -5}, 1000) == 0
    assert partly_paid_remainder({"paid_amount": 1200, "remaining_amount": None}, 1000) == 0
    assert partly_paid_remainder({"paid_amount": None, "remaining_amount": None}, 1000) == 1000


class TestACreditNoteImportedWithoutALink:
  def test_asks_for_no_payment_a_draft_included(self) -> None:
    for status in ("draft", "sent", "overdue"):
      imported = make_invoice(status=status, total=-500, credited_invoice_id=None)
      assert is_invoice_payable_status(imported) is False, status
      assert invoice_amount_due(imported, COMPANY) == 0, status
