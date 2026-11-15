"""Swedish organisationsnummer / personnummer: the one place that decides what "a valid org number" means (port of
lib/invariants/org-number.ts; the Luhn-free key helpers were ported early by platform.api.02).

The rule:
- Canonical storage form is 10 digits, no separators (5560125790).
- Input may arrive as 10 or 12 digits, with spaces or hyphens; both normalize to the same 10 digits, the century
  prefix dropped.
- The last digit is a Luhn (mod-10) check digit.

Deliberate asymmetry: `normalize_org_number` (Luhn-checked) guards data coming in; the export-time converter
`to_redovisare12` is structural only, because a failed export at a deadline is worse than a number Skatteverket
rejects with its own message. Tighten the intake, not the outflow.

The Luhn check is purchasing's (lib/bankgiro/luhn.ts) and the entity-type rule tenancy's
(lib/company/entity-type.ts); both are looked up at call time, so they are stubs until those modules land.
"""

from datetime import datetime

from api.common.zod import compile_js_regex
from api.companies import service as companies_service
from api.companies.service import EntityType
from api.payment_files import service as payment_files_service

_SEPARATORS = compile_js_regex(r"[\s-]")
_TEN = compile_js_regex(r"^\d{10}$")
_TWELVE = compile_js_regex(r"^\d{12}$")
_CENTURY_TWELVE = compile_js_regex(r"^(16|18|19|20)\d{10}$")
_REGISTRATION = compile_js_regex(r"^(18|19|20)\d{14}$")


def strip_org_number_formatting(raw: str) -> str:
  """Strip the separators (whitespace, hyphens) users and provider APIs put in org numbers. Does not validate."""
  return _SEPARATORS.sub("", raw)


def is_org_number_shaped(raw: str | None) -> bool:
  """True when the input is 10 or 12 digits after separators are stripped, regardless of check digit."""
  if not raw:
    return False
  cleaned = strip_org_number_formatting(raw)
  return bool(_TEN.search(cleaned) or _TWELVE.search(cleaned))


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
  if _REGISTRATION.search(cleaned):
    return cleaned[2:12]
  return org_number_key(cleaned)


def normalize_org_number(raw: str | None) -> str | None:
  """The canonical 10-digit storage form: 10 digits as is, 12 digits without the century prefix. None for any
  other length, non-digit content, or a wrong Luhn check digit."""
  if not raw:
    return None
  cleaned = strip_org_number_formatting(raw)
  if _TEN.search(cleaned):
    canonical = cleaned
  elif _TWELVE.search(cleaned):
    canonical = cleaned[2:]
  else:
    return None
  return canonical if payment_files_service.luhn_validate(canonical) else None


def is_valid_org_number(raw: str | None) -> bool:
  """True when `normalize_org_number` accepts the input."""
  return normalize_org_number(raw) is not None


def has_invalid_org_number_check_digit(raw: str | None) -> bool:
  """Shaped like an org number but with a wrong check digit, so a validator can say WHICH problem the user has."""
  return is_org_number_shaped(raw) and not is_valid_org_number(raw)


def format_org_number_display(raw: str | None) -> str:
  """NNNNNN-NNNN for display; the input unchanged when it is not org-number shaped ('' for an empty one)."""
  if not raw:
    return ""
  cleaned = strip_org_number_formatting(raw)
  ten = cleaned[2:] if _TWELVE.search(cleaned) else cleaned
  if not _TEN.search(ten):
    return raw
  return f"{ten[:6]}-{ten[6:]}"


def to_redovisare12(org_number: str, entity_type: EntityType) -> str:
  """Skatteverket's 12-digit "redovisare" form: prefix 16 for a juridisk person, 19/20 by century for an enskild
  firma's personnummer, a 12-digit input untouched. Structural only, no check digit.

  Raises ValueError (the TS's Error) when the input is not 10 or 12 digits after separators are stripped."""
  clean = strip_org_number_formatting(org_number)
  if _TWELVE.search(clean):
    return clean
  if not _TEN.search(clean):
    raise ValueError(f"Ogiltigt organisationsnummer: {org_number} (förväntar 10 eller 12 siffror)")
  # Juridiska personer (AB, förening) carry the fixed 16 prefix; only an enskild firma identifies by the owner's
  # personnummer.
  if not companies_service.uses_personnummer_as_org_number(entity_type):
    return f"16{clean}"
  # A two-digit year above the current one belongs to the previous century (born in 98 is 1998, not 2098). The
  # TS reads `new Date().getFullYear()` in the server's local time zone.
  year_digits = int(clean[:2])
  current_two_digit_year = datetime.now().year % 100
  prefix = "19" if year_digits > current_two_digit_year else "20"
  return f"{prefix}{clean}"
