"""The identifiers Kivra and Billo address companies and people by (port of src/lib/digital-mailboxes/identifiers.ts).

Both name a Swedish company by its VAT-number shape, `SE` + the ten-digit organisationsnummer + `01`, even in fields called `orgnr`;
Billo's partner and mailbox APIs take the plain organisationsnummer. People are always the twelve-digit personnummer (YYYYMMDDNNNN)."""

from collections.abc import Mapping

from api.common.invariants.org_number import normalize_org_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.customers.personal_number_shape import expand_personnummer_to_12
from api.salary.personnummer import validate_personnummer

_VAT_NUMBER = js_re(r"^SE(\d{10})01$")
_EMAIL = js_re(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_WHITESPACE = js_re(r"\s")
_NON_DIGIT = js_re(r"\D")
_E164 = js_re(r"^\+[1-9]\d{7,14}$")


def swedish_vat_number(org_number: str | None) -> str | None:
  """`SE442005920801` for an organisationsnummer in any common shape; None when it is not one."""
  ten = normalize_org_number(org_number)
  return f"SE{ten}01" if ten else None


def org_number_from_vat_number(vat_number: str | None) -> str | None:
  """The ten-digit organisationsnummer inside a Swedish VAT number, or None."""
  match = _VAT_NUMBER.search(_WHITESPACE.sub("", vat_number or "").upper())
  return match.group(1) if match else None


def personnummer12(value: str | None) -> str | None:
  """The twelve-digit personnummer, or None when the value is not a valid one."""
  if not value:
    return None
  twelve = expand_personnummer_to_12(value)
  if not twelve:
    return None
  return twelve if validate_personnummer(twelve)["valid"] else None


def payslip_employer_contact(employer: Mapping[str, str | None]) -> dict[str, str] | None:
  """The employer's address, email and phone as a payslip carries them (`{streetAddress, postalCode, city, email, phone}`), or None
  while any of them is missing or not usable. The phone goes in national form: Kivra's telephone pattern takes a number that starts
  with a digit however its `+` branch is read."""
  street_address, postal_code, city, email = (js_trim(employer.get(key) or "") for key in ("streetAddress", "postalCode", "city", "email"))
  e164 = phone_to_e164(employer.get("phone"))
  if not street_address or not postal_code or not city or not email or not _EMAIL.search(email) or not e164:
    return None
  return {
    "streetAddress": street_address,
    "postalCode": postal_code,
    "city": city,
    "email": email,
    "phone": f"0{e164[3:]}" if e164.startswith("+46") else e164,
  }


def phone_to_e164(raw: str | None) -> str | None:
  """A Swedish mobile number as E.164 (+46...), or None when it is not one Billo accepts."""
  if not raw:
    return None
  trimmed = js_trim(raw)
  digits = _NON_DIGIT.sub("", trimmed)
  if not digits:
    return None
  if trimmed.startswith("+"):
    digits = f"+{digits}"
  elif digits.startswith("00"):
    digits = f"+{digits[2:]}"
  elif digits.startswith("0"):
    digits = f"+46{digits[1:]}"
  elif digits.startswith("46"):
    digits = f"+{digits}"
  else:
    return None
  return digits if _E164.search(digits) else None
