"""The figures every supplier-invoice surface shows: port of src/lib/bookkeeping/supplier-invoice-display-figures.ts
(purchasing.api.06)."""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.invoices import service as invoicing

# Supplier invoices never had a company-wide öresavrundning setting: only an explicit per-invoice True rounds, and a
# null flag resolves to off.
SUPPLIER_INVOICE_ROUNDING_FALLBACK = {"ore_rounding": False}


class SupplierInvoiceDisplayFigures(TypedDict):
  # The supplied total to the öre.
  exactTotal: Any
  # Öresavrundning outcome on that total (SEK only, flag on, öre to round): getDisplayTotal's
  # {displayed, rounding_delta, applies}.
  rounding: dict[str, Any]
  # What the user is told to pay: whole kronor when rounding applies, else the exact total.
  toPay: Any


def supplier_invoice_display_figures(invoice: Mapping[str, Any]) -> SupplierInvoiceDisplayFigures:
  """{exactTotal, rounding, toPay} of {total, currency, ore_rounding?}: getDisplayTotal with the company fallback
  pinned off, toPay its `displayed`. Only presents amounts; the editor derives the item saved on new invoices."""
  rounding = invoicing.get_display_total(invoice, SUPPLIER_INVOICE_ROUNDING_FALLBACK)
  return {"exactTotal": invoice["total"], "rounding": rounding, "toPay": rounding["displayed"]}
