"""Port of src/lib/invoices/__tests__/pdf-template-quantity.test.ts: the quantity cell on the invoice PDF (crm#1480
follow-up). The unit follows the quantity ("2 dagar") and the quantity is written in the invoice's language, "1,5" beside
amounts written "1 500,00".
"""

from typing import Any

from api.invoices.pdf_parts import format_pdf_quantity
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import dom, element_leaves, pdf_props


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsultdag",
    "quantity": 1,
    "unit": "dag",
    "unit_price": 8000,
    "line_total": 8000,
    "vat_rate": 25,
    "vat_amount": 2000,
    "created_at": "2026-10-30T00:00:00Z",
    **overrides,
  }


def cells(item: dict[str, Any], language: str = "sv") -> list[str]:
  """Every element of the rendered invoice as the text it prints, its leaves joined."""
  p = pdf_props(make_invoice(id="inv-1", status="sent", invoice_number="1001", total=10000), make_customer(language=language), [item], make_company_settings())
  return ["".join(element_leaves(el)) for el in dom(p).iter() if isinstance(el.tag, str)]


class TestFormatPdfQuantity:
  def test_writes_a_swedish_decimal_comma_and_an_english_decimal_point(self) -> None:
    assert format_pdf_quantity(1.5, "sv") == "1,5"
    assert format_pdf_quantity(1.5, "en") == "1.5"
    assert format_pdf_quantity(0.25) == "0,25"

  def test_prints_a_whole_quantity_exactly_as_before(self) -> None:
    assert format_pdf_quantity(2, "sv") == "2"
    assert format_pdf_quantity(2, "en") == "2"

  def test_keeps_every_stored_decimal_and_groups_no_digits_so_the_column_keeps_its_width(self) -> None:
    assert format_pdf_quantity(1.333333, "sv") == "1,333333"
    assert format_pdf_quantity(12500, "sv") == "12500"
    assert format_pdf_quantity(1250.75, "sv") == "1250,75"

  def test_signs_a_credit_note_row_with_the_ascii_minus_a_standard_pdf_font_can_draw(self) -> None:
    assert format_pdf_quantity(-1.5, "sv") == "-1,5"
    assert "\u2212" not in format_pdf_quantity(-1.5, "sv")

  def test_prints_nothing_for_a_missing_quantity(self) -> None:
    # The TS's null and undefined are both None here.
    assert format_pdf_quantity(None, "sv") == ""
    assert format_pdf_quantity(None, "en") == ""


class TestQuantityCellOnTheInvoicePdf:
  def test_prints_a_fractional_swedish_quantity_with_a_comma_and_the_unit_in_the_plural(self) -> None:
    assert "1,5 dagar" in cells(row(quantity=1.5, line_total=12000))

  def test_prints_the_same_row_in_english_with_a_point(self) -> None:
    printed = cells(row(quantity=1.5, line_total=12000), "en")
    assert "1.5 days" in printed
    assert "1,5 days" not in printed

  def test_prints_whole_quantities_and_abbreviations_as_before(self) -> None:
    assert "2 dagar" in cells(row(quantity=2, line_total=16000))
    assert "1 dag" in cells(row(quantity=1))
    assert "7,5 tim" in cells(row(quantity=7.5, unit="tim", line_total=7500))

  def test_prints_a_credited_fractional_row_signed_with_the_comma(self) -> None:
    assert "-1,5 dagar" in cells(row(quantity=-1.5, line_total=-12000, vat_amount=-3000))
