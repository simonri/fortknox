"""Where Visma eAccounting (Spiris) serves each resource (port of src/lib/providers/visma/config.ts; the base URL and the
rate limit are visma_client's, the login URLs provider_oauth's, the storage domain visma_attachments')."""

from dataclasses import dataclass
from typing import Final

from api.migration_providers.company_information import map_visma_to_company_information
from api.migration_providers.provider_dto import ResourceConfig, ResourceType
from api.migration_providers.visma_mapper import (
  map_visma_to_accounting_account,
  map_visma_to_customer,
  map_visma_to_journal,
  map_visma_to_sales_invoice,
  map_visma_to_supplier,
  map_visma_to_supplier_invoice,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class VismaResourceConfig(ResourceConfig):
  modified_field: str | None = None
  """The field a list can be filtered by for what changed; None when the resource has no such filter."""


VISMA_RESOURCE_CONFIGS: Final[dict[ResourceType, VismaResourceConfig]] = {
  ResourceType.SALES_INVOICES: VismaResourceConfig(
    list_endpoint="/customerinvoices",
    detail_endpoint="/customerinvoices/{id}",
    id_field="Id",
    mapper=map_visma_to_sales_invoice,
    modified_field="ModifiedUtc",
  ),
  ResourceType.SUPPLIER_INVOICES: VismaResourceConfig(
    list_endpoint="/supplierinvoices",
    detail_endpoint="/supplierinvoices/{id}",
    id_field="Id",
    mapper=map_visma_to_supplier_invoice,
    modified_field="ModifiedUtc",
  ),
  ResourceType.CUSTOMERS: VismaResourceConfig(
    list_endpoint="/customers",
    detail_endpoint="/customers/{id}",
    id_field="Id",
    mapper=map_visma_to_customer,
    modified_field="ChangedUtc",
  ),
  ResourceType.SUPPLIERS: VismaResourceConfig(
    list_endpoint="/suppliers",
    detail_endpoint="/suppliers/{id}",
    id_field="Id",
    mapper=map_visma_to_supplier,
    modified_field="ModifiedUtc",
  ),
  ResourceType.JOURNALS: VismaResourceConfig(list_endpoint="/vouchers", detail_endpoint="/vouchers/{id}", id_field="Id", mapper=map_visma_to_journal),
  ResourceType.ACCOUNTING_ACCOUNTS: VismaResourceConfig(
    list_endpoint="/accounts", detail_endpoint="/accounts/{id}", id_field="Number", mapper=map_visma_to_accounting_account
  ),
  ResourceType.COMPANY_INFORMATION: VismaResourceConfig(
    list_endpoint="/companysettings",
    detail_endpoint="/companysettings",
    id_field="CorporateIdentityNumber",
    mapper=map_visma_to_company_information,
    singleton=True,
  ),
}
