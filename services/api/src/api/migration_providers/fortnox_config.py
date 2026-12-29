"""Where Fortnox serves each resource (port of src/lib/providers/fortnox/config.ts; the base URL and the rate limit are
fortnox_client's, the login URLs provider_oauth's)."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from api.migration_providers.fortnox_mapper import (
  map_fortnox_to_accounting_account,
  map_fortnox_to_company_information,
  map_fortnox_to_customer,
  map_fortnox_to_journal,
  map_fortnox_to_sales_invoice,
  map_fortnox_to_supplier,
  map_fortnox_to_supplier_invoice,
)
from api.migration_providers.provider_dto import ResourceConfig, ResourceType


@dataclass(frozen=True, slots=True, kw_only=True)
class FortnoxResourceConfig(ResourceConfig):
  list_key: str
  detail_key: str
  supports_last_modified: bool = False
  supports_entry_hydration: bool = False
  resolve_detail_path: Callable[[str, Mapping[str, str] | None], str] | None = None


def _voucher_path(resource_id: str, query: Mapping[str, str] | None = None) -> str:
  """A voucher is addressed by the series and the number its DTO's id joins ("A-12"), in a financial year."""
  series, dash, number = resource_id.partition("-")
  year = (query or {}).get("financialyear")
  return f"/vouchers/{series}/{number if dash else resource_id}{f'?financialyear={year}' if year else ''}"


FORTNOX_RESOURCE_CONFIGS: Final[dict[ResourceType, FortnoxResourceConfig]] = {
  ResourceType.SALES_INVOICES: FortnoxResourceConfig(
    list_endpoint="/invoices",
    list_key="Invoices",
    detail_endpoint="/invoices/{id}",
    detail_key="Invoice",
    id_field="DocumentNumber",
    mapper=map_fortnox_to_sales_invoice,
    supports_last_modified=True,
  ),
  # The whole register: which invoices are open is decided per listed item by fortnox_supplier_invoice_not_open, since
  # Fortnox's ?filter=unpaid left out open, booked invoices.
  ResourceType.SUPPLIER_INVOICES: FortnoxResourceConfig(
    list_endpoint="/supplierinvoices",
    list_key="SupplierInvoices",
    detail_endpoint="/supplierinvoices/{id}",
    detail_key="SupplierInvoice",
    id_field="GivenNumber",
    mapper=map_fortnox_to_supplier_invoice,
    supports_last_modified=True,
  ),
  ResourceType.CUSTOMERS: FortnoxResourceConfig(
    list_endpoint="/customers",
    list_key="Customers",
    detail_endpoint="/customers/{id}",
    detail_key="Customer",
    id_field="CustomerNumber",
    mapper=map_fortnox_to_customer,
    supports_last_modified=True,
  ),
  ResourceType.SUPPLIERS: FortnoxResourceConfig(
    list_endpoint="/suppliers",
    list_key="Suppliers",
    detail_endpoint="/suppliers/{id}",
    detail_key="Supplier",
    id_field="SupplierNumber",
    mapper=map_fortnox_to_supplier,
    supports_last_modified=True,
  ),
  ResourceType.JOURNALS: FortnoxResourceConfig(
    list_endpoint="/vouchers",
    list_key="Vouchers",
    detail_endpoint="/vouchers/{id}",
    detail_key="Voucher",
    id_field="VoucherNumber",
    mapper=map_fortnox_to_journal,
    supports_entry_hydration=True,
    resolve_detail_path=_voucher_path,
  ),
  ResourceType.ACCOUNTING_ACCOUNTS: FortnoxResourceConfig(
    list_endpoint="/accounts",
    list_key="Accounts",
    detail_endpoint="/accounts/{id}",
    detail_key="Account",
    id_field="Number",
    mapper=map_fortnox_to_accounting_account,
  ),
  ResourceType.COMPANY_INFORMATION: FortnoxResourceConfig(
    list_endpoint="/companyinformation",
    list_key="CompanyInformation",
    detail_endpoint="/companyinformation",
    detail_key="CompanyInformation",
    id_field="OrganizationNumber",
    mapper=map_fortnox_to_company_information,
    singleton=True,
  ),
}
