"""Leveransadress per invoice, crm#1547 (lib/invoices/delivery-address.ts, invoicing.api.23).

Typed stub: only the wire schema lib/api/schemas.ts reads at the f55bc8614 pin and the normalisation its transform
runs, ported early by platform.delta.03 (stubs/platform.csv), and deliveryAddressLines, which the invoice PDF prints
(invoicing.delta.10).
"""

from collections.abc import Callable
from typing import Annotated, Any, TypedDict

from pydantic import AfterValidator, ConfigDict

from api.common.zod import ZodModel, ZString, js_trim, max_len, regex, trim, union_branch, zod_issue
from api.invoices.postal_address import postal_place_line
from api.vat import service as vat_service


class InvoiceDeliveryAddress(TypedDict):
  name: str | None
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  # ISO 3166-1 alpha-2; None = not stated (read as the customer's country).
  country: str | None


# The longest each text part may be: one table for the wire schema and the invoice editor's inputs.
DELIVERY_ADDRESS_MAX_LENGTH = {"name": 200, "address_line1": 200, "address_line2": 200, "postal_code": 20, "city": 100}

_COUNTRY_SHAPE = regex(r"^[A-Za-z]{2}$", "delivery_address.country must be an ISO 3166-1 alpha-2 code").func


@union_branch
def _country(value: str) -> str:
  """z.union([z.string().trim().regex(...).transform(normalizeCountryCode).refine(isAssignedCountryCode), z.literal('')])."""
  if value == "":
    return value
  shaped = _COUNTRY_SHAPE(js_trim(value))
  normalized = vat_service.normalize_country_code(shaped)
  if not vat_service.is_assigned_country_code(normalized):
    raise zod_issue("custom", "delivery_address.country must be an assigned ISO 3166-1 alpha-2 country code")
  return normalized  # type: ignore[return-value]


def normalize_delivery_address(raw: Any) -> InvoiceDeliveryAddress | None:
  """The stored form: trimmed parts, None for empty, None for an address with nothing in it."""
  if not isinstance(raw, dict):
    return None

  def part(key: str) -> str | None:
    value = raw.get(key)
    return js_trim(value) if isinstance(value, str) and js_trim(value) != "" else None

  country = part("country")
  address: InvoiceDeliveryAddress = {
    "name": part("name"),
    "address_line1": part("address_line1"),
    "address_line2": part("address_line2"),
    "postal_code": part("postal_code"),
    "city": part("city"),
    "country": country.upper() if country is not None else None,
  }
  has_content = address["name"] or address["address_line1"] or address["address_line2"] or address["postal_code"] or address["city"]
  return address if has_content else None


def delivery_address_lines(
  raw: Any, home_country: str = "SE", country_name: Callable[[str], str] = lambda code: code, buyer_country: str | None = None
) -> list[str]:
  """The lines the documents print under "Leveransadress". The place line follows the address's own country, else the
  buyer's; the country is a line of its own (through `country_name`) only when it differs from the seller's."""
  address = normalize_delivery_address(raw)
  if address is None:
    return []
  own = address["country"]
  place = postal_place_line({"postal_code": address["postal_code"], "city": address["city"], "country": own if own is not None else buyer_country})
  country = country_name(own) if own and own != home_country.upper() else None
  return [line for line in (address["name"], address["address_line1"], address["address_line2"], place, country) if line]


def _text(n: int) -> Any:
  return Annotated[ZString, trim(), max_len(n)] | None


class _DeliveryAddressFields(ZodModel):
  """The wire shape: every part optional, empty strings read as not set; unknown keys refused (.strict())."""

  model_config = ConfigDict(extra="forbid")

  name: _text(200) = None  # type: ignore[valid-type]
  address_line1: _text(200) = None  # type: ignore[valid-type]
  address_line2: _text(200) = None  # type: ignore[valid-type]
  postal_code: _text(20) = None  # type: ignore[valid-type]
  city: _text(100) = None  # type: ignore[valid-type]
  country: Annotated[ZString, AfterValidator(_country)] | None = None


def _normalize(value: _DeliveryAddressFields) -> InvoiceDeliveryAddress | None:
  from api.common.zod import zod_output

  return normalize_delivery_address(zod_output(value))


# A body with nothing in it is no delivery address (None), so {} clears it like null does.
type InvoiceDeliveryAddressSchema = Annotated[_DeliveryAddressFields, AfterValidator(_normalize)]
