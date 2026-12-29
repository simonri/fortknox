"""The company logo as the signing mails and the Signeringsbevis page draw it (port of src/lib/signing/logo.ts), from
company_settings.logo_url (brand.py).

The stored URL is tenant input, so it is read only through the shared logo resolver (api.common.pdf.logo: the outbound URL guard, a size
cap, a re-encode to PNG, a short cache). The PDF draws that PNG. The mail cannot carry it (a data URL is stripped by most clients), so it
links the stored URL itself, at the size the PNG says, and only when the stored file is a format every mail client shows (PNG, JPEG, GIF:
not WebP or SVG, which Outlook and Gmail drop). Anything else draws the company's initials."""

import base64
import struct
import unicodedata
from dataclasses import dataclass
from typing import Final, NamedTuple

from api.common.js_regex import js_re
from api.common.pdf import logo as pdf_logo
from api.common.whatwg_url import url_href, url_pathname, url_protocol
from api.common.zod import js_trim
from api.money import js_math_round


@dataclass(frozen=True, slots=True)
class SigningLogo:
  # A PNG data URL the PDF draws.
  data_url: str
  # Intrinsic size of that PNG, in pixels.
  width: int
  height: int


@dataclass(frozen=True, slots=True)
class MailLogo:
  # The stored, absolute https URL.
  src: str
  # Display size in CSS pixels, the logo's own aspect ratio kept.
  width: int
  height: int


class Size(NamedTuple):
  width: int
  height: int


_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
_PNG_DATA_URL: Final = js_re(r"^data:image\/png;base64,(.+)$")
_MAIL_SAFE_LOGO: Final = js_re(r"\.(png|jpe?g|gif)$", "i")
_MAIL_BOX: Final = Size(160, 48)
_WORD_BREAKS: Final = js_re(r"[\s&.,]+")
# Legal-form words that say nothing about which company it is.
_LEGAL_FORM: Final = frozenset(
  ["ab", "hb", "kb", "aktiebolag", "handelsbolag", "kommanditbolag", "ek", "för", "ekonomisk", "förening", "(publ)", "publ"]
)  # fmt: skip


def png_size(data: bytes) -> Size | None:
  """Width and height from a PNG's IHDR chunk, or None for anything else."""
  if len(data) < 24 or not data.startswith(_PNG_SIGNATURE):
    return None
  width, height = struct.unpack_from(">II", data, 16)
  return Size(width, height) if width > 0 and height > 0 else None


async def resolve_signing_logo(logo_url: str | None) -> SigningLogo | None:
  """The company logo as a drawable PNG with its size, or None when there is none or it cannot be read."""
  if not logo_url:
    return None
  data_url = await pdf_logo.embeddable_logo_url(logo_url)
  match = _PNG_DATA_URL.search(data_url) if data_url else None
  if data_url is None or match is None:
    return None
  size = png_size(base64.b64decode(match.group(1)[:64]))
  return SigningLogo(data_url, *size) if size else None


def fit_logo(width: int, height: int, box: Size) -> Size:
  """A width and height scaled to fit a box, never past either side: the logo keeps its aspect ratio, a wide wordmark gets the full width
  and a square mark the full height."""
  scale = min(box.width / width, box.height / height)
  return Size(max(1, int(js_math_round(width * scale))), max(1, int(js_math_round(height * scale))))


def mail_logo(logo_url: str | None, logo: SigningLogo | None, box: Size = _MAIL_BOX) -> MailLogo | None:
  """The logo for a mail: the stored https URL at its display size, or None to draw initials instead."""
  href = url_href(logo_url) if logo_url and logo else None
  if href is None or logo is None:
    return None
  if url_protocol(href) != "https:" or not _MAIL_SAFE_LOGO.search(url_pathname(href) or ""):
    return None
  return MailLogo(href, *fit_logo(logo.width, logo.height, box))


def first_letter(word: str) -> str:
  """The word's first letter or digit, or nothing."""
  return next((c for c in word if unicodedata.category(c)[0] in "LN"), "")


def company_initials(name: str) -> str:
  """Two letters for a company without a logo: "Arcim Technology AB" is "AT"."""
  words = [w for w in _WORD_BREAKS.split(unicodedata.normalize("NFC", name)) if w and w.lower() not in _LEGAL_FORM]
  letters = [letter for letter in map(first_letter, words) if letter]
  return ("".join(letters[:2]) or js_trim(name)[:1] or "?").upper()
