"""src/lib/invoices/render-invoice-pdf.ts (ported early by invoicing.api.01): the one way an invoice PDF is rendered.

Every surface that produces an invoice PDF calls render_invoice_pdf_buffer, so they cannot disagree on the payee,
the branding or the payment QR code:

  1. prepare_invoice_pdf_render: branding, the invoice's payee applied to the company, the logo embedded;
  2. resolve_invoice_payment_qr: the ONE QR code this invoice prints, from that same company;
  3. the QR image: a PNG data URL for Swish and the payment link, a vector path for the bank-app code, each with a
     quiet zone of 4 modules;
  4. the template rendered to PDF bytes (pdf_template.render_invoice_pdf_document, off the event loop), and once more when
     a long fine print pushed the payment area off the page the summary ends on.

The PNG codes are drawn from node-qrcode's matrix for a single byte segment (api.invoices.qr_code), where
`QRCode.toDataURL(text)` let node-qrcode split the text into numeric/alphanumeric/byte segments: both encode the same
payload, so a scanner reads the same Swish string or link (DECISIONS.md, invoicing.api.01).
"""

import base64
import io
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import anyio
import structlog

from api.common.js_json import to_js_value
from api.invoices import pdf_template
from api.invoices.bank_payment_qr import BANK_PAYMENT_QR_QUIET_ZONE, bank_payment_qr_symbol
from api.invoices.payment_accounts import invoice_requires_payment_account
from api.invoices.payment_qr import InvoicePdfPaymentQr, ResolvedInvoicePaymentQr, resolve_invoice_payment_qr
from api.invoices.pdf_render_helpers import prepare_invoice_pdf_render
from api.invoices.qr_code import QrDataTooLongError, create_byte_qr

log = structlog.get_logger("invoice.payment-qr")

PAYMENT_QR_PNG_WIDTH_PX = 300
_UNSET: Any = object()


@dataclass(frozen=True, slots=True)
class RenderedInvoicePdf:
  buffer: bytes
  payment_qr: ResolvedInvoicePaymentQr
  page_count: int


_PAGE_OBJECT = re.compile(rb"/Type\s*/Page\b")


def count_pdf_pages(buffer: bytes) -> int:
  """The PDF's page count. react-pdf wrote one uncompressed `/Type /Page` object per page; WeasyPrint's pages are
  counted from the document itself (pypdfium2), which is the same number for any well-formed PDF."""
  try:
    import pypdfium2

    doc = pypdfium2.PdfDocument(buffer)
    try:
      return len(doc)
    finally:
      doc.close()
  except Exception:
    return len(_PAGE_OBJECT.findall(buffer))


def _qr_png_data_url(payload: str) -> str:
  """QRCode.toDataURL(payload, {margin: 4, width: 300, errorCorrectionLevel: 'M'}): node-qrcode's PNG renderer scales
  the symbol (quiet zone included) to floor(300 / modules) px per module and centres it on a 300px white square."""
  from PIL import Image

  modules = create_byte_qr(payload.encode("utf-8"), "M")
  margin = BANK_PAYMENT_QR_QUIET_ZONE
  total = modules.size + margin * 2
  scale = max(1, PAYMENT_QR_PNG_WIDTH_PX // total)
  width = total * scale if PAYMENT_QR_PNG_WIDTH_PX < total else PAYMENT_QR_PNG_WIDTH_PX
  offset = (width - total * scale) // 2
  image = Image.new("L", (width, width), 255)
  pixels = image.load()
  assert pixels is not None
  for row in range(modules.size):
    for col in range(modules.size):
      if modules.data[row * modules.size + col]:
        x0 = offset + (col + margin) * scale
        y0 = offset + (row + margin) * scale
        for y in range(y0, y0 + scale):
          for x in range(x0, x0 + scale):
            pixels[x, y] = 0
  out = io.BytesIO()
  image.save(out, format="PNG")
  return f"data:image/png;base64,{base64.b64encode(out.getvalue()).decode()}"


def build_invoice_payment_qr_image(qr: ResolvedInvoicePaymentQr) -> InvoicePdfPaymentQr | None:
  """A vector path for the bank-app code, a PNG for Swish and the payment link; None when there is no code or it
  cannot be encoded."""
  if qr.kind is None or qr.payload is None or qr.caption is None:
    return None
  try:
    if qr.kind == "bank_app":
      symbol = bank_payment_qr_symbol(qr.payload)
      return InvoicePdfPaymentQr(kind=qr.kind, caption=qr.caption, vector=symbol) if symbol else None
    return InvoicePdfPaymentQr(kind=qr.kind, caption=qr.caption, image_data_url=_qr_png_data_url(qr.payload))
  except (QrDataTooLongError, ValueError) as err:
    log.warning("payment QR could not be encoded; rendering without it", kind=qr.kind, error=str(err))
    return None


async def render_invoice_pdf_buffer(
  *,
  invoice: Mapping[str, Any],
  customer: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  company: Mapping[str, Any],
  original_invoice_number: str | None = None,
  is_preview: bool | None = None,
  language: str | None = None,
  payment_account_required: bool | None = None,
  payee: Any = _UNSET,
) -> RenderedInvoicePdf:
  """`payee` left out means the invoice's own frozen payee (payment_details); None means the company default. The rows
  are read as the TS read them over PostgREST (to_js_value: numerics as numbers, dates as ISO strings)."""
  invoice, customer, company = to_js_value(dict(invoice)), to_js_value(dict(customer or {})), to_js_value(dict(company))
  items = [to_js_value(dict(item)) for item in items]
  extras = await prepare_invoice_pdf_render(
    company,
    invoice.get("currency"),
    payment_account_required=payment_account_required if payment_account_required is not None else invoice_requires_payment_account(invoice),
    payee=(invoice.get("payment_details") or None) if payee is _UNSET else payee,
  )
  lang = language or (customer or {}).get("language") or "sv"
  payment_qr = resolve_invoice_payment_qr(invoice=invoice, company=extras.company, customer=customer, lang=lang)
  props = pdf_template.InvoicePdfProps(
    invoice=invoice,
    customer=customer,
    items=items,
    company=extras.company,
    original_invoice_number=original_invoice_number,
    is_preview=is_preview,
    language=language,
    branding=extras.branding,
    payment_qr=build_invoice_payment_qr_image(payment_qr),
    custom_font_src=extras.custom_font_src,
  )
  buffer = await anyio.to_thread.run_sync(lambda: pdf_template.render_invoice_pdf_document(props))
  return RenderedInvoicePdf(buffer=buffer, payment_qr=payment_qr, page_count=count_pdf_pages(buffer))
