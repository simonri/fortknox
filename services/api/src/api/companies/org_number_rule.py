"""The org number rule (port of src/lib/company/org-number-rule.ts, tenancy.api.06, ported early by tenancy.delta.07 for
the settings save and the Bolagsuppgifter fetch).

The org number is the company's legal identifier: changing it would orphan vouchers, SIE history and tax filings. It is
writable only while the company has no valid one (normalize_org_number on either stored copy), and never replaced once
it has. A company without one fills it in itself, with a number that has a valid check digit and fits the legal form:
the owner's personnummer for a form that uses one, a legal person's number for every other. One rule, on every door.
"""

from dataclasses import dataclass
from typing import Any, Literal

from api.common.invariants.org_number import normalize_org_number, org_number_key, strip_org_number_formatting
from api.common.zod import compile_js_regex, js_trim
from api.companies.entity_type import is_entity_type, uses_personnummer_as_org_number
from api.customers.personal_number_shape import looks_like_swedish_personal_number

type OrgNumberRefusalCode = Literal[
  "SETTINGS_ORG_NUMBER_LOCKED",
  "SETTINGS_ORG_NUMBER_INVALID",
  "SETTINGS_ORG_NUMBER_PERSONNUMMER_REQUIRED",
  "SETTINGS_ORG_NUMBER_LEGAL_ENTITY_REQUIRED",
]

_LEGAL_PERSON_FORM = compile_js_regex(r"^(16)?\d{10}$")


@dataclass(frozen=True, slots=True)
class OrgNumberChange:
  """What writing a number does: 'unchanged' (nothing to write), 'fill' with the ten-digit `value`, or 'refused' with
  a settings refusal `code`."""

  kind: Literal["unchanged", "fill", "refused"]
  value: str | None = None
  code: OrgNumberRefusalCode | None = None


@dataclass(frozen=True, slots=True)
class NewOrgNumberCheck:
  ok: bool
  value: str | None = None
  code: OrgNumberRefusalCode | None = None


def _swedish_number_kind(raw: str | None) -> Literal["legal_person", "person", "none"]:
  """swedishNumberKind (lib/invariants/org-number.ts, platform's, not yet in api.common.invariants.org_number): whom a
  Swedish number belongs to, from the number alone (SFS 1974:174 2 §)."""
  key = org_number_key(raw)
  if not raw or key is None:
    return "none"
  if int(key[2]) < 2:
    return "person" if looks_like_swedish_personal_number(raw) else "none"
  return "legal_person" if _LEGAL_PERSON_FORM.search(strip_org_number_formatting(raw)) else "none"


def locked_org_number(stored_settings: str | None, stored_company: str | None) -> str | None:
  """The valid number on either stored copy (the settings copy first), ten digits; None while neither holds one."""
  return normalize_org_number(stored_settings) or normalize_org_number(stored_company)


def check_new_org_number(raw: str | None, entity_type: Any) -> NewOrgNumberCheck:
  """A number to fill in: a valid check digit, and the kind of number the legal form uses (skipped when the form is
  unknown)."""
  value = normalize_org_number(raw)
  if value is None:
    return NewOrgNumberCheck(ok=False, code="SETTINGS_ORG_NUMBER_INVALID")
  if not is_entity_type(entity_type):
    return NewOrgNumberCheck(ok=True, value=value)
  kind = _swedish_number_kind(value)
  if uses_personnummer_as_org_number(entity_type):
    return NewOrgNumberCheck(ok=True, value=value) if kind == "person" else NewOrgNumberCheck(ok=False, code="SETTINGS_ORG_NUMBER_PERSONNUMMER_REQUIRED")
  return NewOrgNumberCheck(ok=True, value=value) if kind == "legal_person" else NewOrgNumberCheck(ok=False, code="SETTINGS_ORG_NUMBER_LEGAL_ENTITY_REQUIRED")


def decide_org_number_change(*, incoming: str | None, stored_settings: str | None, stored_company: str | None, entity_type: Any) -> OrgNumberChange:
  """What writing `incoming` does. The form sending the stored settings value back is no change, whatever that value
  is; a valid stored number (either copy) locks the field, the same number in another form being no change; otherwise
  a number that passes check_new_org_number is filled in."""
  incoming_trimmed = js_trim(incoming or "")
  if incoming_trimmed == js_trim(stored_settings or ""):
    return OrgNumberChange(kind="unchanged")

  locked = locked_org_number(stored_settings, stored_company)
  if locked is not None:
    if org_number_key(incoming_trimmed) == locked:
      return OrgNumberChange(kind="unchanged")
    return OrgNumberChange(kind="refused", code="SETTINGS_ORG_NUMBER_LOCKED")

  checked = check_new_org_number(incoming_trimmed, entity_type)
  if checked.ok:
    return OrgNumberChange(kind="fill", value=checked.value)
  return OrgNumberChange(kind="refused", code=checked.code)
