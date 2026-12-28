"""src/lib/invoices/postal-address.ts (invoicing.api.25, ported early by invoicing.delta.10): a postal address as the
invoice and the app print it, in the convention of the address's country:

- Sweden and most of Europe: "postnummer ort" (111 22 Stockholm);
- the United States and Canada: "City, ST ZIP" (Bellevue, WA 98006), with the state or province (address_state).

The one place that knows the order.
"""

from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim
from api.vat import service as vat

# The countries whose addresses name a state or province, written "City, ST ZIP".
_CITY_STATE_ZIP_COUNTRIES = frozenset({"US", "CA"})


def address_has_state(country: str | None) -> bool:
  """Whether an address in this country carries a state or province (the customer form shows the field)."""
  return vat.normalize_country_code(country) in _CITY_STATE_ZIP_COUNTRIES


def _part(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


def postal_place_line(address: Mapping[str, Any]) -> str | None:
  """The line with the postal code and the town, or None when the address has neither. A state on an address outside the
  US and Canada (only the API can set one) follows the town."""
  postal_code, city, state = _part(address.get("postal_code")), _part(address.get("city")), _part(address.get("address_state"))
  if address_has_state(address.get("country")):
    state_and_zip = " ".join(p for p in (state, postal_code) if p)
    if city and state:
      return f"{city}, {state_and_zip}"
    return " ".join(p for p in (city, state_and_zip) if p) or None
  return " ".join(p for p in (postal_code, city, state) if p) or None


def format_postal_address(address: Mapping[str, Any], country_line: str | None = None) -> list[str]:
  """The address block's lines: the street lines, the place line, then `country_line` when the caller prints one (whether
  the country is printed, and in which language, is the caller's rule)."""
  lines = (_part(address.get("address_line1")), _part(address.get("address_line2")), postal_place_line(address), _part(country_line))
  return [line for line in lines if line is not None]
