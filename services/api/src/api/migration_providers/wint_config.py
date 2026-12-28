"""Where WINT serves each resource (port of src/lib/providers/wint/config.ts; the base URL and the rate limit are
wint_client's).

WINT publishes no developer docs: the endpoints come from the partner-facing "v1" specification its API host serves
(https://api.wint.se/swagger/v1/swagger.json). The SIE export and IncomingInvoice exist only in its Full and Internal
specifications and are not used, so there is no supplier register, and wint_sie_builder renders the ledger as SIE from
/api/Voucher and /api/Account.

The mappers of wint/mapper.ts are stubs (PLAN 4.10) until import_export.api.15 part 2, the company's aside."""

from dataclasses import dataclass
from typing import Final

from api.common.port_stub import port_stub_callable
from api.migration_providers.company_information import map_wint_to_company_information
from api.migration_providers.provider_dto import ResourceConfig, ResourceType

_MAPPER: Final = "src/lib/providers/wint/mapper.ts"


@dataclass(frozen=True, slots=True, kw_only=True)
class WintResourceConfig(ResourceConfig):
  paginated: bool = False
  modified_param: str | None = None
  """The query parameter that lists only what changed since."""


WINT_RESOURCE_CONFIGS: Final[dict[ResourceType, WintResourceConfig]] = {
  ResourceType.SALES_INVOICES: WintResourceConfig(
    list_endpoint="/api/Invoice",
    detail_endpoint="/api/Invoice/{id}",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapWintToSalesInvoice"),
    paginated=True,
    modified_param="LastUpdated",
  ),
  ResourceType.CUSTOMERS: WintResourceConfig(
    list_endpoint="/api/Customer",
    detail_endpoint="/api/Customer/{id}",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapWintToCustomer"),
    paginated=True,
    modified_param="UpdatedAfter",
  ),
  ResourceType.ACCOUNTING_ACCOUNTS: WintResourceConfig(
    list_endpoint="/api/Account",
    detail_endpoint="/api/Account",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapWintToAccountingAccount"),
    paginated=True,
  ),
  # /api/Auth describes the company the token is scoped to; v1 has no other company endpoint.
  ResourceType.COMPANY_INFORMATION: WintResourceConfig(
    list_endpoint="/api/Auth", detail_endpoint="/api/Auth", id_field="Id", mapper=map_wint_to_company_information, singleton=True
  ),
}
