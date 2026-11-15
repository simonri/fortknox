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

from api.common.zod import compile_js_regex

# encodeURIComponent leaves A-Z a-z 0-9 - _ . ! ~ * ' ( ) bare; RFC 5987 value-chars forbid ! ' ( ) *, which the TS
# then percent-escapes. So only - _ . ~ stay bare.
_SAFE = "-_.~"
# JS regexes (i flag, no u flag): \s is JS's whitespace set (BOM and NBSP in, U+001C-U+001F out), not Python's.
_EXTENDED = compile_js_regex(r"(?:^|;)\s*filename\*=UTF-8''([^;]*)", ignore_case=True)
_QUOTED = compile_js_regex(r'(?:^|;)\s*filename="([^"]*)"', ignore_case=True)
_SURROGATE = re.compile("[\ud800-\udfff]")
_HEX = frozenset("0123456789abcdefABCDEF")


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


def _escaped_byte(value: str, at: int) -> int:
  if at + 3 > len(value) or value[at] != "%" or value[at + 1] not in _HEX or value[at + 2] not in _HEX:
    raise ValueError("URI malformed")
  return int(value[at + 1 : at + 3], 16)


def decode_uri_component(value: str) -> str:
  """decodeURIComponent (ECMA-262 Decode with an empty reserved set): each %XX run is one UTF-8 encoded code point,
  decoded strictly (overlong forms, surrogates and values past U+10FFFF throw, ValueError here); everything not
  escaped, a lone surrogate included, is copied as is."""
  out: list[str] = []
  i = 0
  n = len(value)
  while i < n:
    ch = value[i]
    if ch != "%":
      out.append(ch)
      i += 1
      continue
    first = _escaped_byte(value, i)
    i += 3
    if first < 0x80:
      out.append(chr(first))
      continue
    count = 2 if first >> 5 == 0b110 else 3 if first >> 4 == 0b1110 else 4 if first >> 3 == 0b11110 else 0
    if count == 0:
      raise ValueError("URI malformed")
    octets = bytearray([first])
    for _ in range(count - 1):
      if i >= n:
        raise ValueError("URI malformed")
      octet = _escaped_byte(value, i)
      if octet >> 6 != 0b10:
        raise ValueError("URI malformed")
      octets.append(octet)
      i += 3
    try:
      out.append(bytes(octets).decode("utf-8"))
    except UnicodeDecodeError as e:
      raise ValueError("URI malformed") from e
  return "".join(out)


def content_disposition_filename(header: str | None) -> str | None:
  """The preferred UTF-8 filename from a Content-Disposition header."""
  if not header:
    return None
  extended = _EXTENDED.search(header)
  if extended and extended.group(1):
    try:
      return decode_uri_component(extended.group(1))
    except ValueError:
      pass  # Fall through to the ASCII quoted-string form.
  quoted = _QUOTED.search(header)
  return quoted.group(1) if quoted else None
