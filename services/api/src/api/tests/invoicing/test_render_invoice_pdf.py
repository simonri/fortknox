"""Ports of src/lib/invoices/__tests__/render-invoice-pdf.test.ts (17) and render-invoice-pdf-callers.test.ts (2).

The one invoice render entry point (api.invoices.render_invoice_pdf): the payee is applied before the QR is resolved,
the resolved code reaches the template as ONE image (PNG with a 4-module quiet zone, or a vector path for the bank-app
code), and a document that asks for no payment gets none. The TS mocked react-pdf and InvoicePDF (here `render_spy`,
the template's props recorded) and replaced prepareInvoicePdfRender with the real payee resolution minus the logo and
fonts; here the real prepare_invoice_pdf_render runs (no logo_url, the default font: nothing fetched) and is recorded.
"""

import base64
import io
import re
from pathlib import Path
from typing import Any

import pytest
from api.invoices import pdf_template
from api.invoices import render_invoice_pdf as render_module
from api.invoices.payment_qr import ResolvedInvoicePaymentQr
from api.invoices.qr_code import QrDataTooLongError
from api.invoices.render_invoice_pdf import build_invoice_payment_qr_image, count_pdf_pages, render_invoice_pdf_buffer
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.conftest import RenderSpy


def company(**overrides: Any) -> dict[str, Any]:
  return make_company_settings(
    **{
      "company_name": "Testbolaget AB",
      "org_number": "5566778899",
      "bankgiro": "5050-1055",
      "swish": "1234567890",
      "invoice_show_swish": True,
      "invoice_qr_mode": "auto",
      **overrides,
    }
  )


def sent_invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(**{"status": "sent", "invoice_number": "10234", **overrides})


class Prepare:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, Any, dict[str, Any]]] = []


@pytest.fixture
def prepare(monkeypatch: pytest.MonkeyPatch) -> Prepare:
  recorder = Prepare()
  real = render_module.prepare_invoice_pdf_render

  async def recorded(company_: Any, currency: Any = None, **options: Any) -> Any:
    recorder.calls.append((company_, currency, options))
    return await real(company_, currency, **options)

  monkeypatch.setattr(render_module, "prepare_invoice_pdf_render", recorded)
  return recorder


@pytest.fixture
def spy(render_spy: RenderSpy) -> RenderSpy:
  render_spy.buffer = b"%PDF-"
  return render_spy


async def render(**kwargs: Any) -> Any:
  return await render_invoice_pdf_buffer(**{"items": [], "company": company(), "customer": make_customer(), "invoice": sent_invoice(), **kwargs})


@pytest.mark.asyncio
class TestRenderInvoicePdfBuffer:
  async def test_renders_through_invoice_pdf_with_the_payee_applied_company_and_returns_the_buffer(self, spy: RenderSpy, prepare: Prepare) -> None:
    result = await render()
    assert result.buffer == b"%PDF-"
    assert len(spy.calls) == 1
    assert spy.last.company["bankgiro"] == "5050-1055"
    assert spy.last.branding.font_family == "Helvetica"

  async def test_draws_the_bank_app_code_as_a_vector_path_with_its_caption_for_a_business_customer(self, spy: RenderSpy, prepare: Prepare) -> None:
    result = await render(customer=make_customer(customer_type="swedish_business"))
    assert result.payment_qr.kind == "bank_app"
    qr = spy.last.payment_qr
    assert (qr.kind, qr.caption) == ("bank_app", "Skanna med din bankapp")
    assert re.match(r"^M\d+ \d+h\d+v1h-\d+z", qr.vector.path)
    assert qr.vector.size > 21

  async def test_draws_swish_for_a_private_customer_as_a_png_with_a_4_module_quiet_zone(
    self, spy: RenderSpy, prepare: Prepare, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from PIL import Image

    payloads: list[str] = []
    real = render_module._qr_png_data_url

    def recorded(payload: str) -> str:
      payloads.append(payload)
      return real(payload)

    monkeypatch.setattr(render_module, "_qr_png_data_url", recorded)
    result = await render(customer=make_customer(customer_type="individual"))
    assert (result.payment_qr.kind, result.payment_qr.payload) == ("swish", "C1234567890;12500.00;10234;0")
    assert payloads == ["C1234567890;12500.00;10234;0"]
    qr = spy.last.payment_qr
    assert (qr.kind, qr.caption) == ("swish", "Skanna för att betala med Swish")
    assert qr.image_data_url.startswith("data:image/png;base64,")
    # The quiet zone: 4 light modules around the symbol, whose top-left finder pattern starts dark.
    image = Image.open(io.BytesIO(base64.b64decode(qr.image_data_url.split(",", 1)[1]))).convert("L")
    first_dark = next(i for i in range(image.width) if image.getpixel((i, i)) == 0)
    # The top-left finder pattern's top edge is 7 dark modules wide.
    module_px = (next(i for i in range(first_dark, image.width) if image.getpixel((i, first_dark)) != 0) - first_dark) // 7
    last_dark = max(i for i in range(image.width) if image.getpixel((i, first_dark)) == 0)
    symbol_modules = (last_dark - first_dark + 1) // module_px
    # node-qrcode scales the symbol plus 4 + 4 quiet modules to the 300 px width, centred.
    assert module_px == 300 // (symbol_modules + 8)
    assert first_dark == (300 - (symbol_modules + 8) * module_px) // 2 + 4 * module_px

  async def test_resolves_the_code_from_the_invoices_own_frozen_payee_not_the_company_default(self, spy: RenderSpy, prepare: Prepare) -> None:
    payee = {
      "bank_name": None,
      "clearing_number": None,
      "account_number": None,
      "bankgiro": None,
      "plusgiro": None,
      "swish": None,
      "iban": "SE4550000000058398257466",
      "bic": "ESSESESS",
      "bank_code": None,
      "foreign_account_number": None,
    }
    result = await render(invoice=sent_invoice(payment_details=payee))
    [(_, currency, options)] = prepare.calls
    assert (currency, options["payee"]) == ("SEK", payee)
    # The printed payee has no giro and no Swish: no code, whatever the company default holds.
    assert result.payment_qr == ResolvedInvoicePaymentQr(kind=None, mode="auto", reason="no_printed_giro")
    assert spy.last.payment_qr is None

  async def test_draws_no_code_for_a_frozen_payee_that_is_only_a_bank_account_never_the_companys_bankgiro(self, spy: RenderSpy, prepare: Prepare) -> None:
    payee = {
      "bank_name": "Handelsbanken",
      "clearing_number": "6000",
      "account_number": "658159712",
      "bankgiro": None,
      "plusgiro": None,
      "swish": None,
      "iban": None,
      "bic": None,
      "bank_code": None,
      "foreign_account_number": None,
    }
    result = await render(invoice=sent_invoice(payment_details=payee), customer=make_customer(customer_type="swedish_business"))
    # The payee's account decides, not the company's bankgiro: a code must pay where the page says (crm#1191).
    assert result.payment_qr == ResolvedInvoicePaymentQr(kind=None, mode="auto", reason="bank_account_only")
    assert spy.last.payment_qr is None

  async def test_honours_the_invoice_qr_mode(self, spy: RenderSpy, prepare: Prepare) -> None:
    result = await render(invoice=sent_invoice(qr_mode="none"))
    assert result.payment_qr == ResolvedInvoicePaymentQr(kind=None, mode="none", reason="mode_none")
    assert spy.last.payment_qr is None

  async def test_passes_no_pay_again_code_on_a_paid_re_render(self, spy: RenderSpy, prepare: Prepare) -> None:
    result = await render(
      invoice=sent_invoice(status="paid", paid_amount=12500, remaining_amount=0, payment_link_url="https://pay.example.test/x"),
      customer=make_customer(customer_type="individual"),
    )
    assert (result.payment_qr.kind, result.payment_qr.reason) == (None, "not_payable")
    assert spy.last.payment_qr is None

  async def test_requires_a_payee_for_a_real_invoice_and_not_for_a_credit_note_by_default(self, spy: RenderSpy, prepare: Prepare) -> None:
    await render()
    assert (prepare.calls[-1][1], prepare.calls[-1][2]["payment_account_required"]) == ("SEK", True)
    await render(invoice=sent_invoice(credited_invoice_id="inv-orig"))
    assert (prepare.calls[-1][1], prepare.calls[-1][2]["payment_account_required"]) == ("SEK", False)

  async def test_forwards_preview_mode_language_and_the_credit_reference_to_the_template(self, spy: RenderSpy, prepare: Prepare) -> None:
    await render(customer=make_customer(language="sv"), is_preview=True, language="en", original_invoice_number="F-1001")
    assert (spy.last.is_preview, spy.last.language, spy.last.original_invoice_number) == (True, "en", "F-1001")
    assert spy.last.payment_qr.caption == "Scan with your banking app"


class TestBuildInvoicePaymentQrImage:
  def test_renders_no_code_when_the_payload_cannot_be_encoded(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def too_long(_payload: str) -> str:
      raise QrDataTooLongError("too long")

    monkeypatch.setattr(render_module, "_qr_png_data_url", too_long)
    qr = ResolvedInvoicePaymentQr(
      kind="payment_link", mode="payment_link", caption="Skanna för att betala online", payload="https://pay.example.test/x", amount=None
    )
    assert build_invoice_payment_qr_image(qr) is None

  def test_is_none_when_the_resolver_chose_none(self) -> None:
    assert build_invoice_payment_qr_image(ResolvedInvoicePaymentQr(kind=None, mode="auto", reason="nothing_due")) is None


class TestCountPdfPages:
  def test_counts_the_page_objects_not_the_page_tree_root(self) -> None:
    pdf = b"".join(
      [
        b"%PDF-1.3\n1 0 obj\n<<\n/Type /Pages\n/Count 3\n>>\nendobj\n",
        b"2 0 obj\n<<\n/Type /Page\n/Parent 1 0 R\n>>\nendobj\n",
        b"3 0 obj\n<<\n/Type/Page\n/Parent 1 0 R\n>>\nendobj\n",
        b"4 0 obj\n<<\n/Type /Page\n/Parent 1 0 R\n>>\nendobj\n",
      ]
    )
    assert count_pdf_pages(pdf) == 3
    assert count_pdf_pages(b"not a pdf") == 0

  @pytest.mark.asyncio
  async def test_is_returned_with_every_render_so_the_editor_can_show_it(self, spy: RenderSpy, prepare: Prepare) -> None:
    spy.buffer = b"<< /Type /Pages >> << /Type /Page >> << /Type /Page >>"
    assert (await render()).page_count == 2


@pytest.mark.asyncio
class TestRenderInvoiceDocument:
  """renderInvoiceDocument: the payment area stays on the summary page. The template's layouts are given per render."""

  @staticmethod
  def laid_out(monkeypatch: pytest.MonkeyPatch, *renders: tuple[str, pdf_template.InvoicePdfPlacement]) -> list[int | None]:
    """The payment_area_page each render was asked for."""
    asked: list[int | None] = []

    def lay_out(props: pdf_template.InvoicePdfProps) -> tuple[Any, pdf_template.InvoicePdfPlacement]:
      asked.append(props.payment_area_page)
      return renders[len(asked) - 1]

    monkeypatch.setattr(pdf_template, "lay_out_invoice_pdf", lay_out)
    return asked

  @staticmethod
  async def document(spy: RenderSpy) -> tuple[Any, int | None]:
    await render()
    return pdf_template.lay_out_invoice_document(spy.last)

  @staticmethod
  def placed(*, can_follow: bool, payment_area_page: int) -> pdf_template.InvoicePdfPlacement:
    return pdf_template.InvoicePdfPlacement(fine_print_can_follow=can_follow, summary_page=1, payment_area_page=payment_area_page)

  async def test_renders_once_when_the_payment_area_is_on_the_summary_page(self, spy: RenderSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = self.laid_out(monkeypatch, ("one", self.placed(can_follow=True, payment_area_page=1)))
    assert await self.document(spy) == ("one", None)
    assert asked == [None]

  async def test_renders_once_when_the_fine_print_travels_with_the_payment_area_wherever_that_lands(
    self, spy: RenderSpy, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked = self.laid_out(monkeypatch, ("short", self.placed(can_follow=False, payment_area_page=2)))
    assert await self.document(spy) == ("short", None)
    assert asked == [None]

  async def test_keeps_the_payment_area_on_the_summary_page_and_moves_a_long_fine_print_after_it(self, spy: RenderSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    pushed, moved = self.placed(can_follow=True, payment_area_page=2), self.placed(can_follow=True, payment_area_page=1)
    asked = self.laid_out(monkeypatch, ("pushed", pushed), ("moved", moved))
    assert await self.document(spy) == ("moved", 1)
    assert asked == [None, 1]

  async def test_keeps_the_first_render_when_the_summary_ends_too_low_to_hold_the_payment_area(self, spy: RenderSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    pushed = self.placed(can_follow=True, payment_area_page=2)
    asked = self.laid_out(monkeypatch, ("pushed", pushed), ("moved", pushed))
    assert await self.document(spy) == ("pushed", None)
    assert asked == [None, 1]


# ── render-invoice-pdf-callers.test.ts ──────────────────────────────────────────────────────────────────────────

API = Path(render_module.__file__).resolve().parents[1]
ENTRY_POINT = API / "invoices" / "render_invoice_pdf.py"
TEMPLATE = API / "invoices" / "pdf_template.py"

# Every ported surface that produces an invoice PDF (the TS list's send routes, the v1 routes and the pending-operations
# commit land with their own chunks).
RENDER_SITES = [
  "invoices/pdf_endpoints.py",  # [id]/pdf, preview-pdf, [id]/send-payment-confirmation
  "invoices/send_endpoints.py",
  "invoices/issue_and_book.py",
  "invoices/recurring_schedule_service.py",
  "invoices/collections_case_document.py",
  "invoices/stored_invoice_pdf.py",
]


class TestInvoicePdfRenderEntryPoint:
  @pytest.mark.parametrize("site", RENDER_SITES)
  def test_renders_through_render_invoice_pdf_buffer(self, site: str) -> None:
    source = (API / site).read_text()
    assert "from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer" in source
    assert "render_invoice_pdf_buffer(" in source
    assert "render_invoice_pdf_document(" not in source

  def test_draws_invoice_pdf_and_builds_payment_qr_images_nowhere_else(self) -> None:
    offenders = []
    for path in API.rglob("*.py"):
      if path in (ENTRY_POINT,) or "tests" in path.relative_to(API).parts:
        continue
      source = path.read_text()
      if path == TEMPLATE:
        source = source.replace("def render_invoice_pdf_document(", "")
      if re.search(r"\brender_invoice_pdf_document\(|_qr_png_data_url|build_invoice_payment_qr_image", source):
        offenders.append(str(path.relative_to(API)))
    assert offenders == []
