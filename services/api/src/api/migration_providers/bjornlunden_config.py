"""Where Björn Lundén serves each resource (port of src/lib/providers/bjornlunden/config.ts; the base URL, the rate limit
and the batch page size are bjornlunden_client's)."""

from dataclasses import dataclass
from typing import Final

from api.migration_providers.bjornlunden_mapper import (
  map_bl_to_accounting_account,
  map_bl_to_company_information,
  map_bl_to_customer,
  map_bl_to_journal,
  map_bl_to_sales_invoice,
  map_bl_to_supplier,
  map_bl_to_supplier_invoice,
)
from api.migration_providers.provider_dto import ResourceConfig, ResourceType


@dataclass(frozen=True, slots=True, kw_only=True)
class BjornLundenResourceConfig(ResourceConfig):
  paginated: bool = False


BL_RESOURCE_CONFIGS: Final[dict[ResourceType, BjornLundenResourceConfig]] = {
  ResourceType.SALES_INVOICES: BjornLundenResourceConfig(
    list_endpoint="/customerinvoice/batch",
    detail_endpoint="/customerinvoice/{id}",
    id_field="invoiceNumber",
    mapper=map_bl_to_sales_invoice,
    paginated=True,
  ),
  ResourceType.SUPPLIER_INVOICES: BjornLundenResourceConfig(
    list_endpoint="/supplierinvoice/batch",
    detail_endpoint="/supplierinvoice/byId/{id}",
    id_field="entityId",
    mapper=map_bl_to_supplier_invoice,
    paginated=True,
  ),
  ResourceType.CUSTOMERS: BjornLundenResourceConfig(list_endpoint="/customer", detail_endpoint="/customer/{id}", id_field="id", mapper=map_bl_to_customer),
  ResourceType.SUPPLIERS: BjornLundenResourceConfig(list_endpoint="/supplier", detail_endpoint="/supplier/{id}", id_field="id", mapper=map_bl_to_supplier),
  ResourceType.JOURNALS: BjornLundenResourceConfig(
    list_endpoint="/journal/entry/batch",
    detail_endpoint="/journal/entry/{id}",
    id_field="entityId",
    mapper=map_bl_to_journal,
    paginated=True,
  ),
  ResourceType.ACCOUNTING_ACCOUNTS: BjornLundenResourceConfig(
    list_endpoint="/account", detail_endpoint="/account/{id}", id_field="id", mapper=map_bl_to_accounting_account
  ),
  ResourceType.COMPANY_INFORMATION: BjornLundenResourceConfig(
    list_endpoint="/details", detail_endpoint="", id_field="", mapper=map_bl_to_company_information, singleton=True
  ),
}
