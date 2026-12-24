"""Port of src/lib/transactions/__tests__/invoice-document-refusal.test.ts (6)."""

import pytest
from api.transactions.invoice_document_refusal import has_active_credit_note, invoice_document_refusal


class TestInvoiceDocumentRefusal:
  def test_lets_a_faktura_with_no_credit_note_through(self) -> None:
    assert invoice_document_refusal({"document_type": "invoice", "credited_invoice_id": None, "credit_notes": []}) is None
    assert invoice_document_refusal({}) is None

  @pytest.mark.parametrize("document_type", ["proforma", "quote", "delivery_note"])
  def test_refuses_a_document_that_carries_no_receivable(self, document_type: str) -> None:
    assert invoice_document_refusal({"document_type": document_type}) == {
      "code": "MATCH_INVOICE_NOT_INVOICE_TYPE",
      "details": {"documentType": document_type},
    }

  def test_refuses_a_credit_note(self) -> None:
    assert invoice_document_refusal({"credited_invoice_id": "inv-1"}) == {"code": "MATCH_INVOICE_CREDIT_NOTE"}

  def test_refuses_an_original_with_an_active_credit_note_a_draft_included(self) -> None:
    assert invoice_document_refusal({"credit_notes": [{"status": "draft", "creation_complete": True}]}) == {
      "code": "MATCH_INVOICE_CREDIT_NOTE",
      "details": {"reason": "active_credit_note"},
    }

  def test_refuses_a_credit_note_imported_without_a_link_by_the_one_identity(self) -> None:
    unlinked = {"document_type": "invoice", "credited_invoice_id": None, "total": -500}
    assert invoice_document_refusal(unlinked) == {"code": "MATCH_INVOICE_CREDIT_NOTE"}


class TestHasActiveCreditNote:
  def test_does_not_count_a_cancelled_or_half_created_credit_note(self) -> None:
    assert has_active_credit_note({"credit_notes": [{"status": "cancelled", "creation_complete": True}]}) is False
    assert has_active_credit_note({"credit_notes": [{"status": "draft", "creation_complete": False}]}) is False
    assert has_active_credit_note({"credit_notes": None}) is False
