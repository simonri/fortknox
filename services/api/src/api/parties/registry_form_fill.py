"""Parties: filling a customer or supplier form from the register (port of src/lib/parties/registry-form-fill.ts,
ported early by parties.api.01).

Which numbers may be looked up at all, and which fields a found company fills. Pure: form values in, patch out. A
lookup result is the TS object: {found: True, orgNumber, name, registry} or {found: False, orgNumber}.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.common.invariants.org_number import normalize_org_number
from api.common.zod import js_trim
from api.customers.personal_number_shape import looks_like_swedish_personal_number
from api.parties.registry_summary import contact_fill, from_registry
from api.parties.scb.org_number import is_legal_person_org_number

type RegistryFormField = Literal["name", "email", "phone", "address_line1", "address_line2", "postal_code", "city", "vat_number"]

REGISTRY_FORM_FIELDS: tuple[RegistryFormField, ...] = ("name", "email", "phone", "address_line1", "address_line2", "postal_code", "city", "vat_number")


def registry_lookup_key(org_number: str | None) -> str | None:
  """The canonical ten digits when the typed value is a complete org number of a Swedish legal person with a valid
  check digit; None for anything else. A personnummer is never a key: it must not reach the register."""
  canonical = normalize_org_number(org_number)
  if not canonical:
    return None
  if not is_legal_person_org_number(canonical) or looks_like_swedish_personal_number(canonical):
    return None
  return canonical


def registry_form_fill(
  current: Mapping[str, str], now: Mapping[str, Any], before: Mapping[str, Any] | None, fields: Sequence[str] = REGISTRY_FORM_FIELDS
) -> dict[str, str]:
  """Which fields to set after a lookup. A field is filled when it is empty, or when it still holds what the previous
  lookup put there; a value the person typed is never replaced. `fields` is what the form shows."""
  out: dict[str, str] = {}

  def untouched(value: str, previous: str | None) -> bool:
    return js_trim(value) == "" or from_registry(value, previous)

  before_registry = before["registry"] if before else None
  if now.get("name") and untouched(current["name"], before.get("name") if before else None) and not from_registry(current["name"], now["name"]):
    out["name"] = now["name"]

  vat = now["registry"].get("vat_number")
  if vat and untouched(current["vat_number"], before_registry.get("vat_number") if before_registry else None) and not from_registry(current["vat_number"], vat):
    out["vat_number"] = vat

  contact = contact_fill(
    {k: current[k] for k in ("email", "phone", "address_line1", "address_line2", "postal_code", "city")},
    now["registry"]["contact"],
    before_registry["contact"] if before_registry else None,
  )
  for key, value in contact.items():
    out[key] = value if value is not None else ""

  shown = set(fields)
  return {k: v for k, v in out.items() if k in shown}


def describe_filled_fields(filled: Sequence[str]) -> list[Literal["name", "address", "email", "phone", "vat_number"]]:
  """The filled fields as the note under the org number lists them: the four address columns collapse into one
  "adress", in a fixed order."""
  s = set(filled)
  out: list[Literal["name", "address", "email", "phone", "vat_number"]] = []
  if "name" in s:
    out.append("name")
  if s & {"address_line1", "address_line2", "postal_code", "city"}:
    out.append("address")
  if "email" in s:
    out.append("email")
  if "phone" in s:
    out.append("phone")
  if "vat_number" in s:
    out.append("vat_number")
  return out
