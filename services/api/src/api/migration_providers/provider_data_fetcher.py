"""Registers read straight from a provider's API, as DTOs under their TS keys (src/lib/providers/provider-data-fetcher.ts).

Stubs (PLAN 4.10): import_export.api.15 ports the file. Needed by import_export.api.02
(complete_bokio_supplier_invoices) and import_export.api.03 (invoice_completion_worker)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from api.common.port_stub import PortStub

_TS = "src/lib/providers/provider-data-fetcher.ts"


@dataclass(frozen=True, slots=True)
class HydratedInvoices:
  invoices: list[dict[str, Any]]
  unhydrated_ids: frozenset[str] = frozenset()
  """The invoices that needed a detail form and did not get one."""
  hydration: dict[str, Any] = field(default_factory=dict)
  auth_error: Exception | None = None


async def fetch_supplier_invoices_direct(provider: str, access_token: str, provider_company_id: str | None = None) -> list[dict[str, Any]]:
  """The provider's supplier invoice register as SupplierInvoiceDtos."""
  raise PortStub(f"{_TS}:fetchSupplierInvoicesDirect")


async def hydrate_supplier_invoices(
  provider: str, access_token: str, provider_company_id: str | None, invoices: Sequence[dict[str, Any]], budget_ms: float
) -> HydratedInvoices:
  """Already listed supplier invoices with their detail form, inside `budget_ms`; Bokio's with their voucher evidence."""
  raise PortStub(f"{_TS}:hydrateSupplierInvoices")


async def fetch_invoice_completion_page(provider: str, access_token: str, provider_company_id: str | None, part: str, page: int) -> dict[str, Any]:
  """One page of the provider's customer invoices as the discovery evidence of the invoice-row pass, no customer, line or
  amount: `{sources: [{id, detailId, invoiceNumber, issueDate, creditNote}], nextPage, nextPart}`."""
  raise PortStub(f"{_TS}:fetchInvoiceCompletionPage")


async def fetch_invoice_completion_detail(
  provider: str, access_token: str, provider_company_id: str | None, source: Mapping[str, Any]
) -> dict[str, Any] | None:
  """The SalesInvoiceDto a stored source reference names, through the migration's own adapter and mapper."""
  raise PortStub(f"{_TS}:fetchInvoiceCompletionDetail")
