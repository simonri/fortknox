"""How far a supplier invoice's document total may sit from its lines incl. VAT (port of
lib/bookkeeping/supplier-invoice-line-totals.ts, in part).

Ported early by bookkeeping.delta.22 for the credit note's payable rule: SUPPLIER_INVOICE_TOTALS_TOLERANCE and
supplierInvoiceTotalsTolerance. NOT YET PORTED (bookkeeping.api.15): supplierInvoiceLinesInclVat,
supplierInvoiceTotalsGap, exceedsSupplierInvoiceTotalsTolerance and readSupplierInvoiceLinesAsGross.
"""

from api.money import js_math_round

SUPPLIER_INVOICE_TOTALS_TOLERANCE = 0.5
"""Half a krona, the öresavrundning bound; each line adds half an öre, because each rounds its own VAT."""

_PER_LINE_VAT_ROUNDING = 0.005
# A long invoice never hides a real error.
_TOLERANCE_CAP = 2.0


def supplier_invoice_totals_tolerance(line_count: int) -> float:
  """supplierInvoiceTotalsTolerance: the tolerance for an invoice of `line_count` lines."""
  tolerance = SUPPLIER_INVOICE_TOTALS_TOLERANCE + _PER_LINE_VAT_ROUNDING * max(0, line_count)
  return min(js_math_round(tolerance * 1000) / 1000, _TOLERANCE_CAP)
