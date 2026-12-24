"""Port of src/lib/invoices/__tests__/seller-vat-number.test.ts (3): has_required_seller_vat_number."""

from api.invoices.seller_vat_number import has_required_seller_vat_number

REAL_INVOICE = {"credited_invoice_id": None, "document_type": "invoice"}


class TestHasRequiredSellerVatNumber:
  def test_requires_a_vat_number_for_a_registered_company_issuing_a_real_invoice(self) -> None:
    assert has_required_seller_vat_number({"vat_registered": True, "vat_number": None}, REAL_INVOICE) is False
    assert has_required_seller_vat_number({"vat_registered": True, "vat_number": "   "}, REAL_INVOICE) is False
    assert has_required_seller_vat_number({"vat_registered": True, "vat_number": "SE556012579001"}, REAL_INVOICE) is True

  def test_does_not_require_a_vat_number_for_an_unregistered_company(self) -> None:
    assert has_required_seller_vat_number({"vat_registered": False, "vat_number": None}, REAL_INVOICE) is True

  def test_exempts_credit_notes_proformas_quotes_and_delivery_notes(self) -> None:
    broken = {"vat_registered": True, "vat_number": None}
    assert has_required_seller_vat_number(broken, {"credited_invoice_id": None, "total": -500, "document_type": "invoice"}) is True
    assert has_required_seller_vat_number(broken, {"credited_invoice_id": "inv-0", "document_type": "invoice"}) is True
    for document_type in ("proforma", "quote", "delivery_note"):
      assert has_required_seller_vat_number(broken, {"credited_invoice_id": None, "document_type": document_type}) is True
