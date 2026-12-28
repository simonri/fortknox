"""src/lib/invoices/pdf-render-helpers.ts and pdf-fonts.ts (ported early by invoicing.api.01): the branding, the
company with the invoice's payee applied and its logo embedded as a PNG data URL (api.common.pdf.logo, shared with the
self-billing invoice), and the invoice font.

Fonts: Helvetica, Times-Roman and Courier need no registration; Source Sans 3 / Source Serif 4 are bundled
(api/common/pdf/fonts, loaded by the base template); the company's uploaded font is read from the `invoice-fonts`
bucket and handed to the template as a data URL under `InvoiceCustom-<sha256(path)[:12]>`, falling back to
Helvetica when it is missing or not a TTF/WOFF.
"""

import hashlib
import io
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import structlog

from api.common.pdf.logo import embeddable_logo_url
from api.invoices import pdf_parts as P
from api.invoices.payment_accounts import assert_invoice_payment_account_for_render, company_with_invoice_payment_account

font_log = structlog.get_logger("invoice.pdf-fonts")


@dataclass(frozen=True, slots=True)
class InvoicePdfRenderExtras:
  branding: P.InvoiceBranding
  company: dict[str, Any]
  # The uploaded font's data URL when branding.font_family is a registered custom family.
  custom_font_src: str | None = None


# ── pdf-fonts.ts ──

_invalid_custom_font_paths: set[str] = set()
_CUSTOM_FONT_FILE = re.compile(r"^invoice-font-\d+\.(ttf|woff)$")


async def _download_custom_font_data_url(company_id: str, storage_path: str) -> str | None:
  from api.common.file_storage import file_storage
  from api.invoices.service import detect_invoice_font_file_format, to_invoice_font_data_url

  prefix = f"{company_id}/"
  file_name = storage_path[len(prefix) :]
  if not storage_path.startswith(prefix) or not _CUSTOM_FONT_FILE.match(file_name):
    return None
  try:
    content = await file_storage().get(f"invoice-fonts/{storage_path}")
  except Exception:
    return None
  if not content or len(content) > P.INVOICE_FONT_UPLOAD_MAX_BYTES:
    return None
  file_format = detect_invoice_font_file_format(content)
  if not file_format:
    return None
  if not _font_parses(content):
    # The signature is a font's but the file is not: the TS's Font.load failure, which it remembered for the process.
    _invalid_custom_font_paths.add(storage_path)
    return None
  return to_invoice_font_data_url(content, file_format)


def _font_parses(content: bytes) -> bool:
  """Whether the font loads (react-pdf's Font.load parsed it with fontkit; fontTools is WeasyPrint's font library)."""
  from fontTools.ttLib import TTFont

  try:
    font = TTFont(io.BytesIO(content))
    font["head"]
    font["cmap"]
  except Exception:
    return False
  return True


async def prepare_invoice_font(company: Mapping[str, Any], branding: P.InvoiceBranding) -> tuple[P.InvoiceBranding, str | None]:
  """The branding with the font family the render can draw, and the custom font's source when one was loaded."""
  family = branding.font_family or "Helvetica"
  if family in P.STANDARD_PDF_FONT_FAMILIES or family in P.BUNDLED_INVOICE_FONT_FAMILIES:
    return branding, None
  if family == P.CUSTOM_INVOICE_FONT_FAMILY:
    storage_path = company.get("invoice_custom_font_path")
    if storage_path and storage_path not in _invalid_custom_font_paths:
      src = await _download_custom_font_data_url(str(company.get("company_id")), storage_path)
      if src:
        digest = hashlib.sha256(storage_path.encode()).hexdigest()[:12]
        return replace(branding, font_family=f"{P.CUSTOM_INVOICE_FONT_RENDER_PREFIX}{digest}"), src
    font_log.warning("custom invoice font unavailable, using Helvetica", company_id=str(company.get("company_id")))
  return replace(branding, font_family="Helvetica"), None


async def prepare_invoice_pdf_render(
  company: Mapping[str, Any],
  currency: str | None = None,
  *,
  payment_account_required: bool | None = None,
  payee: Mapping[str, Any] | None = None,
) -> InvoicePdfRenderExtras:
  if currency and payment_account_required is not False:
    assert_invoice_payment_account_for_render(company, currency, payee)
  branding, font_src = await prepare_invoice_font(company, P.branding_from_company_settings(company))
  payment_company = company_with_invoice_payment_account(company, currency, payee) if currency else dict(company)
  if not payment_company.get("logo_url"):
    return InvoicePdfRenderExtras(branding=branding, company=payment_company, custom_font_src=font_src)
  logo_url = await embeddable_logo_url(payment_company["logo_url"])
  return InvoicePdfRenderExtras(branding=branding, company={**payment_company, "logo_url": logo_url}, custom_font_src=font_src)
