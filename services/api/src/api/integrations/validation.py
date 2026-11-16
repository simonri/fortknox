"""Form validators shared by integration panels (port of src/lib/extensions/validation.ts).

Each returns the Swedish error message, or None when the value is valid. The messages are Accounted's, ASCII
spellings included ("kravs", "Varde maste vara storre an 0").
"""

import math
import re
from datetime import UTC, date, datetime, time

from api.common.js_json import js_number
from api.common.zod import js_trim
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

  cleaned = re.sub(r"[-\s]", "", pnr)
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


_DATE_ONLY = re.compile(r"([+-][0-9]{6}|[0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?")


def _js_date(text: str) -> datetime | None:
  """`new Date(text)` for the ISO forms: a date-only string is UTC midnight, a date-time without an offset is local
  time. Anything else is an Invalid Date (None), which compares false against every date."""
  match = _DATE_ONLY.fullmatch(text)
  try:
    if match is not None:
      year = int(match.group(1))
      return datetime.combine(date(year, int(match.group(2) or 1), int(match.group(3) or 1)), time(), tzinfo=UTC)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
  except ValueError:
    return None
  return parsed if parsed.tzinfo is not None else parsed.astimezone()


def validate_date_not_future(date_str: str) -> str | None:
  if not date_str:
    return "Datum kravs"
  parsed = _js_date(date_str)
  # today.setHours(23, 59, 59, 999): the end of the server's local day
  end_of_today = datetime.now().astimezone().replace(hour=23, minute=59, second=59, microsecond=999000)
  if parsed is not None and parsed > end_of_today:
    return "Datum kan inte vara i framtiden"
  return None
