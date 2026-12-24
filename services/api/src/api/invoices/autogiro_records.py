"""src/lib/invoices/autogiro/records.ts (ported early by invoicing.api.15): fixed-width record primitives for Bankgirot's
Autogiro files, shared by the writer (files to Bankgirot) and the report parsers (files from Bankgirot).

Source: Bankgirot, "Bg Autogiro Teknisk manual" (november 2021),
https://www.bankgirot.se/globalassets/dokument/tekniska-manualer/autogiro_tekniskmanual_sv.pdf
6.1.3-6.1.4: every record is 80 positions, the transaction code (TK) in positions 1-2; files are ISO 8859-1 with <CRLF>
after each record. A numeric field (N) is right-aligned and zero-filled, an alphanumeric field (A) left-aligned and
blank-filled. Positions are the manual's (1-based, inclusive).
"""

import math
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from api.common.zod import js_trim
from api.money import round_ore
from api.payment_files.service import format_bankgiro_number, validate_bankgiro_number

RECORD_LENGTH = 80
LINE_END = "\r\n"

_DIGITS = re.compile(r"[0-9]+")
_LEADING_ZEROS = re.compile(r"^0+(?=[0-9])")
_BANKGIROT_TEXT = re.compile(r"[\x20-\x7EåäöéüÅÄÖÉÜ]*")


class AutogiroFormatError(Exception):
  """A value that cannot be written into an Autogiro record; the message is Swedish and names the field."""

  def __init__(self, message: str, field_name: str) -> None:
    super().__init__(message)
    self.message = message
    self.field = field_name


def field(line: str, from_: int, to: int) -> str:
  """Characters `from_`-`to` (the manual's 1-based inclusive positions). A trimmed line simply yields ''."""
  return line[from_ - 1 : to]


def numeric(value: str, width: int, name: str) -> str:
  """A numeric field: digits only, right-aligned and zero-filled to `width`."""
  if not _DIGITS.fullmatch(value):
    raise AutogiroFormatError(f"{name} får bara innehålla siffror.", name)
  if len(value) > width:
    raise AutogiroFormatError(f"{name} får vara högst {width} siffror.", name)
  return value.rjust(width, "0")


def alpha(value: str, width: int, name: str) -> str:
  """An alphanumeric field, left-aligned and blank-filled to `width`. Only characters ISO 8859-1 can carry are accepted,
  and among them only the printable ones the seal knows (7-bit ASCII and åäöéü in both cases): any other character would
  reach Bankgirot's seal as hex C3 and print as noise."""
  if len(value) > width:
    raise AutogiroFormatError(f"{name} får vara högst {width} tecken.", name)
  if not _BANKGIROT_TEXT.fullmatch(value):
    raise AutogiroFormatError(f"{name} innehåller ett tecken som Bankgirot inte tar emot.", name)
  return value.ljust(width)


def blank(width: int) -> str:
  return " " * width


def record(parts: list[str]) -> str:
  """Joins a record's fields and checks that it is exactly 80 positions; a mismatch is a bug in the caller."""
  line = "".join(parts)
  if len(line) != RECORD_LENGTH:
    raise ValueError(f"Autogiro record is {len(line)} positions, not {RECORD_LENGTH}: {line}")
  return line


def write_date(iso: str, name: str) -> str:
  """YYYY-MM-DD as ÅÅÅÅMMDD; the date must exist."""
  digits = iso.replace("-", "")
  if read_date(digits) != iso:
    raise AutogiroFormatError(f"{name} är inget giltigt datum (ÅÅÅÅ-MM-DD).", name)
  return digits


def read_date(value: str) -> str | None:
  """ÅÅÅÅMMDD as YYYY-MM-DD; None when it is not a real date."""
  digits = js_trim(value)
  if len(digits) != 8 or not _DIGITS.fullmatch(digits):
    return None
  iso = f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
  try:
    date.fromisoformat(iso)
  except ValueError:
    return None
  return iso


def write_amount(amount: Decimal | float, name: str) -> str:
  """A positive SEK amount as whole öre for a 12-position amount field (the last two digits are öre)."""
  if not math.isfinite(amount) or amount <= 0:
    raise AutogiroFormatError(f"{name} måste vara större än noll.", name)
  return numeric(str(int(round_ore(amount) * 100)), 12, name)


def read_amount(value: str) -> Decimal | None:
  """A zero-filled amount field as kronor; None when it is not digits."""
  ore = read_ore(value)
  return None if ore is None else Decimal(ore) / 100


def read_ore(value: str) -> int | None:
  """A zero-filled amount field as whole öre; None when it is not digits."""
  digits = js_trim(value)
  return int(digits) if _DIGITS.fullmatch(digits) else None


def read_number(value: str) -> str | None:
  """A zero-filled number without its padding ('0' when it is all zeros); None when it is not digits."""
  digits = js_trim(value)
  return _LEADING_ZEROS.sub("", digits) if _DIGITS.fullmatch(digits) else None


def read_bankgiro(value: str) -> str | None:
  """A zero-filled giro number: formatted when it is a valid bankgiro, else its digits; None when empty or zero."""
  digits = re.sub(r"[^0-9]", "", value).lstrip("0")
  if not digits:
    return None
  return format_bankgiro_number(digits) if validate_bankgiro_number(digits) else digits


def write_bankgiro(bankgiro: str, name: str) -> str:
  """The company's bankgiro for a 10-position field: it must carry a valid check digit."""
  digits = re.sub(r"[-\s]", "", bankgiro)
  if not validate_bankgiro_number(digits):
    raise AutogiroFormatError(f"{name} är inget giltigt bankgironummer.", name)
  return numeric(digits, 10, name)


@dataclass(frozen=True, slots=True)
class AutogiroBankAccount:
  clearing: str
  """Clearing number, 4 digits."""
  number: str
  """Account number without the clearing, digits only."""


def read_bank_account(value: str) -> AutogiroBankAccount | None:
  """A 16-position bank account field (clearing in the first 4, account right-aligned in the last 12); None when blank or
  zero."""
  digits = js_trim(value)
  if len(digits) != 16 or not _DIGITS.fullmatch(digits) or not digits.strip("0"):
    return None
  return AutogiroBankAccount(digits[:4], _LEADING_ZEROS.sub("", digits[4:]))


def read_identity_number(value: str) -> str | None:
  """A 12-position personnummer or organisationsnummer field: a personnummer is ÅÅÅÅMMDDNNNN, an organisationsnummer
  00NNNNNNNNNN, or 99NNNNNNNNNN in a mandate notice when the payer pays from its bankgiro. Returned as the 12 digits of a
  personnummer or the 10 of an organisationsnummer; None when blank."""
  digits = js_trim(value)
  if len(digits) != 12 or not _DIGITS.fullmatch(digits) or not digits.strip("0"):
    return None
  return digits[2:] if digits.startswith(("00", "99")) else digits


def read_text(value: str) -> str | None:
  """Free text: whitespace collapsed; None when blank."""
  return js_trim(re.sub(r"\s+", " ", value)) or None


@dataclass(frozen=True, slots=True)
class NumberedRecord:
  line: int
  """1-based line number in the file."""
  text: str


def split_records(content: str) -> list[NumberedRecord]:
  """The file's records with their line numbers: byte-order mark dropped, LF or CRLF, blank lines skipped."""
  lines = re.split(r"\r?\n", content.removeprefix("\ufeff"))
  return [NumberedRecord(i, line) for i, line in enumerate(lines, 1) if js_trim(line)]
