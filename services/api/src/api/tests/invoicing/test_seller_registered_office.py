"""Port of src/lib/invoices/__tests__/seller-registered-office.test.ts (crm#1604), the helper and the PDF footer (8 of 12):
an aktiebolag that has set its säte prints it next to the org.nr, in the document language; an invoice never falls back to
the postal town, and an enskild firma prints none. The e-mail footers (4) are TestEmailFootersPrintSate in
tests/platform/test_mail_invoice_templates.py."""

from typing import Any

from api.invoices.seller_registered_office import seller_registered_office
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, tree_text

ITEM = {
  "id": "item-1",
  "invoice_id": "inv-1",
  "sort_order": 0,
  "line_type": "product",
  "description": "Konsulttjänst",
  "quantity": 1,
  "unit": "st",
  "unit_price": 1000,
  "line_total": 1000,
  "vat_rate": 25,
  "vat_amount": 250,
  "created_at": "2026-11-02T00:00:00Z",
}


def ab(**overrides: Any) -> dict[str, Any]:
  return make_company_settings(
    **{
      "entity_type": "aktiebolag",
      "company_name": "Exempel AB",
      "org_number": "5566778899",
      "vat_registered": True,
      "vat_number": "SE556677889901",
      "f_skatt": True,
      "city": "Solna",
      "registered_office": "Stockholm",
      **overrides,
    }
  )


def pdf_text(company: dict[str, Any], language: str = "sv", **invoice: Any) -> str:
  row = make_invoice(
    **{
      "id": "inv-1",
      "invoice_number": "1001",
      "status": "sent",
      "currency": "SEK",
      "subtotal": 1000,
      "vat_rate": 25,
      "vat_amount": 250,
      "total": 1250,
      **invoice,
    }
  )
  customer = make_customer(language=language, country="SE", customer_type="swedish_business")
  # The footer keeps each statutory part whole with no-break spaces.
  return tree_text(pdf_props(row, customer, [ITEM], company)).replace("\u00a0", " ")


class TestSellerRegisteredOffice:
  def test_returns_the_stored_sate_of_a_legal_person_trimmed(self) -> None:
    assert seller_registered_office(ab(registered_office="  Stockholm ")) == "Stockholm"
    assert seller_registered_office(ab(entity_type="ekonomisk_forening")) == "Stockholm"

  def test_never_falls_back_to_the_postal_town_when_no_sate_is_set(self) -> None:
    assert seller_registered_office(ab(registered_office=None)) is None
    assert seller_registered_office(ab(registered_office="   ")) is None
    assert seller_registered_office({k: v for k, v in ab().items() if k != "registered_office"}) is None

  def test_returns_none_for_an_enskild_firma_even_with_a_stored_value(self) -> None:
    assert seller_registered_office(ab(entity_type="enskild_firma")) is None


class TestInvoicePdfFooterPrintsSate:
  def test_prints_sate_after_the_org_nr_on_a_swedish_invoice(self) -> None:
    assert "Org.nr 556677-8899 · Säte Stockholm · Momsreg.nr SE556677889901" in pdf_text(ab())

  def test_prints_registered_office_on_an_english_invoice(self) -> None:
    assert "Registered office Stockholm" in pdf_text(ab(), "en")

  def test_prints_it_on_a_credit_note_too(self) -> None:
    assert "Säte Stockholm" in pdf_text(ab(), credited_invoice_id="inv-0", total=-1250, subtotal=-1000, vat_amount=-250)

  def test_prints_no_sate_and_not_the_postal_town_as_sate_when_none_is_set(self) -> None:
    text = pdf_text(ab(registered_office=None))
    assert "Säte" not in text
    assert "Org.nr 556677-8899 · Momsreg.nr SE556677889901" in text

  def test_prints_no_sate_for_an_enskild_firma(self) -> None:
    assert "Säte" not in pdf_text(ab(entity_type="enskild_firma", org_number="199001011234"))
