"""The party type an imported register row gets when its file names none (port of src/lib/import/shared/classify.ts)."""

import re
from typing import Literal

from api.common.invariants.org_number import swedish_number_kind
from api.common.zod import js_trim

type ImportedBusinessType = Literal["swedish_business", "eu_business", "non_eu_business"]
type ImportedCustomerType = Literal["individual"] | ImportedBusinessType

# EU VAT number prefixes but SE; XI is Northern Ireland.
EU_VAT_PREFIXES = frozenset("AT BE BG CY CZ DE DK EE EL ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SI SK XI".split())

# Names of countries outside the EU: best effort.
_NON_EU_NAMES = re.compile(r"norge|norway|usa|kanada|canada|storbritannien|uk|united kingdom", re.IGNORECASE)


def _foreign_type(vat_number: str | None, country: str | None, *, shortest_name: int) -> ImportedBusinessType | None:
  """The type the VAT number's prefix says, then the country; None when neither says the party is foreign."""
  prefix = re.match(r"[A-Z]{2}", js_trim(vat_number).upper()) if vat_number else None
  if prefix and prefix.group() != "SE":
    return "eu_business" if prefix.group() in EU_VAT_PREFIXES else "non_eu_business"
  place = js_trim(country).upper() if country else ""
  if place and place not in ("SE", "SVERIGE", "SWEDEN"):
    if len(place) == 2 and place in EU_VAT_PREFIXES:
      return "eu_business"
    if len(place) >= shortest_name and _NON_EU_NAMES.search(place):
      return "non_eu_business"
  return None


def classify_customer(*, org_number: str | None, vat_number: str | None, country: str | None = None) -> ImportedCustomerType:
  """classifyCustomer: a foreign business by its VAT prefix or country, a private person by a personnummer-shaped number,
  otherwise a Swedish business."""
  # "UK" is read as a name for a supplier only.
  if foreign := _foreign_type(vat_number, country, shortest_name=3):
    return foreign
  return "individual" if swedish_number_kind(org_number) == "person" else "swedish_business"


def classify_supplier(*, org_number: str | None, vat_number: str | None, country: str | None = None) -> ImportedBusinessType:
  """classifySupplier: never a private person, since a sole trader is a business under its personnummer."""
  return _foreign_type(vat_number, country, shortest_name=2) or "swedish_business"
