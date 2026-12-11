"""Sign guard for numbers rendered into PDFs (port of lib/pdf/number-text.ts).

`Intl.NumberFormat('sv-SE')` (api.common.format.intl_decimal) writes negatives with U+2212 MINUS SIGN, not the ASCII
hyphen-minus. Accounted's standard PDF fonts (WinAnsi) had no glyph for it, so a loss printed as a profit and a
credit note as a charge (issue #1982). Run every locale-formatted amount through this before it reaches a PDF
template; with a font that does carry U+2212 the ASCII hyphen renders the same, so applying it everywhere is safe.
"""

import re
from collections.abc import Mapping
from typing import cast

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


def pdf_text_deep[T](value: T) -> T:
  """pdf_text on every string inside plain report data (dicts, lists, primitives), returned as a copy. For a template
  that prints many free-text fields a person or an agent typed (crm#1887: a negative amount written with U+2212 in the
  resultatdisposition printed without its sign): the data is made safe once, where it enters the template, so a field
  added later cannot be missed."""
  if isinstance(value, str):
    return cast(T, pdf_text(value))
  if isinstance(value, list | tuple):
    return cast(T, [pdf_text_deep(item) for item in value])
  if isinstance(value, Mapping):
    return cast(T, {key: pdf_text_deep(item) for key, item in value.items()})
  return value


def pdf_amount(amount: object) -> str:
  """Two-decimal sv-SE amount for a PDF: the same Intl call as format_amount, through pdf_number_text."""
  return pdf_number_text(intl_decimal(amount, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2))


# `new Date(string)` is V8's DateParser (src/date/dateparser*.{h,cc}): the ES5 date-time string format first, then,
# from the first token it does not take, the legacy grammar it shares with Safari. Ported whole, token by token, over
# the string's UTF-16 code units, so slash dates, month and day names, AM/PM, GMT/UTC/Z and the US zone names,
# `±H`/`±HHMM` offsets and parenthesised comments read as Node reads them. Pinned against Node by
# tests/parity/platform (format_date_sv and format_date_sv_legacy).
_NONE = 2**31 - 1  # V8's kNone (kMaxInt)
_MAX_SIGNIFICANT_DIGITS = 9
# JS WhiteSpace (V8's IsWhiteSpace): a word never contains one. The line terminators are blanks to the tokenizer only
# below 'A' (\n, \r): U+2028/U+2029 are >= 'A' and not WhiteSpace, so they are word characters.
_JS_WHITESPACE = frozenset([0x09, 0x0B, 0x0C, 0x20, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000, 0xFEFF])
_LINE_TERMINATORS = frozenset([0x0A, 0x0D, 0x2028, 0x2029])

_MONTH_NAME, _TIME_ZONE_NAME, _TIME_SEPARATOR, _AM_PM, _INVALID = "month", "zone", "t", "ampm", "garbage"
_KEYWORD_KINDS = frozenset([_MONTH_NAME, _TIME_ZONE_NAME, _TIME_SEPARATOR, _AM_PM, _INVALID])
# KeywordTable: a three-unit lower-cased prefix; only a month name may be longer than its entry.
_KEYWORDS: tuple[tuple[str, str, int], ...] = (
  ("jan", _MONTH_NAME, 1), ("feb", _MONTH_NAME, 2), ("mar", _MONTH_NAME, 3), ("apr", _MONTH_NAME, 4),
  ("may", _MONTH_NAME, 5), ("jun", _MONTH_NAME, 6), ("jul", _MONTH_NAME, 7), ("aug", _MONTH_NAME, 8),
  ("sep", _MONTH_NAME, 9), ("oct", _MONTH_NAME, 10), ("nov", _MONTH_NAME, 11), ("dec", _MONTH_NAME, 12),
  ("am", _AM_PM, 0), ("pm", _AM_PM, 12),
  ("ut", _TIME_ZONE_NAME, 0), ("utc", _TIME_ZONE_NAME, 0), ("z", _TIME_ZONE_NAME, 0), ("gmt", _TIME_ZONE_NAME, 0),
  ("cdt", _TIME_ZONE_NAME, -5), ("cst", _TIME_ZONE_NAME, -6), ("edt", _TIME_ZONE_NAME, -4), ("est", _TIME_ZONE_NAME, -5),
  ("mdt", _TIME_ZONE_NAME, -6), ("mst", _TIME_ZONE_NAME, -7), ("pdt", _TIME_ZONE_NAME, -7), ("pst", _TIME_ZONE_NAME, -8),
  ("t", _TIME_SEPARATOR, 0),
)  # fmt: skip
_KEYWORD_PREFIXES = tuple((tuple(ord(c) for c in word) + (0,) * (3 - len(word)), kind, value) for word, kind, value in _KEYWORDS)
_MS_PER_DAY = 86_400_000
_MAX_TIME = 8.64e15
_MAX_YEAR = 1_000_000
_SMI_MAX = 2**30 - 1


class _Token:
  __slots__ = ("kind", "length", "value")

  def __init__(self, kind: str, value: int = 0, length: int = 0) -> None:
    # kind: "number", "symbol" (value is the code unit), "ws", "unknown", "end", "invalid", or a keyword kind.
    self.kind = kind
    self.value = value
    self.length = length

  def is_number(self) -> bool:
    return self.kind == "number"

  def is_fixed_length_number(self, length: int) -> bool:
    return self.kind == "number" and self.length == length

  def is_symbol(self, c: str) -> bool:
    return self.kind == "symbol" and self.value == ord(c)

  def is_ascii_sign(self) -> bool:
    return self.kind == "symbol" and self.value in (0x2B, 0x2D)

  def ascii_sign(self) -> int:
    return -1 if self.value == 0x2D else 1

  def is_keyword(self) -> bool:
    return self.kind in _KEYWORD_KINDS

  def is_keyword_z(self) -> bool:
    return self.kind == _TIME_ZONE_NAME and self.length == 1 and self.value == 0


class _Tokenizer:
  """DateStringTokenizer over InputReader, with its one-token lookahead."""

  def __init__(self, units: list[int]) -> None:
    self.units = units
    self.pos = 0
    self.next_token = self._scan()

  def _ch(self) -> int:
    """V8's ch_: the current code unit, 0 past the end."""
    return self.units[self.pos] if self.pos < len(self.units) else 0

  def _at_end(self) -> bool:
    """InputReader::IsEnd: ch_ is 0, past the end or on a NUL code unit (which ends the string to V8's parser)."""
    return self._ch() == 0

  def _scan(self) -> _Token:
    start = self.pos
    if self._at_end():
      return _Token("end")
    ch = self._ch()
    if 0x30 <= ch <= 0x39:
      # ReadUnsignedNumeral: leading zeros skipped, at most nine significant digits kept, the rest skipped.
      n = 0
      digits = 0
      while self._ch() == 0x30:
        self.pos += 1
      while 0x30 <= self._ch() <= 0x39:
        if digits < _MAX_SIGNIFICANT_DIGITS:
          n = n * 10 + self._ch() - 0x30
        digits += 1
        self.pos += 1
      return _Token("number", n, self.pos - start)
    if ch in (0x3A, 0x2D, 0x2B, 0x2E, 0x29):  # : - + . )
      self.pos += 1
      return _Token("symbol", ch, 1)
    if ch >= 0x41 and ch not in _JS_WHITESPACE:
      prefix = [0, 0, 0]
      length = 0
      while self._ch() >= 0x41 and self._ch() not in _JS_WHITESPACE:
        if length < 3:
          prefix[length] = self._ch() | 0x20
        length += 1
        self.pos += 1
      key = tuple(prefix)
      for entry, kind, value in _KEYWORD_PREFIXES:
        if key == entry and (length <= 3 or kind == _MONTH_NAME):
          return _Token(kind, value, length)
      return _Token(_INVALID, 0, length)
    if ch in _JS_WHITESPACE or ch in _LINE_TERMINATORS:
      self.pos += 1
      return _Token("ws", 0, 1)
    if ch == 0x28:
      # SkipParentheses: a balanced (or unterminated) run, up to the end of input.
      balance = 0
      while True:
        c = self._ch()
        if c == 0x29:
          balance -= 1
        elif c == 0x28:
          balance += 1
        self.pos += 1
        if not (balance > 0 and self._ch() != 0):
          break
      return _Token("unknown")
    self.pos += 1
    return _Token("unknown")

  def next(self) -> _Token:
    result = self.next_token
    self.next_token = self._scan()
    return result

  def peek(self) -> _Token:
    return self.next_token

  def skip_symbol(self, c: str) -> bool:
    if self.next_token.is_symbol(c):
      self.next()
      return True
    return False


class _Day:
  """DayComposer."""

  def __init__(self) -> None:
    self.comp: list[int] = []
    self.named_month = _NONE
    self.is_iso_date = False

  def add(self, n: int) -> bool:
    if len(self.comp) < 3:
      self.comp.append(n)
      return True
    return False

  def write(self) -> tuple[int, int, int] | None:
    if not self.comp:
      return None
    comp = self.comp + [1] * (3 - len(self.comp))
    year = 0
    if self.named_month == _NONE:
      if self.is_iso_date or not 1 <= comp[0] <= 31:
        year, month, day = comp
      else:
        month, day, year = comp
    else:
      # V8 pads before it tests for a lone component, so the "MD or DM" branch is never taken.
      month = self.named_month
      if not 1 <= comp[0] <= 31:
        year, day = comp[0], comp[1]
      else:
        day, year = comp[0], comp[1]
    if not self.is_iso_date:
      if 0 <= year <= 49:
        year += 2000
      elif 50 <= year <= 99:
        year += 1900
    if not -_SMI_MAX - 1 <= year <= _SMI_MAX or not 1 <= month <= 12 or not 1 <= day <= 31:
      return None
    return year, month, day


class _Time:
  """TimeComposer."""

  def __init__(self) -> None:
    self.comp: list[int] = []
    self.hour_offset = _NONE

  def is_empty(self) -> bool:
    return not self.comp

  def is_expecting(self, n: int) -> bool:
    i = len(self.comp)
    return (i in (1, 2) and 0 <= n <= 59) or (i == 3 and 0 <= n <= 999)

  def add(self, n: int) -> bool:
    if len(self.comp) < 4:
      self.comp.append(n)
      return True
    return False

  def add_final(self, n: int) -> bool:
    if not self.add(n):
      return False
    self.comp += [0] * (4 - len(self.comp))
    return True

  def write(self) -> tuple[int, int, int, int] | None:
    hour, minute, second, millis = self.comp + [0] * (4 - len(self.comp))
    if self.hour_offset != _NONE:
      if not 0 <= hour <= 12:
        return None
      hour = hour % 12 + self.hour_offset
    in_range = 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59 and 0 <= millis <= 999
    if not in_range and (hour, minute, second, millis) != (24, 0, 0, 0):
      return None
    return hour, minute, second, millis


class _Zone:
  """TimeZoneComposer."""

  def __init__(self) -> None:
    self.sign = _NONE
    self.hour = _NONE
    self.minute = _NONE

  def set(self, offset_in_hours: int) -> None:
    self.sign = -1 if offset_in_hours < 0 else 1
    self.hour = offset_in_hours * self.sign
    self.minute = 0

  def is_expecting(self, n: int) -> bool:
    return self.hour != _NONE and self.minute == _NONE and 0 <= n <= 59

  def is_utc(self) -> bool:
    return self.hour == 0 and self.minute == 0

  def is_empty(self) -> bool:
    return self.hour == _NONE

  def offset_seconds(self) -> int | None:
    """The UTC offset in seconds, None for local time (no sign was read)."""
    if self.sign == _NONE:
      return None
    hour = 0 if self.hour == _NONE else self.hour
    minute = 0 if self.minute == _NONE else self.minute
    total = hour * 3600 + minute * 60
    return -total if self.sign < 0 else total


def _read_milliseconds(token: _Token) -> int:
  """The first three significant digits of the numeral, its leading zeros counted through the token's length."""
  number, length = token.value, token.length
  if length == 1:
    return number * 100
  if length == 2:
    return number * 10
  if length > 3:
    length = min(length, _MAX_SIGNIFICANT_DIGITS)
    factor = 1
    while length > 3:
      factor *= 10
      length -= 1
    return number // factor
  return number


def _parse_es5(scanner: _Tokenizer, day: _Day, time: _Time, tz: _Zone) -> _Token:
  """ParseES5DateTime: the token the legacy loop continues from ("end" when the whole string was ES5), or "invalid"."""
  invalid = _Token("invalid")
  if scanner.peek().is_ascii_sign():
    # Keep the sign token, so invalid dates can be detected.
    sign_token = scanner.next()
    if not scanner.peek().is_fixed_length_number(6):
      return sign_token
    year = scanner.next().value
    if sign_token.ascii_sign() < 0 and year == 0:
      return sign_token
    day.add(sign_token.ascii_sign() * year)
  elif scanner.peek().is_fixed_length_number(4):
    day.add(scanner.next().value)
  else:
    return scanner.next()
  if scanner.skip_symbol("-"):
    if not scanner.peek().is_fixed_length_number(2) or not 1 <= scanner.peek().value <= 12:
      return scanner.next()
    day.add(scanner.next().value)
    if scanner.skip_symbol("-"):
      if not scanner.peek().is_fixed_length_number(2) or not 1 <= scanner.peek().value <= 31:
        return scanner.next()
      day.add(scanner.next().value)
  if scanner.peek().kind != _TIME_SEPARATOR:
    if scanner.peek().kind != "end":
      return scanner.next()
  else:
    scanner.next()
    if not scanner.peek().is_fixed_length_number(2) or not 0 <= scanner.peek().value <= 24:
      return invalid
    # 24:00[:00[.000]] is allowed, no other time starting with 24.
    hour_is_24 = scanner.peek().value == 24
    time.add(scanner.next().value)
    if not scanner.skip_symbol(":"):
      return invalid
    if not scanner.peek().is_fixed_length_number(2) or not 0 <= scanner.peek().value <= 59 or (hour_is_24 and scanner.peek().value > 0):
      return invalid
    time.add(scanner.next().value)
    if scanner.skip_symbol(":"):
      if not scanner.peek().is_fixed_length_number(2) or not 0 <= scanner.peek().value <= 59 or (hour_is_24 and scanner.peek().value > 0):
        return invalid
      time.add(scanner.next().value)
      if scanner.skip_symbol("."):
        if not scanner.peek().is_number() or (hour_is_24 and scanner.peek().value > 0):
          return invalid
        time.add(_read_milliseconds(scanner.next()))
    if scanner.peek().is_keyword_z():
      scanner.next()
      tz.set(0)
    elif scanner.peek().is_symbol("+") or scanner.peek().is_symbol("-"):
      tz.sign = 1 if scanner.next().value == 0x2B else -1
      if scanner.peek().is_fixed_length_number(4):
        # hhmm extension syntax.
        hourmin = scanner.next().value
        hour, minute = hourmin // 100, hourmin % 100
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
          return invalid
        tz.hour, tz.minute = hour, minute
      else:
        if not scanner.peek().is_fixed_length_number(2) or not 0 <= scanner.peek().value <= 23:
          return invalid
        tz.hour = scanner.next().value
        if not scanner.skip_symbol(":"):
          return invalid
        if not scanner.peek().is_fixed_length_number(2) or not 0 <= scanner.peek().value <= 59:
          return invalid
        tz.minute = scanner.next().value
    if scanner.peek().kind != "end":
      return invalid
  # A date-only form without a zone is UTC; a date-time form is local time.
  if tz.is_empty() and time.is_empty():
    tz.set(0)
  day.is_iso_date = True
  return _Token("end")


def _legacy_number(scanner: _Tokenizer, token: _Token, day: _Day, time: _Time, tz: _Zone) -> bool:
  n = token.value
  if scanner.skip_symbol(":"):
    if scanner.skip_symbol(":"):
      # n + "::"
      if not time.is_empty():
        return False
      time.add(n)
      time.add(0)
    else:
      # n + ":"
      if not time.add(n):
        return False
      if scanner.peek().is_symbol("."):
        scanner.next()
  elif scanner.skip_symbol(".") and time.is_expecting(n):
    time.add(n)
    if not scanner.peek().is_number():
      return False
    time.add_final(_read_milliseconds(scanner.next()))
  elif tz.is_expecting(n):
    tz.minute = n
  elif time.is_expecting(n):
    time.add_final(n)
    # End, white space, "Z", "+" or "-" must follow a finalized time.
    peek = scanner.peek()
    if peek.kind not in ("end", "ws") and not peek.is_keyword_z() and not peek.is_ascii_sign():
      return False
  else:
    if not day.add(n):
      return False
    scanner.skip_symbol("-")
  return True


def _legacy_sign(scanner: _Tokenizer, token: _Token, tz: _Zone) -> bool:
  """A UTC offset after UTC or a time; the number may be absent."""
  tz.sign = token.ascii_sign()
  n = length = 0
  if scanner.peek().is_number():
    number = scanner.next()
    n, length = number.value, number.length
  if scanner.peek().is_symbol(":"):
    tz.hour, tz.minute = n, _NONE
  elif length in (1, 2):
    tz.hour, tz.minute = n, 0
  elif length in (3, 4):
    tz.hour, tz.minute = n // 100, n % 100
  else:
    return False
  return True


def _parse(value: str) -> tuple[tuple[int, int, int], tuple[int, int, int, int], int | None] | None:
  """DateParser::Parse: (year, month, day), (hour, minute, second, ms) and the UTC offset in seconds (None for local
  time), or None where V8 fails."""
  raw = value.encode("utf-16-le", "surrogatepass")
  scanner = _Tokenizer([int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)])
  tz, time, day = _Zone(), _Time(), _Day()
  token = _parse_es5(scanner, day, time, tz)
  if token.kind == "invalid":
    return None
  has_read_number = bool(day.comp)
  while token.kind != "end":
    if token.is_number():
      has_read_number = True
      if not _legacy_number(scanner, token, day, time, tz):
        return None
    elif token.is_keyword():
      if token.kind == _AM_PM and not time.is_empty():
        time.hour_offset = token.value
      elif token.kind == _MONTH_NAME:
        day.named_month = token.value
        scanner.skip_symbol("-")
      elif token.kind == _TIME_ZONE_NAME and has_read_number:
        tz.set(token.value)
      elif has_read_number or scanner.peek().is_number():
        # Garbage words are illegal once a number has been read, and must be separated from the first number.
        return None
    elif token.is_ascii_sign() and (tz.is_utc() or not time.is_empty()):
      has_read_number = True
      if not _legacy_sign(scanner, token, tz):
        return None
    elif (token.is_ascii_sign() or token.is_symbol(")")) and has_read_number:
      return None
    token = scanner.next()

  ymd = day.write()
  hms = time.write()
  if ymd is None or hms is None:
    return None
  offset = tz.offset_seconds()
  if offset is not None and abs(offset) > _SMI_MAX:
    return None
  return ymd, hms, offset


def js_date_parse_ms(value: str) -> int | None:
  """`new Date(value).getTime()` with the process zone UTC (local time is UTC), or None for an Invalid Date."""
  parsed = _parse(value)
  if parsed is None:
    return None
  (year, month, day), (hour, minute, second, millis), offset = parsed
  # MakeDay is NaN outside V8's year range; the day may run past the month's end.
  if not -_MAX_YEAR <= year <= _MAX_YEAR:
    return None
  ms = (_days_from_civil(year, month, 1) + day - 1) * _MS_PER_DAY + ((hour * 60 + minute) * 60 + second) * 1000 + millis
  if offset is not None:
    ms -= offset * 1000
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
