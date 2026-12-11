"""Swedish organisationsnummer / personnummer: the one place that decides what "a valid org number" means (port of
lib/invariants/org-number.ts; the Luhn-free key helpers were ported early by platform.api.02).

The rule:
- Canonical storage form is 10 digits, no separators (5560125790).
- Input may arrive as 10 or 12 digits, with spaces or hyphens; both normalize to the same 10 digits, the century
  prefix dropped. `org_number_key` is the only reducer: `same_org_number`, `party_org_key`, `swedish_number_kind`
  and `normalize_org_number` are built on it.
- The last digit is a Luhn (mod-10) check digit.

Deliberate asymmetry: `normalize_org_number` (Luhn-checked) guards data coming in; the export-time converter
`to_redovisare12` never looks at the check digit, because a failed export at a deadline is worse than a number
Skatteverket rejects with its own message. Tighten the intake, not the outflow.

It does ask whom the number belongs to. A filing or a payment under the wrong party is worse than a refusal, and a
number that fits no party cannot have filed: none of the companies this stops had filed through us (2026-11-01).

The Luhn check is purchasing's (lib/bankgiro/luhn.ts), the entity-type rule tenancy's (lib/company/entity-type.ts)
and the personnummer shape and century parties' (lib/invariants/personal-number-shape.ts); all are looked up at call
time, so a stub answers until its owner lands.
"""

from typing import Literal, cast

from api.common.structured_errors import get_error_entry
from api.common.zod import compile_js_regex
from api.companies import service as companies_service
from api.companies.service import EntityType
from api.customers import personal_number_shape
from api.payment_files import service as payment_files_service

_SEPARATORS = compile_js_regex(r"[\s-]")
_CENTENARIAN_PLUS = compile_js_regex(r"^(\d{6})\+(\d{4})$")
_TEN = compile_js_regex(r"^\d{10}$")
_CENTURY_TWELVE = compile_js_regex(r"^(16|18|19|20)\d{10}$")
_LEGAL_PERSON_FORM = compile_js_regex(r"^(16)?\d{10}$")
_NOT_ALPHANUMERIC = compile_js_regex(r"[^0-9A-Za-z]")
# An enskild firma's registration number as TIC returns it: the century-prefixed personnummer and a 4-digit serial.
_SOLE_TRADER_REGISTRATION = compile_js_regex(r"^(18|19|20)\d{14}$")


def strip_org_number_formatting(raw: str) -> str:
  """Strip the separators users and provider APIs put in org numbers: whitespace, hyphens, and the plus of
  YYMMDD+NNNN, the written form of a personnummer whose holder has turned 100. A plus anywhere else stays, so a phone
  number in the field is not read as a number. Does not validate."""
  return _CENTENARIAN_PLUS.sub(r"\1\2", _SEPARATORS.sub("", raw), count=1)


def is_org_number_shaped(raw: str | None) -> bool:
  """True when the input is structurally an org number: `org_number_key` reads it, whatever its check digit."""
  return org_number_key(raw) is not None


def org_number_key(raw: str | None) -> str | None:
  """The 10 significant digits of an org number (a 12-digit form only with a 16/18/19/20 prefix), or None.

  No Luhn check on purpose: the key answers "do these two strings denote the same counterparty"."""
  if not raw:
    return None
  cleaned = strip_org_number_formatting(raw)
  if _TEN.search(cleaned):
    return cleaned
  if _CENTURY_TWELVE.search(cleaned):
    return cleaned[2:]
  return None


def registration_number_key(raw: str | None) -> str | None:
  """`org_number_key` for a Bolagsverket registration number as TIC returns it: a sole trader's 16 digits
  (century-prefixed personnummer + 4-digit serial) key to the stored 10-digit personnummer."""
  if not raw:
    return None
  cleaned = strip_org_number_formatting(raw)
  if _SOLE_TRADER_REGISTRATION.search(cleaned):
    return cleaned[2:12]
  return org_number_key(cleaned)


def same_registration(a: str | None, b: str | None) -> bool:
  """Whether two registration numbers as TIC returns them name one registration: the same `registration_number_key`
  and, for an enskild firma, the same whole number (century, personnummer and serial). A person can register a firm
  more than once, and Lens holds each registration (...0001, ...0002) as its own company under the one personnummer
  the key reduces them to. A number without a serial is not the same as one with it. A side with nothing readable on
  it is not the same as anything."""
  key = registration_number_key(a)
  return key is not None and key == registration_number_key(b) and _sole_trader_registration(a) == _sole_trader_registration(b)


def _sole_trader_registration(raw: str | None) -> str | None:
  """An enskild firma's whole registration number, separators stripped, or None for any other shape."""
  cleaned = strip_org_number_formatting(raw) if raw else ""
  return cleaned if _SOLE_TRADER_REGISTRATION.search(cleaned) else None


def normalize_org_number(raw: str | None) -> str | None:
  """The canonical 10-digit storage form: `org_number_key` plus the check digit, so it accepts exactly the written
  forms the key reads and nothing a key would refuse. None for any other length, non-digit content, a 12-digit value
  without a 16, 18, 19 or 20 in front, or a wrong Luhn check digit."""
  key = org_number_key(raw)
  return key if key is not None and payment_files_service.luhn_validate(key) else None


def is_valid_org_number(raw: str | None) -> bool:
  """True when `normalize_org_number` accepts the input."""
  return normalize_org_number(raw) is not None


def has_invalid_org_number_check_digit(raw: str | None) -> bool:
  """Shaped like an org number but with a wrong check digit, so a validator can say WHICH problem the user has."""
  return is_org_number_shaped(raw) and not is_valid_org_number(raw)


def same_org_number(a: str | None, b: str | None) -> bool:
  """Whether two written numbers are the same number: `party_org_key` on both sides, so 556677-8899, 5566778899 and
  165566778899 are one number and BE0123456789 and FR0123456789 are two. A side with nothing on it is not the same as
  anything."""
  key = party_org_key(a)
  return key is not None and key == party_org_key(b)


def party_org_key(value: str | None) -> str | None:
  """What decides that two register cards are one party: the 10-digit key for a Swedish number, the letters and
  digits in upper case for any other, so a foreign registration number keeps its country and two countries' numbers
  with the same digits stay two parties. Mirrored by public.party_org_key."""
  if not value:
    return None
  return org_number_key(value) or (_NOT_ALPHANUMERIC.sub("", value).upper() or None)


type SwedishNumberKind = Literal["legal_person", "person", "none"]


def swedish_number_kind(raw: str | None) -> SwedishNumberKind:
  """Whom a Swedish number belongs to, from the number alone (SFS 1974:174 2 §).

  A legal person's number has 20 or more where a birth date has its month, and the century form of it starts with
  16. A natural person's has a real month and a plausible day (`looks_like_swedish_personal_number`), with a 18, 19
  or 20 century in the 12-digit form. Everything else is `none`: not a number we can read, a 16 in front of a birth
  date, a birth century in front of a company. No check digit: a mistyped personnummer is still a person's number,
  so a door that needs a valid number asks `normalize_org_number` as well."""
  key = org_number_key(raw)
  if not raw or key is None:
    return "none"
  if int(key[2]) < 2:
    return "person" if personal_number_shape.looks_like_swedish_personal_number(raw) else "none"
  return "legal_person" if _LEGAL_PERSON_FORM.search(strip_org_number_formatting(raw)) else "none"


def is_legal_person_org_number(raw: str | None) -> bool:
  """True when the number belongs to a legal person (`swedish_number_kind`)."""
  return swedish_number_kind(raw) == "legal_person"


def format_org_number_display(raw: str | None) -> str:
  """NNNNNN-NNNN for display, whichever form it is stored in; the input unchanged when `org_number_key` cannot read
  it, rather than print ten digits that are somebody else's number ('' for an empty one)."""
  if not raw:
    return ""
  key = org_number_key(raw)
  if key is None:
    return raw
  return f"{key[:6]}-{key[6:]}"


class FilingIdentityError(Exception):
  """The stored number cannot carry a filing or a payment under the company's legal form. The registry code takes
  the refusal to the screen, with its way out: a valid number is locked and a change of form needs empty books, so
  for most of these support is the only door."""

  code = "FILING_IDENTITY_REFUSED"

  def __init__(self) -> None:
    entry = get_error_entry("FILING_IDENTITY_REFUSED")
    super().__init__(entry.message_sv if entry is not None else "")


def to_redovisare12(org_number: str, entity_type: EntityType) -> str:
  """The 12-digit identity a filing carries for the company, the one conversion every Skatteverket-bound door uses
  (the VAT and AGI APIs, the AGI file, both SRU files and the skattekonto OCR).

  Whom the number belongs to decides (`swedish_number_kind`), and the identity has to fit the legal form:
  - A legal person's number takes 16 (5020000013 -> 165020000013) under every form: the number names its owner, and
    a handelsbolag has no form of its own here, so it sits on enskild firma.
  - A natural person's number is the identity of a form that files on one, an enskild firma: the century stored,
    the exact answer, else the one `expand_personnummer_to_12` infers.
  - Everything else is refused, not converted. An AB holding a personnummer would file and pay under that person,
    and 16 in front of it names nobody.

  No check-digit validation: see the module docstring for why. Raises FilingIdentityError when the number does not
  fit."""
  kind = swedish_number_kind(org_number)
  if kind == "legal_person":
    return f"16{org_number_key(org_number)}"
  if kind != "person" or not companies_service.uses_personnummer_as_org_number(entity_type):
    raise FilingIdentityError()
  # The value as written: it holds the plus that says the owner has turned 100.
  return cast(str, personal_number_shape.expand_personnummer_to_12(org_number))
