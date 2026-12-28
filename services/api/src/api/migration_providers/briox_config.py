"""Where Briox serves each resource (port of src/lib/providers/briox/config.ts; the base URL and the rate limit are
briox_client's, the token URLs provider_oauth's)."""

from dataclasses import dataclass
from typing import Final

from api.migration_providers.briox_mapper import (
  map_briox_to_accounting_account,
  map_briox_to_company_information,
  map_briox_to_customer,
  map_briox_to_journal,
  map_briox_to_sales_invoice,
  map_briox_to_supplier,
  map_briox_to_supplier_invoice,
)
from api.migration_providers.provider_dto import ResourceConfig, ResourceType


@dataclass(frozen=True, slots=True, kw_only=True)
class BrioxResourceConfig(ResourceConfig):
  list_key: str
  supports_modified_filter: bool = False
  year_scoped: bool = False
  supports_entry_hydration: bool = False
  detail_key: str | None = None


BRIOX_RESOURCE_CONFIGS: Final[dict[ResourceType, BrioxResourceConfig]] = {
  ResourceType.SALES_INVOICES: BrioxResourceConfig(
    list_endpoint="/customerinvoice",
    detail_endpoint="/customerinvoice/{id}",
    list_key="invoices",
    id_field="id",
    mapper=map_briox_to_sales_invoice,
    supports_modified_filter=True,
  ),
  ResourceType.SUPPLIER_INVOICES: BrioxResourceConfig(
    list_endpoint="/supplierinvoice",
    detail_endpoint="/supplierinvoice/{id}",
    list_key="supplierinvoices",
    id_field="id",
    mapper=map_briox_to_supplier_invoice,
    supports_modified_filter=True,
  ),
  ResourceType.CUSTOMERS: BrioxResourceConfig(
    list_endpoint="/customer",
    detail_endpoint="/customer/{id}",
    list_key="customers",
    id_field="id",
    mapper=map_briox_to_customer,
    supports_modified_filter=True,
  ),
  ResourceType.SUPPLIERS: BrioxResourceConfig(
    list_endpoint="/supplier",
    detail_endpoint="/supplier/{id}",
    list_key="suppliers",
    id_field="id",
    mapper=map_briox_to_supplier,
    supports_modified_filter=True,
  ),
  ResourceType.JOURNALS: BrioxResourceConfig(
    list_endpoint="/journal",
    detail_endpoint="/journal/{id}",
    list_key="journals",
    id_field="id",
    mapper=map_briox_to_journal,
    year_scoped=True,
    supports_entry_hydration=True,
    detail_key="journal",
  ),
  ResourceType.ACCOUNTING_ACCOUNTS: BrioxResourceConfig(
    list_endpoint="/account", detail_endpoint="/account/{id}", list_key="accounts", id_field="id", mapper=map_briox_to_accounting_account
  ),
  ResourceType.COMPANY_INFORMATION: BrioxResourceConfig(
    list_endpoint="/user/info", detail_endpoint="/user/info", list_key="", id_field="id", mapper=map_briox_to_company_information, singleton=True
  ),
}
