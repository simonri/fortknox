"""Minimal XML/XHTML emission helpers for the iXBRL generator (src/lib/bokslut/ixbrl/document/xml.ts). TA §3.2 requires valid XHTML
with only the five XML escape entities; a builder of our own keeps the output auditable byte for byte against the official
examples."""

import math
import re
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal

from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import Number, js_math_round, to_double

# Characters XML 1.0 does not allow anywhere in a document (C0 controls other than tab, newline and carriage return, plus
# U+FFFE/U+FFFF). One pasted vertical tab in a narrative would make the whole file not well-formed (Bolagsverket 4001), so they are
# dropped from every text that is written.
_XML_ILLEGAL_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_BLANK_LINES = js_re(r"\r?\n\s*\r?\n")
_NEWLINE = re.compile(r"\r?\n")

type Attrs = Mapping[str, str | int | None]


def escape_text(value: str) -> str:
  """Text content with only the five XML entities (TA §3.2.4)."""
  return _XML_ILLEGAL_CHARS.sub("", value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_attr(value: str) -> str:
  """The value of a double-quoted attribute."""
  return escape_text(value).replace('"', "&quot;")


def _attr_string(attrs: Attrs) -> str:
  return "".join(f' {key}="{escape_attr(str(value))}"' for key, value in attrs.items() if value is not None)


def el(tag: str, attrs: Attrs, children: str) -> str:
  """`children` is markup: escape every text put into it."""
  return f"<{tag}{_attr_string(attrs)}>{children}</{tag}>"


def self_closing(tag: str, attrs: Attrs) -> str:
  return f"<{tag}{_attr_string(attrs)}/>"


def paragraph_list(text: str) -> list[str]:
  """User-written multi-line text as XHTML paragraphs. Blank lines split paragraphs; single newlines become <br/>."""
  blocks = [block for each in _BLANK_LINES.split(text) if (block := js_trim(each))]
  return [f"<p>{'<br/>'.join(escape_text(line) for line in _NEWLINE.split(block))}</p>" for block in blocks]


def paragraphs(text: str) -> str:
  """The same paragraphs as one piece of markup."""
  return "\n".join(paragraph_list(text))


def whole(value: Number) -> int:
  """JS `Math.round(value)` as an int."""
  return int(js_math_round(to_double(value)))


def format_sek_abs(value: Number) -> str:
  """A whole-SEK amount for ixt:numspacecomma: groups of three digits separated by REGULAR spaces (U+0020; a no-break space fails the
  transform's pattern). The sign is never part of the transformed text: it lives on the ix:nonFraction `sign` attribute and in a
  presentational minus outside."""
  return f"{abs(whole(value)):,}".replace(",", " ")


def signed_sek(value: Number) -> str:
  """An untagged amount, a negative one with a minus."""
  return f"{'−' if to_double(value) < 0 else ''}{format_sek_abs(value)}"


def plain(value: Number) -> str:
  """A figure as a TS template literal prints it, for a message."""
  return js_number(to_double(value))


def to_fixed1(value: Number) -> str:
  """JS `value.toFixed(1)` with a decimal comma: rounded on the double's exact binary value."""
  double = to_double(value)
  if not math.isfinite(double):
    raise ValueError(f"{value} is not a figure")
  return str(Decimal(double).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)).replace(".", ",")


def format_percent_abs(value: Number) -> str:
  """Percent with one decimal for ixt:numspacecomma ("35,5")."""
  return to_fixed1(abs(to_double(value)))
