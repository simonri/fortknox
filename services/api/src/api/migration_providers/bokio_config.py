"""Where Bokio serves each resource (port of src/lib/providers/bokio/config.ts; the base URL and the rate limit are
bokio_client's)."""

from dataclasses import dataclass
from typing import Final

from api.migration_providers.bokio_mapper import (
  map_bokio_to_accounting_account,
  map_bokio_to_company_information,
  map_bokio_to_credit_note,
  map_bokio_to_customer,
  map_bokio_to_journal,
  map_bokio_to_sales_invoice,
  map_bokio_to_supplier,
  map_bokio_to_supplier_invoice,
)
from api.migration_providers.provider_dto import ResourceConfig, ResourceType


@dataclass(frozen=True, slots=True, kw_only=True)
class BokioResourceConfig(ResourceConfig):
  paginated: bool = True


BOKIO_RESOURCE_CONFIGS: Final[dict[ResourceType, BokioResourceConfig]] = {
  ResourceType.SALES_INVOICES: BokioResourceConfig(
    list_endpoint="/invoices", detail_endpoint="/invoices/{id}", id_field="id", mapper=map_bokio_to_sales_invoice
  ),
  # Listed beside /invoices and hydrated from here, never from /invoices/{id} (scope credit-notes:read).
  ResourceType.CREDIT_NOTES: BokioResourceConfig(
    list_endpoint="/credit-notes", detail_endpoint="/credit-notes/{id}", id_field="id", mapper=map_bokio_to_credit_note
  ),
  ResourceType.CUSTOMERS: BokioResourceConfig(list_endpoint="/customers", detail_endpoint="/customers/{id}", id_field="id", mapper=map_bokio_to_customer),
  ResourceType.SUPPLIERS: BokioResourceConfig(list_endpoint="/suppliers", detail_endpoint="/suppliers/{id}", id_field="id", mapper=map_bokio_to_supplier),
  ResourceType.SUPPLIER_INVOICES: BokioResourceConfig(
    list_endpoint="/supplier-invoices", detail_endpoint="/supplier-invoices/{id}", id_field="id", mapper=map_bokio_to_supplier_invoice
  ),
  ResourceType.JOURNALS: BokioResourceConfig(
    list_endpoint="/journal-entries", detail_endpoint="/journal-entries/{id}", id_field="id", mapper=map_bokio_to_journal
  ),
  ResourceType.ACCOUNTING_ACCOUNTS: BokioResourceConfig(
    list_endpoint="/chart-of-accounts",
    detail_endpoint="/chart-of-accounts/{id}",
    id_field="number",
    mapper=map_bokio_to_accounting_account,
    paginated=False,
  ),
  ResourceType.COMPANY_INFORMATION: BokioResourceConfig(
    list_endpoint="/company-information",
    detail_endpoint="/company-information",
    id_field="id",
    mapper=map_bokio_to_company_information,
    singleton=True,
    paginated=False,
  ),
}
