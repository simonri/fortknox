"""Form validators shared by integration panels (port of src/lib/extensions/validation.ts).

Each returns the Swedish error message, or None when the value is valid. The messages are Accounted's, ASCII
spellings included ("kravs", "Varde maste vara storre an 0").
"""

import math
import re
import time
from datetime import datetime

from api.common.js_json import js_number
from api.common.zod import _JS_WS, js_trim
from api.integrations.js_date import js_date_ms, js_end_of_local_day_ms
from api.payment_files import service as payment_files_service

# What parseFloat accepts after leading whitespace: the longest prefix that is a decimal literal or Infinity.
_PARSE_FLOAT = re.compile(r"[+-]?(?:Infinity|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)")


def js_parse_float(value: str) -> float:
  """parseFloat: NaN when no prefix of the (left-trimmed) string is a number."""
  match = _PARSE_FLOAT.match(js_trim(value))
  if match is None:
    return math.nan
  text = match.group(0)
  if text.endswith("Infinity"):
    return -math.inf if text.startswith("-") else math.inf
  return float(text)


def _number(value: float | int | str) -> float:
  return js_parse_float(value) if isinstance(value, str) else float(value)


def validate_swedish_personal_number(pnr: str) -> str | None:
  """A Swedish personal number (YYYYMMDD-XXXX or YYYYMMDDXXXX) with its Luhn check digit."""
  if not pnr:
    return "Personnummer kravs"

  # pnr.replace(/[-\s]/g, ''): JS \s (WhiteSpace and LineTerminator), not Python's Unicode \s
  cleaned = "".join(ch for ch in pnr if ch != "-" and ch not in _JS_WS)
  if not re.fullmatch(r"[0-9]{12}", cleaned):
    return "Format: YYYYMMDD-XXXX (12 siffror)"

  year = int(cleaned[0:4])
  month = int(cleaned[4:6])
  day = int(cleaned[6:8])

  if month < 1 or month > 12:
    return "Ogiltig månad"
  if day < 1 or day > 31:
    return "Ogiltig dag"
  if year < 1900 or year > datetime.now().year:
    return "Ogiltigt år"

  # Luhn check on the last 10 digits (YYMMDDXXXX)
  if not payment_files_service.luhn_validate(cleaned[2:]):
    return "Ogiltig kontrollsiffra"

  return None


def validate_positive_number(value: float | int | str) -> str | None:
  num = _number(value)
  if math.isnan(num) or num <= 0:
    return "Varde maste vara storre an 0"
  return None


def validate_non_negative_number(value: float | int | str) -> str | None:
  num = _number(value)
  if math.isnan(num) or num < 0:
    return "Varde kan inte vara negativt"
  return None


def validate_max_number(value: float | int | str, max_value: float | int) -> str | None:
  num = _number(value)
  if math.isnan(num):
    return "Ogiltigt varde"
  if num > max_value:
    return f"Varde kan inte overskrida {js_number(max_value)}"
  return None


def validate_required(value: str | float | int | None) -> str | None:
  if value is None or value == "":
    return "Obligatoriskt falt"
  return None


def _now_ms() -> int:
  """Date.now()."""
  return time.time_ns() // 1_000_000


def validate_date_not_future(date_str: str) -> str | None:
  if not date_str:
    return "Datum kravs"
  parsed = js_date_ms(date_str)  # `new Date(dateStr)`; None is an Invalid Date, which compares false
  # today.setHours(23, 59, 59, 999): the end of the server's local day
  end_of_today = js_end_of_local_day_ms(_now_ms())
  if parsed is not None and parsed > end_of_today:
    return "Datum kan inte vara i framtiden"
  return None
