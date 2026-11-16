"""One field of a stored record, and how a reading's raw value becomes a value to compare and use (port of
src/lib/documents/extract/fields.ts).

Numbers: a reading's raw value is what the model's JSON held (an int or a float). A normalized amount is a Decimal,
the öre-rounded double the TS held (`round_ore`), so it serializes as the same JSON number; comparisons go through
the doubles, as the TS compared them. JS regex semantics are spelled out where they differ from Python's: `\\s` is
JS whitespace, `\\d` ASCII, `/i` without `/u` folds ASCII only, and `\\p{L}\\p{N}` are the Unicode letter and number
categories.
"""

import datetime as dt
import math
import re
import unicodedata
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.common.js_json import js_number, js_to_number
from api.common.zod import js_trim
from api.documents.extract.schemas import FieldKind
from api.money import round_ore, to_double

type Scalar = str | int | float | Decimal | None


class Reading(TypedDict):
  """One field as a model reading returned it."""

  value: Scalar
  page: int | None
  quote: str | None


class Box(TypedDict):
  """A region on a page in PDF points, top-left origin."""

  x0: Any
  y0: Any
  x1: Any
  y1: Any


class ExtractedField(TypedDict):
  """One field of a stored record."""

  # As printed, or as a person typed it.
  value: Scalar
  # Canonical form for comparison and use: ISO date, number, ten-digit organisation number, collapsed text.
  normalized: Scalar
  # The 1-based page the value stands on, checked against the page text.
  page: int | None
  quote: str | None
  # Where the quote stands on the page; None when the page has no word boxes.
  bbox: Box | None
  # 1 when both readings agree or a person decided; lower when a person should look.
  confidence: Decimal | int | float
  method: Literal["consensus", "single_reading", "human"]
  # What each model reading said, kept for review and audit.
  readings: list[Reading]


type Payload = dict[str, ExtractedField]

JS_SPACE = "\t\n\v\f\r    -     　﻿"


def is_number(v: Any) -> bool:
  """`typeof v === 'number'`: a bool is not one."""
  return isinstance(v, int | float | Decimal) and not isinstance(v, bool)


def js_number_of(v: Any) -> float:
  """`Number(v)` for a normalized value (a number or a string)."""
  if isinstance(v, str):
    return js_to_number(v)
  return to_double(v)


def js_string_of(v: Any) -> str:
  """`String(v)` for a normalized value (NaN and ±Infinity spelled as JS spells them)."""
  if isinstance(v, str):
    return v
  d = to_double(v)
  if math.isnan(d):
    return "NaN"
  if math.isinf(d):
    return "Infinity" if d > 0 else "-Infinity"
  return js_number(d)


_DIGITS = re.compile(r"[^0-9]")
_CENTURY = re.compile(r"(16|19|20)")


def normalize_org_number(raw: Any) -> str | None:
  """Swedish organisation or personal identity number as ten digits; a 12-digit form drops its century."""
  if not isinstance(raw, str):
    return None
  digits = _DIGITS.sub("", raw)
  if len(digits) == 10:
    return digits
  if len(digits) == 12 and _CENTURY.match(digits):
    return digits[2:]
  return None


def is_valid_org_number(digits: str) -> bool:
  """The Luhn check digit over the first nine digits."""
  if not re.fullmatch(r"[0-9]{10}", digits):
    return False
  total = 0
  for i, ch in enumerate(digits[:9]):
    n = int(ch) * (2 if i % 2 == 0 else 1)
    total += n - 9 if n > 9 else n
  return (10 - (total % 10)) % 10 == int(digits[9])


# `/\s|kr|sek|:-|,-|%/gi`: JS whitespace, and `kr`/`sek` in any ASCII case (no `u` flag, so nothing beyond ASCII folds).
_AMOUNT_NOISE = re.compile(f"[{JS_SPACE}]|[kK][rR]|[sS][eE][kK]|:-|,-|%")
_THOUSANDS_DOT = re.compile(r"\.(?=[0-9]{3}(?![0-9]))")
_PLAIN_NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?")


def normalize_amount(raw: Any) -> Decimal | None:
  """Amounts as printed in Swedish documents: spaces or dots between thousands, decimal comma, kr or :- suffix."""
  if is_number(raw):
    return round_ore(raw) if math.isfinite(to_double(raw)) else None
  if not isinstance(raw, str):
    return None
  cleaned = _THOUSANDS_DOT.sub("", _AMOUNT_NOISE.sub("", raw)).replace(",", ".", 1)
  return round_ore(cleaned) if _PLAIN_NUMBER.fullmatch(cleaned) else None


MONTHS: dict[str, int] = {
  "januari": 1, "februari": 2, "mars": 3, "april": 4, "maj": 5, "juni": 6,
  "juli": 7, "augusti": 8, "september": 9, "oktober": 10, "november": 11, "december": 12,
  "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "okt": 10, "nov": 11, "dec": 12,
}  # fmt: skip


def _iso_date(year: int, month: int, day: int) -> str | None:
  """A calendar date as YYYY-MM-DD, or None when the parts do not form a real date. `Date.UTC` reads a year below
  100 as 19xx, so such a year never round-trips and is refused too."""
  if year < 100:
    return None
  try:
    return dt.date(year, month, day).isoformat()
  except ValueError:
    return None


_ISO = re.compile(r"([0-9]{4})-?([0-9]{2})-?([0-9]{2})(?:\Z|t)")
_DAY_FIRST = re.compile(r"([0-9]{1,2})[./-]([0-9]{1,2})[./-]([0-9]{4})\Z")
_MONTH_NAME = re.compile(f"([0-9]{{1,2}})[{JS_SPACE}]+([a-zåäö]+)\\.?[{JS_SPACE}]+([0-9]{{4}})\\Z")


def normalize_date(raw: Any) -> str | None:
  """ISO, compact (20260301), day first (1/3/2026, 01.03.2026) and Swedish month names (1 mars 2026)."""
  if not isinstance(raw, str):
    return None
  s = js_trim(raw).lower()
  m = _ISO.match(s)
  if m:
    return _iso_date(int(m[1]), int(m[2]), int(m[3]))
  m = _DAY_FIRST.match(s)
  if m:
    return _iso_date(int(m[3]), int(m[2]), int(m[1]))
  m = _MONTH_NAME.match(s)
  if m and m[2] in MONTHS:
    return _iso_date(int(m[3]), MONTHS[m[2]], int(m[1]))
  return None


_SPACE_RUN = re.compile(f"[{JS_SPACE}]+")


def normalize_text(raw: Any) -> str | None:
  if not isinstance(raw, str) and not is_number(raw):
    return None
  s = js_trim(_SPACE_RUN.sub(" ", js_string_of(raw)))
  return s or None


def normalize_value(kind: FieldKind, raw: Any) -> Scalar:
  match kind:
    case "amount" | "percent":
      return normalize_amount(raw)
    case "int":
      n = normalize_amount(raw)
      return n if n is not None and n.is_finite() and n == n.to_integral_value() else None
    case "date":
      return normalize_date(raw)
    case "orgnr":
      return normalize_org_number(raw)
    case "enum":
      return js_trim(raw).lower() if isinstance(raw, str) and js_trim(raw) else None
    case "text" | "prose":
      return normalize_text(raw)


def letters(s: str) -> str:
  """`s.toLowerCase().replace(/[^\\p{L}\\p{N}]/gu, '')`."""
  return "".join(ch for ch in s.lower() if unicodedata.category(ch)[0] in "LN")


def values_agree(kind: FieldKind, a: Scalar, b: Scalar) -> bool:
  """Whether two normalized values say the same thing: numbers to the öre, text ignoring case and punctuation, prose
  whenever both readings found it (the careful reading is cited), everything else exactly."""
  if a is None or b is None:
    return a is None and b is None
  if kind == "prose":
    return True
  if kind in ("amount", "percent", "int"):
    return abs(js_number_of(a) - js_number_of(b)) < 0.005
  if kind == "text":
    return letters(js_string_of(a)) == letters(js_string_of(b))
  return js_string_of(a) == js_string_of(b)


def js_strict_equal(a: Scalar, b: Scalar) -> bool:
  """`a === b` for two normalized values: numbers by their doubles (a stored record's numbers come back from jsonb as
  ints and floats, a fresh one is a Decimal), strings by their text, null only to null."""
  if is_number(a) and is_number(b):
    return to_double(a) == to_double(b)  # type: ignore[arg-type]
  if isinstance(a, str) and isinstance(b, str):
    return a == b
  return a is None and b is None
