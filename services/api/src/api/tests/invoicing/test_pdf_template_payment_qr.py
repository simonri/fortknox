"""Port of src/lib/invoices/__tests__/pdf-template-payment-qr.test.ts: the invoice's ONE payment QR code on the PDF.

The render entry point resolves which code (api.invoices.payment_qr) and hands the template one `payment_qr`: a vector
path for the bank-app code, a PNG for Swish and the payment link. These pin how the template draws it: one 96pt code
in the payment area's right column with its caption, and the payment rows from the shared builder
(api.invoices.payment_rows) in the middle column, clear of the code.

The TS found the payment area by calling its react-pdf `render` callback; here it is the `payment-area` element of the
HTML and its laid-out box.
"""

from typing import Any

import pytest
from api.invoices.bank_payment_qr import BankPaymentQrSymbol
from api.invoices.payment_qr import InvoicePdfPaymentQr, resolve_invoice_payment_qr
from api.invoices.payment_rows import build_invoice_payment_rows
from api.invoices.pdf_parts import PAYMENT_AREA_HEIGHT_PT, PAYMENT_QR_PT
from api.invoices.pdf_template import qr_path_in_points
from api.invoices.render_invoice_pdf import build_invoice_payment_qr_image
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import (
  PX_TO_PT,
  by_class,
  classes,
  dom,
  element_leaves,
  lay_out,
  local_name,
  pdf_page_texts,
  pdf_props,
  placed_texts,
  render,
  walk,
)

ITEMS = [
  {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimmar",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "created_at": "2026-01-15T00:00:00Z",
  }
]


def qr_company(**overrides: Any) -> dict[str, Any]:
  return make_company_settings(
    **{"company_name": "Testbolaget AB", "org_number": "5566778899", "bankgiro": "5050-1055", "swish": "1234567890", "invoice_show_swish": True, **overrides}
  )


def sent_invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "sent",
      "invoice_number": "10234",
      "invoice_date": "2026-10-01",
      "due_date": "2026-10-31",
      "subtotal": 10000,
      "vat_amount": 2500,
      "total": 12500,
      "remaining_amount": 12500,
      **overrides,
    }
  )


def qr_for(invoice: dict[str, Any], company: dict[str, Any], customer: dict[str, Any], lang: str = "sv") -> InvoicePdfPaymentQr | None:
  """The code the render entry point would hand the template."""
  return build_invoice_payment_qr_image(resolve_invoice_payment_qr(invoice=invoice, company=company, customer=customer, lang=lang))


def props(invoice: dict[str, Any], company: dict[str, Any], payment_qr: InvoicePdfPaymentQr | None = None, customer: dict[str, Any] | None = None) -> Any:
  return pdf_props(invoice, customer or make_customer(language="sv"), ITEMS, company, payment_qr=payment_qr)


def payment_area(p: Any) -> Any:
  [area] = by_class(dom(p), "payment-area")
  return area


def codes(p: Any) -> list[Any]:
  """Every drawn code in the area: an svg or an img of the code's slot."""
  return [el for el in payment_area(p).iter() if local_name(el) in ("svg", "img") and "qr-box" in (el.get("class") or "").split()]


business = make_customer(language="sv", customer_type="swedish_business")
private_person = make_customer(language="sv", customer_type="individual")


class TestTheOnePaymentQrCode:
  def test_draws_no_code_and_leaves_the_slot_empty_without_one(self) -> None:
    p = props(sent_invoice(), qr_company())
    assert codes(p) == []
    assert [el for el in dom(p).iter() if local_name(el) == "path"] == []
    assert "Skanna" not in "\n".join(element_leaves(payment_area(p)))

  def test_draws_the_bank_app_code_as_a_vector_path_on_a_white_square_scaled_to_96pt_with_its_caption(self) -> None:
    payment_qr = qr_for(sent_invoice(), qr_company(), business)
    assert payment_qr is not None and payment_qr.kind == "bank_app"
    p = props(sent_invoice(), qr_company(), payment_qr)
    root = dom(p)
    paths = [el for el in root.iter() if local_name(el) == "path"]
    assert len(paths) == 1
    assert paths[0].get("d") == qr_path_in_points(payment_qr.vector)
    square = next(el for el in payment_area(p).iter() if local_name(el) == "rect")
    assert (square.get("width"), square.get("height"), square.get("fill")) == (str(PAYMENT_QR_PT), str(PAYMENT_QR_PT), "#ffffff")
    assert "Skanna med din bankapp" in "\n".join(element_leaves(root))

  def test_draws_a_swish_code_as_an_image_with_its_caption(self) -> None:
    payment_qr = qr_for(sent_invoice(), qr_company(), private_person)
    assert payment_qr is not None and payment_qr.kind == "swish"
    p = props(sent_invoice(), qr_company(), payment_qr, private_person)
    images = [el for el in payment_area(p).iter() if local_name(el) == "img"]
    assert len(images) == 1
    assert images[0].get("src") == payment_qr.image_data_url
    # The image fills the 96pt slot.
    [box] = [b for page in lay_out(p) for b in walk(page) if getattr(b, "element", None) is not None and local_name(b.element) == "img"]
    assert (round(box.width * PX_TO_PT, 3), round(box.height * PX_TO_PT, 3)) == (PAYMENT_QR_PT, PAYMENT_QR_PT)
    assert "Skanna för att betala med Swish" in "\n".join(element_leaves(dom(p)))

  def test_draws_no_code_for_a_company_with_only_a_bank_account_and_prints_the_account_as_text(self) -> None:
    bank_only = qr_company(
      bankgiro=None, swish=None, bank_name="Handelsbanken", clearing_number="6000", account_number="658159712", iban="SE4560000000000658159712"
    )
    resolved = resolve_invoice_payment_qr(invoice=sent_invoice(), company=bank_only, customer=business, lang="sv")
    assert (resolved.kind, resolved.mode, resolved.reason) == (None, "auto", "bank_account_only")
    payment_qr = qr_for(sent_invoice(), bank_only, business)
    assert payment_qr is None
    p = props(sent_invoice(), bank_only, payment_qr)
    assert codes(p) == []
    assert [el for el in dom(p).iter() if local_name(el) == "path"] == []
    texts = element_leaves(payment_area(p))
    assert "Skanna med din bankapp" not in "\n".join(texts)
    # The page still tells the payer where to pay: the account, the IBAN and the invoice number as the message.
    assert "Handelsbanken, 6000-658159712" in texts
    assert "SE45 6000 0000 0006 5815 9712" in "\n".join(texts)
    assert "Meddelande" in texts

  def test_prints_exactly_one_code_whatever_its_kind(self) -> None:
    for customer in (business, private_person):
      payment_qr = qr_for(sent_invoice(), qr_company(), customer)
      assert len(codes(props(sent_invoice(), qr_company(), payment_qr, customer))) == 1


class TestQrPathInPoints:
  def test_scales_every_coordinate_and_length_of_the_module_path_to_the_96pt_slot(self) -> None:
    # A 32-module grid: three points per module.
    assert qr_path_in_points(BankPaymentQrSymbol(size=32, path="M4 4h3v1h-3zM10 12h1v1h-1z")) == "M12 12h9v3h-9zM30 36h3v3h-3z"


class TestPaymentRowsComeFromTheSharedBuilder:
  def test_prints_the_builder_rows_in_order_the_reference_last_with_the_due_date_beside_the_amount(self) -> None:
    company = qr_company(bank_name="SEB", clearing_number="5000", account_number="1234567", invoice_show_swish=False)
    invoice = sent_invoice(payment_link_url="https://pay.example.test/x")
    p = props(invoice, company)
    area = payment_area(p)
    texts = element_leaves(area)
    expected = build_invoice_payment_rows(company=company, invoice=invoice, lang="sv")
    assert [row.key for row in expected] == ["bankgiro", "bank_account", "payment_link", "ocr"]
    positions = [texts.index(row.label.removesuffix(":")) if row.label.removesuffix(":") in texts else -1 for row in expected]
    assert all(at > -1 for at in positions)
    assert positions == sorted(positions)
    for row in expected:
      if row.key != "payment_link":
        assert row.value in texts
    # The payment link prints short, and links to the full URL.
    [link] = [el for el in area.iter() if local_name(el) == "a"]
    assert link.get("href") == "https://pay.example.test/x"
    assert element_leaves(link) == ["pay.example.test/x"]
    # In the page's ink, underlined.
    placed = {t.text: t.box.style for t in placed_texts(lay_out(p))}
    assert "underline" in placed["pay.example.test/x"]["text_decoration_line"]
    assert placed["pay.example.test/x"]["color"] == placed["5050-1055"]["color"]
    # The due date belongs to the amount, left of the rows.
    assert "Förfallodatum" in texts
    assert texts.index("Förfallodatum") < texts.index("Bankgiro")
    # One reference row: the invoice number is not repeated as its own row.
    assert "Fakturanummer" not in texts

  def test_prints_meddelande_with_the_invoice_number_when_no_giro_prints(self) -> None:
    company = qr_company(bankgiro=None, iban="SE4550000000058398257466", bic="ESSESESS")
    texts = element_leaves(payment_area(props(sent_invoice(), company)))
    assert "Meddelande" in texts
    assert "10234" in texts
    assert "OCR/Referens" not in texts


LONG_VALUES = qr_company(
  bank_name="Svenska Handelsbanken AB (publ), kontoret vid Stora torget i Norrköping", clearing_number="6789", account_number="123 456 789 012 345"
)
LONG_LINK = sent_invoice(payment_link_url="https://pay.example.test/checkout/session/abcdefghijklmnopqrstuvwxyz0123")


class TestPaymentQrGeometry:
  """The code and the rows share one fixed-height area, so the code must fit inside it and the rows must end before
  the code's column."""

  @pytest.mark.parametrize(("kind", "customer_type"), [("bank_app", "swedish_business"), ("swish", "individual")])
  def test_keeps_the_code_and_its_caption_inside_the_area_and_every_payment_row_clear_of_it(self, kind: str, customer_type: str) -> None:
    payment_qr = qr_for(LONG_LINK, LONG_VALUES, make_customer(customer_type=customer_type))
    assert payment_qr is not None and payment_qr.kind == kind
    pages = lay_out(props(LONG_LINK, LONG_VALUES, payment_qr))
    assert len(pages) == 1
    [area] = [b for b in walk(pages[0]) if "payment-area" in classes(b)]
    area_top = (area.position_y + area.margin_top) * PX_TO_PT
    assert abs(area.border_height() * PX_TO_PT - PAYMENT_AREA_HEIGHT_PT) < 0.5
    [code] = [b for b in walk(area) if "qr-box" in classes(b)]
    assert abs(code.width * PX_TO_PT - PAYMENT_QR_PT) < 0.5 and abs(code.height * PX_TO_PT - PAYMENT_QR_PT) < 0.5
    code_left = code.position_x * PX_TO_PT
    texts = placed_texts([area])
    for placed in texts:
      assert placed.bottom - area_top <= PAYMENT_AREA_HEIGHT_PT + 0.5, f"{placed.text[:30]!r} spills out of the payment area"
    assert any(placed.text.startswith("Skanna") for placed in texts)

    rows = [placed for placed in texts if placed.left < code_left and not placed.text.startswith("Skanna")]
    assert len(rows) > 3
    for placed in rows:
      assert placed.ink_right <= code_left, f"{placed.text[:40]!r} runs into the QR column"

  def test_prints_the_payment_link_text_in_the_real_pdf_not_only_the_link_box(self) -> None:
    [page] = pdf_page_texts(render(props(sent_invoice(payment_link_url="https://pay.example.test/x"), qr_company())))
    assert "Betala online" in page
    assert "pay.example.test/x" in page

  def test_renders_a_real_pdf_with_the_bank_app_code_drawn_as_a_vector_path(self) -> None:
    payment_qr = qr_for(sent_invoice(), qr_company(), make_customer())
    assert render(props(sent_invoice(), qr_company(), payment_qr))[:5] == b"%PDF-"

  def test_renders_a_real_pdf_without_a_code_for_a_company_that_has_only_a_bank_account(self) -> None:
    bank_only = qr_company(bankgiro=None, swish=None, clearing_number="8169-5", account_number="9139876057")
    payment_qr = qr_for(sent_invoice(), bank_only, make_customer())
    assert payment_qr is None
    p = props(sent_invoice(), bank_only, payment_qr)
    pages = lay_out(p)
    assert len(pages) == 1
    [area] = [b for b in walk(pages[0]) if "payment-area" in classes(b)]
    # No box of the code's size.
    assert [
      b
      for b in walk(area)
      if all(isinstance(size, (int, float)) and abs(size * PX_TO_PT - PAYMENT_QR_PT) < 0.5 for size in (getattr(b, "width", None), getattr(b, "height", None)))
    ] == []
    assert render(p)[:5] == b"%PDF-"


class TestAutogiroInvoice:
  invoice = sent_invoice(autogiro_payer_number="556677", payment_link_url="https://pay.example.test/x")

  def test_draws_no_code_and_prints_the_autogiro_heading_the_sentence_and_the_payer_number_instead_of_payment_rows(self) -> None:
    payment_qr = qr_for(self.invoice, qr_company(), business)
    assert payment_qr is None
    p = props(self.invoice, qr_company(), payment_qr)
    assert codes(p) == []
    texts = element_leaves(payment_area(p))
    heading = texts.index("Autogiro")
    sentence = texts.index("Beloppet dras från ditt konto via Autogiro på förfallodagen.")
    assert heading < sentence < texts.index("Betalarnummer")
    assert "556677" in texts
    # The amount and the due date still print.
    assert "Att betala" in texts
    assert "Förfallodatum" in texts
    for manual in ("Bankgiro", "OCR/Referens", "Meddelande", "Betala online", "Swish"):
      assert manual not in texts, manual
    assert "Skanna" not in "\n".join(texts)

  def test_fits_the_block_inside_the_fixed_payment_area_and_the_real_pdf_carries_the_words(self) -> None:
    p = props(self.invoice, qr_company())
    pages = lay_out(p)
    assert len(pages) == 1
    [area] = [b for b in walk(pages[0]) if "payment-area" in classes(b)]
    area_top = (area.position_y + area.margin_top) * PX_TO_PT
    for placed in placed_texts([area]):
      assert placed.bottom - area_top <= PAYMENT_AREA_HEIGHT_PT + 0.5, f"{placed.text[:30]!r} spills out of the payment area"
    [page] = pdf_page_texts(render(p))
    assert "Autogiro" in page
    assert "556677" in page
    assert "5050-1055" not in page
