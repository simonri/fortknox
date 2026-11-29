"""Port of src/lib/invoices/__tests__/pdf-template-logo.test.ts: where the company logo lands in the invoice header.

The logo box is the full logo slot of the identity band (LOGO_SLOT_WIDTH_PT x LOGO_SLOT_HEIGHT_PT), and the image is
scaled to fit inside it (object-fit: contain). Centred, a near-square logo scaled down to the slot's height would be
indented by half the leftover width; the template anchors the image top-left, so every aspect ratio starts at the
margin. As in the TS, the placement is read from the rendered PDF (here pypdfium2's image object, the TS parsed the
placement matrix out of the content stream), so it fails if the anchoring regresses.
"""

import base64
import io

import pypdfium2
import pypdfium2.raw as pdfium_c
from api.invoices.pdf_parts import LOGO_SLOT_WIDTH_PT
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, render
from PIL import Image

# The page uses a 40pt left margin; a left-anchored logo starts exactly there.
PAGE_MARGIN_PT = 40


def logo_data_url(width: int, height: int) -> str:
  out = io.BytesIO()
  Image.new("RGB", (width, height), (20, 80, 160)).save(out, format="PNG")
  return f"data:image/png;base64,{base64.b64encode(out.getvalue()).decode()}"


def first_image_placement(pdf: bytes) -> tuple[float, float]:
  """(x, width) of the first image drawn on the first page, in points."""
  doc = pypdfium2.PdfDocument(pdf)
  try:
    for obj in doc[0].get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
      left, _bottom, right, _top = obj.get_bounds()
      return left, right - left
  finally:
    doc.close()
  raise AssertionError("no image draw found in the rendered PDF")


def render_with_logo(width: int, height: int) -> bytes:
  company = make_company_settings(logo_url=logo_data_url(width, height), invoice_show_logo=True)
  invoice = make_invoice(status="sent", invoice_number="2026-0001")
  items = [
    {
      "id": "item-1",
      "invoice_id": invoice["id"],
      "sort_order": 0,
      "line_type": "product",
      "description": "Consulting",
      "quantity": 1,
      "unit": "st",
      "unit_price": 1000,
      "line_total": 1000,
      "vat_rate": 25,
      "vat_amount": 250,
      "created_at": "2026-01-15T00:00:00Z",
    }
  ]
  return render(pdf_props(invoice, make_customer(), items, company))


class TestLogoPlacement:
  def test_starts_a_wide_banner_logo_at_the_left_margin(self) -> None:
    x, width = first_image_placement(render_with_logo(600, 160))
    assert abs(x - PAGE_MARGIN_PT) < 0.05
    # Scaled into the slot, never cropped by it.
    assert width <= LOGO_SLOT_WIDTH_PT + 0.5
    assert width > LOGO_SLOT_WIDTH_PT - 1

  def test_starts_a_near_square_logo_at_the_left_margin_too(self) -> None:
    # Scaled into the logo slot this logo is far narrower than the slot, so centred it would print well in from the
    # margin.
    x, width = first_image_placement(render_with_logo(1500, 1024))
    assert width < 200
    assert abs(x - PAGE_MARGIN_PT) < 0.05
