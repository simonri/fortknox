"""Port of src/lib/invoices/__tests__/pdf-fonts-custom.test.ts (4 cases): an uploaded invoice font keeps every character
across invoices (crm#1763, the pdf-fonts.ts half of api.invoices.pdf_render_helpers).

In Accounted the uploaded file was registered as four faces that fontkit embedded as one font, so a glyph one document
drew in one face could lose its character in the next document of the same process: the printed total and the OCR number
lost their first digit. WeasyPrint reads the font from the document's own @font-face and subsets it per document, so
there is no cache to warm (no counterpart of warmGlyphCache); these cases hold that property. Every document goes
through a real render, read back with the app's own text-layer reader, in one process, as in production."""

import json
from html import escape
from pathlib import Path
from typing import Any

import pytest
from api.common import file_storage as file_storage_module
from api.common.pdf.render import html_to_pdf
from api.documents.read.pdf import read_pdf_text_layer
from api.invoices.pdf_parts import CUSTOM_INVOICE_FONT_RENDER_PREFIX, InvoiceBranding, format_pdf_amount
from api.invoices.pdf_render_helpers import prepare_invoice_font
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.payment_files import service as luhn
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_page_texts, squeeze_ws
from api.tests.invoicing.test_pdf_render_helpers import SOURCE_SANS, FontBucket

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def uploaded_font(monkeypatch: pytest.MonkeyPatch) -> None:
  """A TrueType font with composite Å, Ä, Ö and an "ff" ligature (a bundled one, read as if from the bucket)."""
  bucket = FontBucket(Path(SOURCE_SANS).read_bytes())
  monkeypatch.setattr(file_storage_module, "file_storage", lambda: bucket)


def company_with_uploaded_font(upload: int, **overrides: Any) -> dict[str, Any]:
  return make_company_settings(
    company_id="company-1", invoice_font_family="Custom", invoice_custom_font_path=f"company-1/invoice-font-{upload}.ttf", **overrides
  )


async def uploaded_face(company: dict[str, Any]) -> tuple[str, str]:
  branding, src = await prepare_invoice_font(company, InvoiceBranding(font_family="Custom"))
  assert branding.font_family is not None
  assert branding.font_family.startswith(CUSTOM_INVOICE_FONT_RENDER_PREFIX)
  assert src is not None
  return branding.font_family, src


async def draw(face: tuple[str, str], lines: list[tuple[str, int]]) -> str:
  """One document, one line per entry: (text, font weight), read back as text."""
  family, src = face
  body = "".join(f'<p style="font-weight: {weight}">{escape(line)}</p>' for line, weight in lines)
  style = f'@font-face {{ font-family: "{family}"; src: url("{src}"); }} body {{ font-family: "{family}"; }}'
  return " ".join(pdf_page_texts(html_to_pdf(f"<html><head><style>{style}</style></head><body>{body}</body></html>")))


class TestAnUploadedInvoiceFontAcrossDocuments:
  async def test_draws_every_glyph_in_bold_after_a_document_that_drew_it_only_in_the_regular_face(self) -> None:
    face = await uploaded_face(company_with_uploaded_font(1))
    # The digits, the letters and the "ff" ligature only in the regular face.
    await draw(face, [("KONTO", 700), ("Moms 25% 2026-11-09 3 7 Offert Org.nr Mattsson", 400)])

    lines = [("Faktura", 400), ("Mattsson Optik AB", 700), ("5 124,00 SEK", 700), ("OCR 10421", 700), ("Offert", 700), ("Org.nr 5566778899", 400)]
    assert await draw(face, lines) == "Faktura Mattsson Optik AB 5 124,00 SEK OCR 10421 Offert Org.nr 5566778899"

  async def test_draws_every_glyph_in_the_regular_face_after_a_document_that_drew_it_only_in_bold(self) -> None:
    face = await uploaded_face(company_with_uploaded_font(2))
    await draw(face, [("konto", 400), ("MOMS 2026-11-09 Offert Mattsson", 700)])

    assert await draw(face, [("MOMS 2026-11-09 Offert Mattsson", 400)]) == "MOMS 2026-11-09 Offert Mattsson"

  async def test_draws_plain_a_and_o_after_a_document_that_only_used_the_swedish_letters(self) -> None:
    face = await uploaded_face(company_with_uploaded_font(3))
    for weight in (400, 700):
      assert await draw(face, [("Öst Åre Älv", weight)]) == "Öst Åre Älv"
      assert await draw(face, [("Ordförande Anna Oxelösund", weight)]) == "Ordförande Anna Oxelösund"

  async def test_prints_the_amount_and_the_ocr_number_the_payment_qr_code_carries(self) -> None:
    company = company_with_uploaded_font(
      4,
      company_name="Testbolaget AB",
      org_number="5566778899",
      bankgiro="5050-1055",
      invoice_show_bankgiro=True,
      invoice_show_ocr=True,
      invoice_qr_mode="bank_app",
      ore_rounding=True,
    )
    # An earlier document in the same process: every digit only in the regular face.
    await draw(await uploaded_face(company), [("KONTO", 700), ("0123456789 Att betala Öresavrundning OCR/Referens Org.nr SEK", 400)])

    item = {
      "id": "item-1",
      "invoice_id": "invoice-1",
      "sort_order": 0,
      "line_type": "product",
      "description": "Konsulttimmar",
      "quantity": 1,
      "unit": "st",
      "unit_price": 4099,
      "line_total": 4099,
      "vat_rate": 25,
      "vat_amount": 1024.75,
      "discount_percent": 0,
      "created_at": "2026-11-01T00:00:00Z",
    }
    invoice = make_invoice(
      status="sent",
      invoice_number="1042",
      invoice_date="2026-11-02",
      due_date="2026-12-02",
      currency="SEK",
      subtotal=4099,
      vat_amount=1024.75,
      total=5123.75,
      ore_rounding=True,
    )
    rendered = await render_invoice_pdf_buffer(invoice=invoice, customer=make_customer(), items=[item], company=company)

    assert rendered.payment_qr.kind == "bank_app"
    assert rendered.payment_qr.payload is not None
    qr = json.loads(rendered.payment_qr.payload)
    assert (qr["due"], qr["iref"]) == (5124, luhn.generate_ocr_reference("1042"))

    text = squeeze_ws("\n".join(page.text for page in (await read_pdf_text_layer(rendered.buffer)).pages))
    amount = squeeze_ws(format_pdf_amount(qr["due"]))
    assert f"Att betala {amount} SEK" in text
    assert f"OCR/Referens {qr['iref']}" in text
    # The amount alone, as the payment area prints it under its label.
    assert f"Att betala {amount} SEK Förfallodatum" in text
