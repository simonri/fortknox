"""Port of src/lib/invoices/__tests__/pdf-template-your-reference.test.ts: Er referens on the invoice PDF (crm#1200).

A customer's Fakturareferens is copied into invoices.your_reference when the invoice is written, and the PDF prints it
from the invoice. It never reads the customer card, so an issued invoice keeps printing what it was issued with after the
card changes, and the card alone prints nothing.
"""

from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, tree_text

ITEM = {
  "id": "item-0",
  "invoice_id": "inv-1",
  "sort_order": 0,
  "line_type": "product",
  "description": "Konsulttimme",
  "quantity": 2,
  "unit": "tim",
  "unit_price": 1000,
  "line_total": 2000,
  "vat_rate": 25,
  "vat_amount": 500,
  "created_at": "2026-10-15T00:00:00Z",
}


def render_text(your_reference: str | None, language: str = "sv") -> str:
  invoice = make_invoice(id="inv-1", status="sent", invoice_number="1001", total=2500, your_reference=your_reference)
  return tree_text(pdf_props(invoice, make_customer(language=language, invoice_reference="KST 5520"), [ITEM], make_company_settings()))


class TestYourReferenceOnTheInvoicePdf:
  def test_prints_the_reference_the_invoice_carries_as_er_referens_not_the_card_value(self) -> None:
    text = render_text("KST 4410")
    assert "Er referens:" in text
    assert "KST 4410" in text
    assert "KST 5520" not in text

  def test_labels_it_your_reference_on_an_english_language_invoice(self) -> None:
    text = render_text("KST 4410", "en")
    assert "Your reference:" in text
    assert "KST 4410" in text

  def test_prints_no_er_referens_line_for_an_invoice_without_one_whatever_the_card_says(self) -> None:
    text = render_text(None)
    assert "Er referens" not in text
    assert "KST 5520" not in text
