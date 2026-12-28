"""Port of src/lib/collections/personal-number.ts (early, for invoicing.api.16): a debtor's personal identity number on its way to
the collections provider, normalized to the twelve digits the contract carries, checked, aged, and kept out of everything the
ledger stores.

Pure: the reveal itself happens in collections_readiness, which logs who revealed which customer and why, never the number. Never
falls back to a ROT/RUT deduction personnummer: it may belong to another buyer, or to two.

A private customer WITHOUT a personnummer is handed over with name and full postal address, and the provider finds the person; a
missing number is a hint, never a block. An invalid one is not sent either, and is shown so it can be fixed.
"""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.customers.personal_number_shape import expand_personnummer_to_12, looks_like_swedish_personal_number
from api.salary.personnummer import calculate_age, validate_personnummer

_STORED_RE = js_re(r"^(\d{6}|\d{8})[-+]?\d{4}$")
_CANDIDATE_RE = js_re(r"(?<!\d)(?:\d{6}|\d{8})[-+ ]?\d{4}(?!\d)")
PERSONAL_NUMBER_PLACEHOLDER = "[personnummer]"
_MAX_SAFE_INTEGER = 2**53 - 1

ADULT_AGE = 18
"""The age from which a person can be pursued for a debt through this flow."""


class DebtorPersonalNumber(TypedDict):
  # 'invalid': stored but not a valid personnummer or samordningsnummer, or unreadable; not sent.
  status: Literal["none", "invalid", "valid"]
  digits: NotRequired[str]
  age: NotRequired[int]


def normalize_debtor_personal_number(plaintext: str | None, now: datetime, today: str) -> DebtorPersonalNumber:
  """A plaintext personnummer as the customer card stores it, as twelve digits: 8+4 as is; 6+4 takes the century that makes the
  person at most 99 years old at `now`, and with `+` the century before that. The Luhn digit is checked and the date must exist;
  a samordningsnummer (day 61 to 91) is accepted and aged from its real day. `today` is the date the age is taken on."""
  value = js_trim(plaintext or "")
  if not value:
    return {"status": "none"}
  if not _STORED_RE.search(value):
    return {"status": "invalid"}
  digits = expand_personnummer_to_12(value, now)
  if not digits or not validate_personnummer(digits)["valid"] or not _is_real_date(digits):
    return {"status": "invalid"}
  age = calculate_age(digits, today)
  if age < 0:
    return {"status": "invalid"}
  return {"status": "valid", "digits": digits, "age": age}


def _is_real_date(digits: str) -> bool:
  printed_day = int(digits[6:8])
  try:
    date(int(digits[:4]), int(digits[4:6]), printed_day - 60 if printed_day > 60 else printed_day)
  except ValueError:
    return False
  return True


def _placeholder(match: re.Match[str]) -> str:
  return PERSONAL_NUMBER_PLACEHOLDER if looks_like_swedish_personal_number(match.group(0)) else match.group(0)


def strip_personal_numbers(text: str) -> str:
  """Replace anything shaped like a Swedish personal identity number in free text; org numbers (month 20 or higher) are left
  alone. Applied to every label and raw payload the ledger stores from the provider: Connect allowlists what it returns, and
  this is the ledger's own second line."""
  return _CANDIDATE_RE.sub(_placeholder, text)


def strip_personal_numbers_deep(value: Any) -> Any:
  """strip_personal_numbers over every string, and every whole number, in a JSON value."""
  if isinstance(value, str):
    return strip_personal_numbers(value)
  # A personnummer sent as a JSON number (ten or twelve digits) is still one.
  if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
    number = float(value)
    if not number.is_integer() or abs(number) > _MAX_SAFE_INTEGER:
      return value
    digits = str(int(number))
    return value if strip_personal_numbers(digits) == digits else PERSONAL_NUMBER_PLACEHOLDER
  if isinstance(value, list | tuple):
    return [strip_personal_numbers_deep(v) for v in value]
  if isinstance(value, dict):
    return {k: strip_personal_numbers_deep(v) for k, v in value.items()}
  return value
