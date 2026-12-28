"""Where Visma eAccounting (Spiris) serves each resource (port of src/lib/providers/visma/config.ts; the base URL and the
rate limit are visma_client's, the login URLs provider_oauth's, the storage domain visma_attachments').

The mappers of visma/mapper.ts are stubs (PLAN 4.10) until import_export.api.15 part 2, the company's aside."""

from dataclasses import dataclass
from typing import Final

from api.common.port_stub import port_stub_callable
from api.migration_providers.company_information import map_visma_to_company_information
from api.migration_providers.provider_dto import ResourceConfig, ResourceType

_MAPPER: Final = "src/lib/providers/visma/mapper.ts"


@dataclass(frozen=True, slots=True, kw_only=True)
class VismaResourceConfig(ResourceConfig):
  modified_field: str | None = None
  """The field a list can be filtered by for what changed; None when the resource has no such filter."""


VISMA_RESOURCE_CONFIGS: Final[dict[ResourceType, VismaResourceConfig]] = {
  ResourceType.SALES_INVOICES: VismaResourceConfig(
    list_endpoint="/customerinvoices",
    detail_endpoint="/customerinvoices/{id}",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapVismaToSalesInvoice"),
    modified_field="ModifiedUtc",
  ),
  ResourceType.SUPPLIER_INVOICES: VismaResourceConfig(
    list_endpoint="/supplierinvoices",
    detail_endpoint="/supplierinvoices/{id}",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapVismaToSupplierInvoice"),
    modified_field="ModifiedUtc",
  ),
  ResourceType.CUSTOMERS: VismaResourceConfig(
    list_endpoint="/customers",
    detail_endpoint="/customers/{id}",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapVismaToCustomer"),
    modified_field="ChangedUtc",
  ),
  ResourceType.SUPPLIERS: VismaResourceConfig(
    list_endpoint="/suppliers",
    detail_endpoint="/suppliers/{id}",
    id_field="Id",
    mapper=port_stub_callable(f"{_MAPPER}:mapVismaToSupplier"),
    modified_field="ModifiedUtc",
  ),
  ResourceType.JOURNALS: VismaResourceConfig(
    list_endpoint="/vouchers", detail_endpoint="/vouchers/{id}", id_field="Id", mapper=port_stub_callable(f"{_MAPPER}:mapVismaToJournal")
  ),
  ResourceType.ACCOUNTING_ACCOUNTS: VismaResourceConfig(
    list_endpoint="/accounts", detail_endpoint="/accounts/{id}", id_field="Number", mapper=port_stub_callable(f"{_MAPPER}:mapVismaToAccountingAccount")
  ),
  ResourceType.COMPANY_INFORMATION: VismaResourceConfig(
    list_endpoint="/companysettings",
    detail_endpoint="/companysettings",
    id_field="CorporateIdentityNumber",
    mapper=map_visma_to_company_information,
    singleton=True,
  ),
}
