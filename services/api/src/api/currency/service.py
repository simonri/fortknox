"""Currency services: the entry points other modules import (PLAN 4.10).

The supplier-invoice rate is api.currency.supplier_invoice_rate's port (ledger.api.08). documents (inbox convert) reads
the result as the TS's plain object, so resolve_supplier_invoice_exchange_rate answers `{ok: True, rate}` or
`{ok: False, currency, invoiceDate, temporary?}` as a dict.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.currency.supplier_invoice_rate import resolve_supplier_invoice_exchange_rate as _resolve_supplier_invoice_exchange_rate
from api.currency.supplier_invoice_rate import supplier_invoice_sek_amounts

__all__ = ["resolve_supplier_invoice_exchange_rate", "supplier_invoice_sek_amounts"]


async def resolve_supplier_invoice_exchange_rate(
  session: AsyncSession | None, *, currency: str | None, invoice_date: Any, supplied_rate: Any
) -> dict[str, Any]:
  """src/lib/currency/supplier-invoice-rate.ts resolveSupplierInvoiceExchangeRate: `{ok: True, rate: {currency, rate,
  exchangeRate, exchangeRateDate, source}}`, or `{ok: False, currency, invoiceDate}` (plus `temporary: True` while
  Riksbanken is refusing requests) when a non-SEK invoice has no rate to be had."""
  result = await _resolve_supplier_invoice_exchange_rate(session, invoice_date=invoice_date, currency=currency, supplied_rate=supplied_rate)
  if result.ok:
    return {"ok": True, "rate": result.rate}
  refused: dict[str, Any] = {"ok": False, "currency": result.currency, "invoiceDate": result.invoiceDate}
  if result.temporary:
    refused["temporary"] = True
  return refused
