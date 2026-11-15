"""RFC 6266 Content-Disposition builder with RFC 5987 extended filename encoding (port of lib/api/content-disposition.ts).

Header values must be Latin-1, so a raw filename with any other character (the NFD combining diaeresis macOS/iOS
put in Swedish filenames) cannot go into the header as is. The dual form emitted here is:

  <type>; filename="<ascii fallback>"; filename*=UTF-8''<percent-encoded>

Legacy clients read `filename`; modern browsers prefer `filename*` (RFC 6266 section 4.3) and decode the original
UTF-8 name.
"""

import re
import unicodedata
from typing import Literal
from urllib.parse import quote

# encodeURIComponent leaves A-Z a-z 0-9 - _ . ! ~ * ' ( ) bare; RFC 5987 value-chars forbid ! ' ( ) *, which the TS
# then percent-escapes. So only - _ . ~ stay bare.
_SAFE = "-_.~"
_EXTENDED = re.compile(r"(?:^|;)\s*filename\*=UTF-8''([^;]*)", re.IGNORECASE)
_QUOTED = re.compile(r'(?:^|;)\s*filename="([^"]*)"', re.IGNORECASE)
_SURROGATE = re.compile("[\ud800-\udfff]")
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _to_well_formed(value: str) -> str:
  """String.prototype.toWellFormed: lone surrogates become U+FFFD. A Python str holds a surrogate only when it was
  built from one (a JS string's unpaired half); a valid pair is already one code point."""
  return _SURROGATE.sub("�", value)


def _fallback(normalized: str) -> str:
  """`[^\\x20-\\x7e]|["\\\\;]` -> `_`, per UTF-16 code unit as in JS: a character outside the BMP is two units, so two
  underscores."""
  out: list[str] = []
  for ch in normalized:
    if ch in '"\\;':
      out.append("_")
    elif 0x20 <= ord(ch) <= 0x7E:
      out.append(ch)
    else:
      out.append("__" if ord(ch) > 0xFFFF else "_")
  return "".join(out)


def content_disposition(type_: Literal["inline", "attachment"], filename: str) -> str:
  # Lone surrogates first (they would make the UTF-8 encoding below throw), then NFD (macOS/iOS) to NFC so
  # precomposed characters encode as themselves instead of base letter + combining mark.
  normalized = unicodedata.normalize("NFC", _to_well_formed(filename))
  fallback = _fallback(normalized)
  encoded = quote(normalized, safe=_SAFE, encoding="utf-8")
  return f"{type_}; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _decode_uri_component(value: str) -> str:
  """decodeURIComponent, which throws (ValueError here) on a malformed escape or invalid UTF-8."""
  if _BAD_PERCENT.search(value):
    raise ValueError("malformed percent escape")
  out = bytearray()
  pos = 0
  for match in _PERCENT.finditer(value):
    out += value[pos : match.start()].encode("utf-8", "surrogatepass")
    out.append(int(match.group(1), 16))
    pos = match.end()
  out += value[pos:].encode("utf-8", "surrogatepass")
  return out.decode("utf-8")


def content_disposition_filename(header: str | None) -> str | None:
  """The preferred UTF-8 filename from a Content-Disposition header."""
  if not header:
    return None
  extended = _EXTENDED.search(header)
  if extended and extended.group(1):
    try:
      return _decode_uri_component(extended.group(1))
    except ValueError:
      pass  # Fall through to the ASCII quoted-string form.
  quoted = _QUOTED.search(header)
  return quoted.group(1) if quoted else None
