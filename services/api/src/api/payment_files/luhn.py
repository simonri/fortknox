"""Luhn (modulus 10) check digits for Swedish Bankgiro and Plusgiro numbers and OCR payment references (port of
src/lib/bankgiro/luhn.ts, purchasing.api.03). Algorithm source: Bankgirot "Beräkning av kontrollsiffra 10-modulen".

JS semantics kept: `\\d`/`\\D` match ASCII digits only, `[-\\s]` strips JS whitespace, and parseInt of a non-digit is NaN,
which never equals a check digit (so a malformed number is invalid, never an error).
"""

import math
import re

_JS_WS_CLASS = "\t\n\v\f\r    -     　﻿"
_SEPARATORS = re.compile(f"[-{_JS_WS_CLASS}]")
_ALL_DIGITS = re.compile(r"^[0-9]+\Z")
_NON_DIGITS = re.compile(r"[^0-9]")


def _parse_digit(char: str) -> float:
  """parseInt(char, 10) of one UTF-16 unit: its value for an ASCII digit, NaN otherwise."""
  return int(char) if "0" <= char <= "9" else math.nan


def luhn_check_digit(digits: str) -> float:
  """The Luhn check digit of a string of digits, weights alternating 2,1 from the rightmost digit. NaN when the
  string holds a non-digit, as parseInt made it in the TS."""
  total: float = 0
  for i in range(len(digits) - 1, -1, -1):
    pos_from_right = len(digits) - 1 - i
    weight = 2 if pos_from_right % 2 == 0 else 1
    product = _parse_digit(digits[i]) * weight
    if product > 9:
      product -= 9
    total += product
  if math.isnan(total):
    return math.nan
  return (10 - (int(total) % 10)) % 10


def luhn_validate(number: str) -> bool:
  """True when the last digit of `number` is the Luhn check digit of the rest."""
  if len(number) < 2:
    return False
  return luhn_check_digit(number[:-1]) == _parse_digit(number[-1])


# -- Bankgiro --


def validate_bankgiro_number(value: str) -> bool:
  """A Swedish Bankgiro number: 7 or 8 digits (hyphens and whitespace stripped) with a valid Luhn check digit."""
  digits = _SEPARATORS.sub("", value)
  if not _ALL_DIGITS.match(digits):
    return False
  if len(digits) not in (7, 8):
    return False
  return luhn_validate(digits)


def format_bankgiro_number(value: str) -> str:
  """7 digits as XXX-XXXX, 8 as XXXX-XXXX; any other length unchanged."""
  digits = _SEPARATORS.sub("", value)
  if len(digits) == 7:
    return digits[:3] + "-" + digits[3:]
  if len(digits) == 8:
    return digits[:4] + "-" + digits[4:]
  return value


# -- Plusgiro --


def validate_plusgiro_number(value: str) -> bool:
  """A Swedish Plusgiro number: 2-8 digits (hyphens and whitespace stripped), the last one the Luhn check digit."""
  digits = _SEPARATORS.sub("", value)
  if not _ALL_DIGITS.match(digits):
    return False
  if len(digits) < 2 or len(digits) > 8:
    return False
  return luhn_validate(digits)


def format_plusgiro_number(value: str) -> str:
  """The hyphen before the check digit ("45674" -> "4567-4"); invalid lengths unchanged."""
  digits = _SEPARATORS.sub("", value)
  if len(digits) < 2 or len(digits) > 8:
    return value
  return digits[:-1] + "-" + digits[-1:]


# -- OCR reference --


def generate_ocr_reference(invoice_number: str) -> str:
  """The invoice number's digits with a Luhn check digit appended (2-25 digits); the input unchanged when it has no
  digits or more than 24."""
  digits = _NON_DIGITS.sub("", invoice_number)
  if len(digits) == 0 or len(digits) > 24:
    return invoice_number
  return digits + str(int(luhn_check_digit(digits)))


def generate_length_digit_ocr_reference(invoice_number: str) -> str | None:
  """The OCR reference with Bankgirot's length digit: the invoice number's digits, the whole reference's length (number,
  length digit and check digit) modulo 10, then the Luhn check digit over both, so invoice 316 is paid as 31658. None
  when the number has no digits or more than 23, the most a reference part may have.

  Source: Bankgirot, "Bankgiro Inbetalningar Användarmanual" (oktober 2023), 5.2.1 and 5.2.3."""
  digits = _NON_DIGITS.sub("", invoice_number)
  if len(digits) == 0 or len(digits) > 23:
    return None
  payload = digits + str((len(digits) + 2) % 10)
  return payload + str(int(luhn_check_digit(payload)))


def validate_ocr_reference(ocr: str) -> bool:
  """A Swedish OCR reference: 2-25 ASCII digits with a valid Luhn check digit."""
  if not _ALL_DIGITS.match(ocr):
    return False
  if len(ocr) < 2 or len(ocr) > 25:
    return False
  return luhn_validate(ocr)
