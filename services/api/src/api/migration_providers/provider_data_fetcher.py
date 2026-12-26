"""Registers read straight from a provider's API, as DTOs under their TS keys (src/lib/providers/provider-data-fetcher.ts).

Stubs (PLAN 4.10): import_export.api.15 ports the file. Needed by import_export.api.02
(complete_bokio_supplier_invoices)."""

from collections.abc import Sequence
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
