"""Swedish VAT registration number (momsregistreringsnummer) helpers (src/lib/vat/vat-number.ts).

Canonical format per Skatteverket: "SE" + 10-digit identity + "01" = SE followed by exactly 12 digits, no spaces.
- Aktiebolag: the 10-digit organisationsnummer, used as-is.
- Enskild firma: the personnummer reduced to its 10-digit form (YYMMDD-NNNN). A 12-digit personnummer (YYYYMMDD-NNNN) has
  its birth-century prefix ('19'/'20') DROPPED first: including it would yield SE + 14 digits, which is invalid.

The "01" suffix is the registration serial; it is effectively always "01" for a single registration.
"""

from api.common.js_regex import js_re

_SE_VAT_PATTERN = js_re(r"^SE\d{12}$")
_SEPARATORS = js_re(r"[\s-]")


def normalize_vat_number(raw: str) -> str:
  """normalizeVatNumber: raw user/provider input in the canonical spaceless, uppercase form, whitespace and hyphens
  stripped (e.g. "se 556677-8899 01" gives "SE556677889901")."""
  return _SEPARATORS.sub("", raw).upper()


def is_valid_swedish_vat_number(value: str) -> bool:
  """isValidSwedishVatNumber: structural validity, the literal "SE" followed by exactly 12 digits."""
  return _SE_VAT_PATTERN.search(value) is not None


def derive_swedish_vat_number(org_number: str | None) -> str | None:
  """deriveSwedishVatNumber: the Swedish VAT number of an organisationsnummer or personnummer: "SE", the canonical 10-digit
  identity (normalize_org_number: century dropped for a 12-digit personnummer, Luhn-validated) and the "01" serial. None
  without a usable, structurally valid identity: callers leave the VAT number blank rather than persist a guess."""
  from api.common.invariants.org_number import normalize_org_number

  canonical = normalize_org_number(org_number)
  return f"SE{canonical}01" if canonical else None


def vat_registered_without_org_number(vat_registered: bool | None, org_number: str | None) -> bool:
  """vatRegisteredWithoutOrgNumber: whether a company would be VAT-registered without an organisationsnummer. Its
  momsregistreringsnummer, printed on every invoice (ML 17 kap 24 §), derives from that number, so the combination is
  refused wherever a company is created. Without VAT registration the number is optional and can be added in Settings
  later. Whether a given number is valid is normalize_org_number's rule, not this one."""
  from api.common.zod import js_trim

  return vat_registered is True and not (js_trim(org_number) if isinstance(org_number, str) else org_number)
