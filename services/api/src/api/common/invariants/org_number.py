"""Swedish org number keys (part of lib/invariants/org-number.ts, ported early by platform.api.02).

Only the Luhn-free helpers are here; normalizeOrgNumber, isValidOrgNumber, hasInvalidOrgNumberCheckDigit,
formatOrgNumberDisplay and toRedovisare12 need bankgiro/luhn (purchasing) or company/entity-type (tenancy) and go
with platform.api.06.
"""

from api.common.zod import compile_js_regex

_SEPARATORS = compile_js_regex(r"[\s-]")
_TEN = compile_js_regex(r"^\d{10}$")
_TWELVE = compile_js_regex(r"^\d{12}$")
_CENTURY_TWELVE = compile_js_regex(r"^(16|18|19|20)\d{10}$")
_REGISTRATION = compile_js_regex(r"^(18|19|20)\d{14}$")


def strip_org_number_formatting(raw: str) -> str:
  return _SEPARATORS.sub("", raw)


def is_org_number_shaped(raw: str | None) -> bool:
  if not raw:
    return False
  cleaned = strip_org_number_formatting(raw)
  return bool(_TEN.search(cleaned) or _TWELVE.search(cleaned))


def org_number_key(raw: str | None) -> str | None:
  """The 10 significant digits of an org number (a 12-digit form only with a 16/18/19/20 prefix), or None."""
  if not raw:
    return None
  cleaned = strip_org_number_formatting(raw)
  if _TEN.search(cleaned):
    return cleaned
  if _CENTURY_TWELVE.search(cleaned):
    return cleaned[2:]
  return None


def registration_number_key(raw: str | None) -> str | None:
  if not raw:
    return None
  cleaned = strip_org_number_formatting(raw)
  if _REGISTRATION.search(cleaned):
    return cleaned[2:12]
  return org_number_key(cleaned)
