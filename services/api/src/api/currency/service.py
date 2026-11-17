"""Currency services. Stubs for the parts other modules need before ledger ports them (PLAN 4.10)."""

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def resolve_supplier_invoice_exchange_rate(session: AsyncSession, *, currency: str | None, invoice_date: Any, supplied_rate: Any) -> dict[str, Any]:
  """src/lib/currency/supplier-invoice-rate.ts resolveSupplierInvoiceExchangeRate: `{ok: True, rate: {currency,
  exchangeRate, exchangeRateDate}}`, or `{ok: False, currency, invoiceDate}` when a non-SEK invoice has no rate to be
  had. Stub, needed by documents.api.01 (inbox convert)."""
  raise PortStub("src/lib/currency/supplier-invoice-rate.ts:resolveSupplierInvoiceExchangeRate")


def supplier_invoice_sek_amounts(rate: dict[str, Any], *, subtotal: Decimal, vat_amount: Decimal, total: Decimal) -> dict[str, Decimal]:
  """src/lib/currency/supplier-invoice-rate.ts supplierInvoiceSekAmounts: `{subtotal_sek, vat_amount_sek, total_sek}`.
  Stub, needed by documents.api.01 (inbox convert)."""
  raise PortStub("src/lib/currency/supplier-invoice-rate.ts:supplierInvoiceSekAmounts")
