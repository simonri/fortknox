"""The signed copy's own pages (port of src/lib/signing/certificate-pdf.tsx), in the invoice fonts (Source Sans 3, Source Serif 4: every
Swedish letter). seal.py appends them to the original.

  - The Signeringsbevis: the company, the document, who signed as what, with which BankID and when, the document's facts, what a BankID
    signature is (and, on a sealed copy, that the file is sealed and carries the original), and where a copy is checked. Header and footer
    repeat on every page; a signer row never splits, so many signers paginate.
  - The stamp: one strip per page width, "Signerat med BankID av JW, EM · ID 1569BCE7 · app.fortknox.se/verifiera" between two hairlines,
    that seal.py draws in the bottom margin of every original page (DocuSign stamps its envelope id on each page, Scrive a document id and
    the signers' initials)."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import anyio
import structlog

from api.common.invariants.org_number import format_org_number_display
from api.common.js_regex import js_re
from api.common.pdf.render import FONT_FAMILIES, FONTS_DIR, html_to_pdf, lay_out_html, render_html, render_pdf
from api.common.zod import js_trim
from api.money import js_math_round
from api.signing import bankid_mark
from api.signing.format import format_signing_moment, format_signing_short_moment
from api.signing.logo import SigningLogo, Size, company_initials, first_letter, fit_logo

log = structlog.get_logger("signing.certificate")

# The strip the stamp is drawn from: its height, and the gap under it to the page's edge.
STAMP_STRIP_HEIGHT: Final = 12
STAMP_BOTTOM_OFFSET: Final = 14
# A page narrower than this gets the stamp of this width, scaled down to fit.
STAMP_MIN_WIDTH: Final = 400

_TEMPLATES_DIR: Final = Path(__file__).parent / "templates"
_LOGO_BOX: Final = Size(120, 30)
_POINTS_PER_PX: Final = 0.75
_WHITESPACE: Final = js_re(r"\s+")


@dataclass(frozen=True, slots=True)
class SigningPdfFonts:
  sans: str
  serif: str
  mono: str


BUNDLED_FONTS: Final = SigningPdfFonts(sans=FONT_FAMILIES["sans"], serif=FONT_FAMILIES["serif"], mono="Courier")
STANDARD_FONTS: Final = SigningPdfFonts(sans="Helvetica", serif="Times-Roman", mono="Courier")


def prepare_signing_fonts() -> SigningPdfFonts:
  """The bundled fonts. A missing file falls back to the standard fonts rather than leaving the request unsealed."""
  files = [f"{stem}-{style}.ttf" for stem in ("SourceSans3", "SourceSerif4") for style in ("Regular", "Bold")]
  missing = [name for name in files if not (FONTS_DIR / name).is_file()]
  if missing:
    log.warning("signing fonts unavailable, drawing the signed copy in the standard fonts", missing=missing)
    return STANDARD_FONTS
  return BUNDLED_FONTS


def short_signing_id(request_id: str) -> str:
  """The short id every page of the signed copy prints: the first 8 hex digits of the request id."""
  return request_id.replace("-", "")[:8].upper()


def bare_url(url: str) -> str:
  """A URL as a reader types it: no scheme, no trailing slash."""
  return re.sub(r"^https?://", "", url, flags=re.IGNORECASE).removesuffix("/")


def bankid_initials(given_name: str, surname: str) -> str:
  """ "AA" for Anna Andersson, "EL" for Erik Berg Lund: the first given name and the last surname."""
  given, last = _WHITESPACE.split(js_trim(given_name))[0], _WHITESPACE.split(js_trim(surname))[-1]
  return f"{first_letter(given)}{first_letter(last)}".upper()


def signers_initials(signers: Sequence[tuple[str, str]], max_shown: int = 6) -> str:
  """The initials of everyone who signed ((given name, surname) each), at most `max_shown`, then "+n" for the rest."""
  initials = [i for i in (bankid_initials(given_name, surname) for given_name, surname in signers) if i]
  shown = ", ".join(initials[:max_shown])
  return f"{shown} +{len(initials) - max_shown}" if len(initials) > max_shown else shown


def stamp_line(*, initials: str, request_id: str, verify_url: str) -> str:
  """The line in the bottom margin of every original page."""
  return f"Signerat med BankID av {initials} · ID {short_signing_id(request_id)} · {bare_url(verify_url)}"


def swedish_genitive(name: str) -> str:
  """ "Arcim Technology AB:s", "Anna Svenssons", "Kompass": the Swedish genitive of a name."""
  trimmed = js_trim(name)
  last = trimmed[-1:]
  if last.isupper() or (last and not last.isalpha() and first_letter(last)):
    return f"{trimmed}:s"
  return trimmed if last in ("s", "x", "z") else f"{trimmed}s"


@dataclass(frozen=True, slots=True)
class SigningCertificateSigner:
  # The name the sender typed for this signer.
  name: str
  role: str | None
  bankid_given_name: str
  bankid_surname: str
  personnummer_masked: str | None
  signed_at: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SigningCertificateData:
  request_id: str
  title: str
  company_name: str
  org_number: str | None
  logo: SigningLogo | None
  # Who sent it for signing (describe_requester).
  requester: str
  created_at: str
  completed_at: str
  file_name: str
  # Pages in the original: the certificate's page numbers follow them.
  original_page_count: int
  sha256: str
  signers: list[SigningCertificateSigner]
  # An årsredovisning is dated by its first signature: that day, when the request signs one.
  annual_report_date: str | None
  verify_url: str
  platform_name: str
  # The copy gets an electronic seal (pades_seal.py): whether the original is attached. None: no seal, and the page says nothing.
  sealed_with_original: bool | None = None
  fonts: SigningPdfFonts


def render_certificate_html(data: SigningCertificateData, *, own_pages: int = 1, push: float = 0) -> str:
  """`own_pages`: how many pages the certificate itself takes, for the footer's total. `push`: points of space above the box that ends the
  page, so that it sits at the bottom."""
  logo = fit_logo(data.logo.width, data.logo.height, _LOGO_BOX) if data.logo else None
  context: dict[str, Any] = {
    "d": data,
    "title": f"Signeringsbevis: {data.title}",
    "id": short_signing_id(data.request_id),
    "logo": logo,
    "square_logo": logo is not None and logo.width / logo.height < 1.25,
    "initials": company_initials(data.company_name),
    "org_number": format_org_number_display(data.org_number) if data.org_number else None,
    "completed": format_signing_moment(data.completed_at),
    "created": format_signing_moment(data.created_at),
    "signers": [
      {
        "name": s.name,
        "role": s.role or "Undertecknare",
        "bankid_name": js_trim(f"{s.bankid_given_name} {s.bankid_surname}").upper(),
        "personnummer": s.personnummer_masked,
        "signed": format_signing_short_moment(s.signed_at),
      }
      for s in data.signers
    ],
    "archive_owner": swedish_genitive(data.company_name),
    "verify_text": bare_url(data.verify_url),
    "last_page": data.original_page_count + own_pages,
    "push": push,
    "mark": bankid_mark,
  }
  return render_html("signing/certificate.html", context, [_TEMPLATES_DIR])


def _render_certificate(data: SigningCertificateData) -> bytes:
  # Laid out once to learn how many pages there are and how much room the last one has left.
  pages = lay_out_html(render_certificate_html(data)).pages
  bottom = pages[-1].height - 72 / _POINTS_PER_PX
  push = max(0.0, (bottom - pages[-1].anchors["end"][1]) * _POINTS_PER_PX - 0.5)
  return html_to_pdf(render_certificate_html(data, own_pages=len(pages), push=push))


async def render_signing_certificate(data: SigningCertificateData) -> bytes:
  return await anyio.to_thread.run_sync(_render_certificate, data)


async def render_stamp_strips(*, text: str, widths: Sequence[float], fonts: SigningPdfFonts) -> bytes:
  """One page per entry of `widths`, each that many points wide (at least STAMP_MIN_WIDTH) and STAMP_STRIP_HEIGHT high."""
  strips = [{"width": width, "inset": min(54, int(js_math_round(width * 0.09)))} for width in widths]
  context = {"text": text, "strips": strips, "height": STAMP_STRIP_HEIGHT, "fonts": fonts, "mark": bankid_mark}
  return await render_pdf("signing/stamp.html", context, [_TEMPLATES_DIR])
