"""Sign guard for numbers rendered into PDFs (port of lib/pdf/number-text.ts).

`Intl.NumberFormat('sv-SE')` (api.common.format.intl_decimal) writes negatives with U+2212 MINUS SIGN, not the ASCII
hyphen-minus. Accounted's standard PDF fonts (WinAnsi) had no glyph for it, so a loss printed as a profit and a
credit note as a charge (issue #1982). Run every locale-formatted amount through this before it reaches a PDF
template; with a font that does carry U+2212 the ASCII hyphen renders the same, so applying it everywhere is safe.
"""

import re

from api.common.dates import _civil_from_days, _days_from_civil
from api.common.format import intl_decimal

UNICODE_MINUS = chr(0x2212)
"""Built from its code point so no editor or transport can normalise it away."""

# "-0", "-0,00", "-0.00": a negated zero or sub-öre rounding noise. JS `$`: the end of input.
_NEGATIVE_ZERO = re.compile(r"-0(?:[.,]0+)?")


def pdf_number_text(text: str) -> str:
  """Locale-formatted number text made safe for a standard PDF font: U+2212 becomes the ASCII hyphen-minus, and a
  negative zero prints unsigned, as it does on screen."""
  ascii_text = text.replace(UNICODE_MINUS, "-")
  return ascii_text[1:] if _NEGATIVE_ZERO.fullmatch(ascii_text) else ascii_text


def pdf_text(text: str) -> str:
  """Free text (a formula, a label) made safe for a standard PDF font. Never touches a leading "-0"."""
  return text.replace(UNICODE_MINUS, "-")


def pdf_amount(amount: object) -> str:
  """Two-decimal sv-SE amount for a PDF: the same Intl call as format_amount, through pdf_number_text."""
  return pdf_number_text(intl_decimal(amount, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2))


# ECMAScript's date-time string format, which is what `new Date(string)` parses without falling back to V8's legacy
# parser: YYYY or ±YYYYYY, optional -MM and -DD, optional THH:mm[:ss[.sss]] and a zone (Z or ±HH:mm). Digits are ASCII
# only ([0-9], not Python's Unicode \d): V8 reads no other digit.
_JS_DATE = re.compile(
  r"([+-][0-9]{6}|[0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?(?:T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]+))?)?(Z|[+-][0-9]{2}:[0-9]{2})?)?"
)
# The blanks V8's date parser skips: JS WhiteSpace plus \n and \r, but not U+2028/U+2029 (pinned against Node; Python's
# \s differs in both directions: it takes U+001C-U+001F and U+0085, and not U+FEFF).
_V8_SPACE = "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff]"
# The numeric forms V8's legacy fallback reads that the reports' callers can produce: Postgres' text timestamps
# ("2026-06-30 12:00:00.123+00"), lower-case t/z, ±HH / ±HHMM zones, unpadded month and day, surrounding blanks.
_LEGACY_DATE = re.compile(
  rf"{_V8_SPACE}*([0-9]{{4,6}})-([0-9]{{1,2}})-([0-9]{{1,2}})"
  + rf"(?:([Tt]|{_V8_SPACE}+)([0-9]{{1,2}}):([0-9]{{1,2}})(?::([0-9]{{1,2}})(?:\.([0-9]+))?)?)?"
  + rf"{_V8_SPACE}*(?:([Zz])|([+-])([0-9]{{2}})(?::?([0-9]{{2}}))?)?{_V8_SPACE}*"
)
# With a T (either case) V8 reads only the padded ISO shape: a four-digit year, two-digit fields, no blanks anywhere.
_LEGACY_T_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:[Zz]|[+-][0-9]{2}:?[0-9]{2})?")
_MS_PER_DAY = 86_400_000
_MAX_TIME = 8.64e15


def _legacy_parse_ms(value: str) -> int | None:
  m = _LEGACY_DATE.fullmatch(value)
  if not m or (m.group(4) in ("T", "t") and not _LEGACY_T_DATE.fullmatch(value)):
    return None
  year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    return None
  hours, minutes, seconds = int(m.group(5) or "0"), int(m.group(6) or "0"), int(m.group(7) or "0")
  millis = int((m.group(8) or "0")[:3].ljust(3, "0"))
  if hours > 24 or minutes > 59 or seconds > 59 or (hours == 24 and (minutes or seconds or millis)):
    return None
  offset = 0
  if m.group(10):
    # A bare ±HH after a 'T' time is an Invalid Date to V8; after a blank-separated time it is an offset.
    if m.group(12) is None and m.group(4) in ("T", "t"):
      return None
    zh, zm = int(m.group(11)), int(m.group(12) or "0")
    offset = (zh * 60 + zm) * 60_000 * (1 if m.group(10) == "+" else -1)
  ms = _days_from_civil(year, month, day) * _MS_PER_DAY + ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis - offset
  return ms if abs(ms) <= _MAX_TIME else None


def js_date_parse_ms(value: str) -> int | None:
  """`new Date(value).getTime()` for the ECMAScript date-time format, the process zone being UTC (a date-only form
  is UTC, a date-time without a zone is local time, here also UTC), and for the numeric Y-M-D forms of V8's legacy
  fallback above. None for an Invalid Date, and for the rest of the legacy grammar, which is not ported (FOLLOWUPS):
  callers pass a stored date or toISOString()."""
  m = _JS_DATE.fullmatch(value)
  if not m:
    return _legacy_parse_ms(value)
  if m.group(1) == "-000000":
    return None
  year = int(m.group(1))
  month = int(m.group(2) or "1")
  day = int(m.group(3) or "1")
  # V8 takes any day 01..31 in any month; an overflow rolls into the next month (as api.common.dates notes).
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    return None
  hours = int(m.group(4) or "0")
  minutes = int(m.group(5) or "0")
  seconds = int(m.group(6) or "0")
  millis = int((m.group(7) or "0")[:3].ljust(3, "0"))
  if hours > 24 or minutes > 59 or seconds > 59 or (hours == 24 and (minutes or seconds or millis)):
    return None
  offset = 0
  zone = m.group(8)
  if zone and zone != "Z":
    zh, zm = int(zone[1:3]), int(zone[4:6])
    if zh > 23 or zm > 59:
      return None
    offset = (zh * 60 + zm) * 60_000 * (1 if zone[0] == "+" else -1)
  ms = _days_from_civil(year, month, day) * _MS_PER_DAY + ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis - offset
  return ms if abs(ms) <= _MAX_TIME else None


def format_date_sv(iso: str) -> str:
  """An ISO date string as sv-SE (YYYY-MM-DD in the server zone, UTC); an empty input stays empty and an
  unparseable one is "Invalid Date", as `new Date(iso).toLocaleDateString('sv-SE')`."""
  if not iso:
    return ""
  ms = js_date_parse_ms(iso)
  if ms is None:
    return "Invalid Date"
  year, month, day = _civil_from_days(ms // _MS_PER_DAY)
  # Intl prints the era year, unpadded: year 0 is 1 (BC), -1 is 2.
  return f"{year if year > 0 else 1 - year}-{month:02d}-{day:02d}"
