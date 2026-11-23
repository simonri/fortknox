"""src/lib/invoices/pdf-render-helpers.ts and pdf-fonts.ts (ported early by invoicing.api.01): the branding, the
company with the invoice's payee applied, the logo embedded as a PNG data URL, and the invoice font.

The logo is fetched through safe_fetch (public addresses only, no redirects) unless it sits on the deployment's own
storage origin, re-encoded to a PNG of at most 600px (Pillow in place of sharp; an SVG logo is rasterised by
WeasyPrint's own renderer at sharp's 288 dpi, see `_encode_png`), and cached for five minutes on success only.
Concurrent renders of one logo share one in-flight fetch. A refused URL renders without a logo; a transient failure
keeps the URL only when it is on the trusted origin.

Fonts: Helvetica, Times-Roman and Courier need no registration; Source Sans 3 / Source Serif 4 are bundled
(api/common/pdf/fonts, loaded by the base template); the company's uploaded font is read from the `invoice-fonts`
bucket and handed to the template as a data URL under `InvoiceCustom-<sha256(path)[:12]>`, falling back to
Helvetica when it is missing or not a TTF/WOFF.
"""

import base64
import hashlib
import io
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

import anyio
import structlog

from api.common.safe_fetch import SafeFetchOptions, is_unsafe_url_error, read_body_with_cap, safe_fetch
from api.invoices import pdf_parts as P
from api.invoices.payment_accounts import assert_invoice_payment_account_for_render, company_with_invoice_payment_account
from api.settings import settings

logo_log = structlog.get_logger("invoice.logo")
font_log = structlog.get_logger("invoice.pdf-fonts")

_LOGO_CACHE_TTL_S = 5 * 60
_LOGO_CACHE_MAX = 50
_LOGO_MAX_PX = 600
_LOGO_FETCH_TIMEOUT_S = 5.0

_logo_cache: dict[str, tuple[str, float]] = {}


@dataclass
class _Inflight:
  done: anyio.Event
  result: tuple[str, str | None] = ("failed", None)


_logo_inflight: dict[str, _Inflight] = {}


@dataclass(frozen=True, slots=True)
class InvoicePdfRenderExtras:
  branding: P.InvoiceBranding
  company: dict[str, Any]
  # The uploaded font's data URL when branding.font_family is a registered custom family.
  custom_font_src: str | None = None


def _origin(url: str) -> str | None:
  try:
    parts = urlsplit(url)
  except ValueError:
    return None
  if not parts.scheme or not parts.hostname:
    return None
  default_port = {"http": 80, "https": 443}.get(parts.scheme)
  port = f":{parts.port}" if parts.port and parts.port != default_port else ""
  return f"{parts.scheme}://{parts.hostname}{port}"


def _trusted_logo_origins() -> list[str]:
  """The origin the deployment's own storage is served from (Accounted's NEXT_PUBLIC_SUPABASE_URL, RULINGS 7)."""
  raw = settings.API_BASE_URL
  origin = _origin(raw) if raw else None
  return [origin] if origin else []


def _is_trusted_logo_origin(url: str) -> bool:
  return _origin(url) in _trusted_logo_origins()


def _encode_png(content: bytes, is_svg: bool) -> bytes:
  from PIL import Image

  if is_svg:
    import pypdfium2
    from weasyprint import HTML

    data_url = "data:image/svg+xml;base64," + base64.b64encode(content).decode()
    pdf = HTML(string=f'<html><head><style>@page{{margin:0;size:auto}}</style></head><body style="margin:0"><img src="{data_url}"></body></html>').write_pdf()
    doc = pypdfium2.PdfDocument(pdf)
    try:
      image = doc[0].render(scale=288 / 72).to_pil()
    finally:
      doc.close()
  else:
    image = Image.open(io.BytesIO(content))
    image.load()
  if image.mode not in ("RGB", "RGBA", "LA", "L"):
    image = image.convert("RGBA")
  image.thumbnail((_LOGO_MAX_PX, _LOGO_MAX_PX))
  out = io.BytesIO()
  image.save(out, format="PNG")
  return out.getvalue()


async def _encode_logo(logo_url: str) -> tuple[str, str | None]:
  """('embedded', data_url) | ('refused', None) | ('failed', None)."""
  try:
    with anyio.fail_after(_LOGO_FETCH_TIMEOUT_S):
      res = await safe_fetch(logo_url, {}, SafeFetchOptions(trusted_origins=tuple(_trusted_logo_origins())))
  except Exception as err:
    if is_unsafe_url_error(err):
      logo_log.warning("logo URL refused by outbound URL guard; rendering without logo", reason=getattr(err, "reason", None))
      return "refused", None
    return "failed", None
  try:
    if not (200 <= res.status_code < 300):
      return "failed", None
    content = await read_body_with_cap(res, P.LOGO_UPLOAD_MAX_BYTES)
    if not content:
      return "failed", None
    content_type = res.headers.get("content-type") or ""
    is_svg = bool(re.search("svg", content_type, re.IGNORECASE)) or content[:256].decode("utf-8", "replace").lstrip().startswith("<")
    png = await anyio.to_thread.run_sync(lambda: _encode_png(content, is_svg))
    data_url = f"data:image/png;base64,{base64.b64encode(png).decode()}"
    _logo_cache.pop(logo_url, None)
    if len(_logo_cache) >= _LOGO_CACHE_MAX:
      _logo_cache.pop(next(iter(_logo_cache)), None)
    _logo_cache[logo_url] = (data_url, time.monotonic())
    return "embedded", data_url
  except Exception:
    return "failed", None


async def resolve_logo_data_url(logo_url: str) -> tuple[str, str | None]:
  if logo_url.startswith("data:"):
    return "embedded", logo_url
  cached = _logo_cache.get(logo_url)
  if cached and time.monotonic() - cached[1] < _LOGO_CACHE_TTL_S:
    return "embedded", cached[0]
  waiting = _logo_inflight.get(logo_url)
  if waiting is not None:
    await waiting.done.wait()
    return waiting.result
  work = _Inflight(done=anyio.Event())
  _logo_inflight[logo_url] = work
  try:
    work.result = await _encode_logo(logo_url)
    return work.result
  finally:
    _logo_inflight.pop(logo_url, None)
    work.done.set()


def _apply_logo_resolution(company: dict[str, Any], resolution: tuple[str, str | None]) -> dict[str, Any]:
  kind, data_url = resolution
  if kind == "embedded":
    return company if data_url == company.get("logo_url") else {**company, "logo_url": data_url}
  if kind == "refused":
    return {**company, "logo_url": None}
  logo = company.get("logo_url")
  return company if logo and _is_trusted_logo_origin(logo) else {**company, "logo_url": None}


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
    font = TTFont(io.BytesIO(content), lazy=False)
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
  resolution = await resolve_logo_data_url(payment_company["logo_url"])
  return InvoicePdfRenderExtras(branding=branding, company=_apply_logo_resolution(payment_company, resolution), custom_font_src=font_src)
