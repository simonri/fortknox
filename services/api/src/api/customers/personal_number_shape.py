"""Shape detection for Swedish personal identity numbers submitted where an organisationsnummer belongs (port of
src/lib/customers/personal-number-shape.ts).

A legal-entity organisationsnummer always carries 20 or higher in its "month" position (SFS 1974:174 2 §), while a
personnummer has a real calendar month 01-12 (samordningsnummer offsets the day by 60 instead). That makes the two
distinguishable without a checksum: any 10- or 12-digit value with a month of 01-12 and a plausible day is a personal
identity number, never a company.

Used by the two predicates below: one decides where such a value may be stored, the other decides where it has to be
masked on read (GDPR art. 5.1 c data minimisation). Crypto-free, like mask_personal_number.
"""

from datetime import datetime
from typing import Any

from api.common.js_regex import js_re
from api.common.port_stub import PortStub

_SEPARATORS = js_re(r"[\s+-]")
_TEN_OR_TWELVE = js_re(r"^(\d{10}|\d{12})$")
_WHITESPACE = js_re(r"\s+")
_NON_DIGIT = js_re(r"\D")


def looks_like_swedish_personal_number(value: str) -> bool:
  digits = _SEPARATORS.sub("", value)
  if not _TEN_OR_TWELVE.search(digits):
    return False

  if len(digits) == 12:
    # 12-digit organisationsnummer are written with a '16' century prefix (Skatteverket convention); personnummer
    # centuries are 18/19/20.
    century = digits[:2]
    if century not in ("18", "19", "20"):
      return False

  body = digits[2:] if len(digits) == 12 else digits
  month = int(body[2:4])
  day = int(body[4:6])

  if month < 1 or month > 12:
    return False

  # Day 1-31 for a personnummer, 61-91 for a samordningsnummer (+60 offset).
  birth_day = day - 60 if day > 60 else day
  return 1 <= birth_day <= 31


# Customer types whose org_number can never legitimately be a personnummer. A Swedish enskild firma has no separate
# organisationsnummer: its owner's personnummer IS the firm's org number, so a personnummer-shaped value on
# customer_type='swedish_business' is that customer's correct identifier. A foreign business has a foreign
# registration number, so a Swedish personnummer there is always a mistake or a privatperson filed under the wrong type.
FOREIGN_BUSINESS_CUSTOMER_TYPES = frozenset({"eu_business", "non_eu_business"})


def _non_blank(value: Any) -> bool:
  # typeof orgNumber === 'string' && orgNumber.trim() !== ''
  return isinstance(value, str) and js_re(r"^\s*$").search(value) is None


def is_personal_number_org_number_disallowed(customer_type: str | None, org_number: str | None) -> bool:
  """True when a personnummer-shaped org_number must be refused outright: the single predicate every write path
  shares. An individual is not listed: there the value is moved into personal_number (org_number_holds_personal_number)."""
  return (
    isinstance(customer_type, str)
    and customer_type in FOREIGN_BUSINESS_CUSTOMER_TYPES
    and _non_blank(org_number)
    and looks_like_swedish_personal_number(org_number)  # type: ignore[arg-type]
  )


def org_number_is_personal_identifier(org_number: str | None) -> bool:
  """True when a row's org_number identifies a natural person and a LIST surface must therefore mask it (GDPR art.
  5.1 c), whatever the customer type: an enskild firma stored as swedish_business, a legacy individual row, or a legacy
  foreign-business row written before that was refused. No checksum: a mistyped personnummer is still a person's
  number, and a legal person's org number can never match (its month position is 20 or more)."""
  return _non_blank(org_number) and looks_like_swedish_personal_number(org_number)  # type: ignore[arg-type]


def org_number_holds_personal_number(customer_type: str | None, org_number: str | None) -> bool:
  """True when a customer row's org_number is really its personnummer: an individual with a personnummer-shaped
  value. Every write path moves it into personal_number (encrypted) and leaves org_number empty."""
  return customer_type == "individual" and _non_blank(org_number) and looks_like_swedish_personal_number(org_number)  # type: ignore[arg-type]


def is_org_number_refused_on_individual(customer_type: str | None, org_number: str | None) -> bool:
  """An individual (privatperson) has no org number: anything there that is not its personnummer is refused. The
  f55bc8614 pin's rule, ported early by platform.delta.03 for lib/api/schemas.ts (stubs/platform.csv)."""
  return customer_type == "individual" and _non_blank(org_number) and not looks_like_swedish_personal_number(org_number)  # type: ignore[arg-type]


def normalize_rerouted_personal_number(org_number: str) -> str:
  """The personnummer as stored once lifted out of org_number: separators kept, whitespace dropped ("19900101 1234"
  passes the shape check yet fails PERSONAL_NUMBER_INPUT_RE and the legacy-plaintext reveal regex)."""
  return _WHITESPACE.sub("", org_number)


def personal_number_digits(value: str) -> str:
  """Digits only, for comparing a personnummer across its written forms."""
  return _NON_DIGIT.sub("", value)


def expand_personnummer_to_12(value: str, now: datetime | None = None) -> str | None:
  """A personnummer (10 or 12 digits, optional -/+ separator) as 12 digits, the century of a 10-digit value inferred
  the Skatteverket way: the most recent birth date not after today in Stockholm, a further hundred years back for
  '+'. None when the input has neither shape. Owned by parties (src/lib/invariants/personal-number-shape.ts at
  f55bc8614); a stub for platform.delta.07's to_redovisare12 until parties brings this module to the pin."""
  raise PortStub("src/lib/invariants/personal-number-shape.ts:expandPersonnummerTo12")
