"""The row a supplier invoice's totals give (src/lib/supplier-invoices/total-first.ts).

Stub (PLAN 4.10): purchasing.api.11 ports the file. Needed by bookkeeping.delta.16 (test_vat_arithmetic_doors.py).
"""

from typing import Any

from api.common.port_stub import PortStub


def row_net_from_invoice_totals(*, total: Any, vat: Any, rate: float, reverse_charge: bool) -> float:
  """rowNetFromInvoiceTotals: the net of the single kontering row, from the invoice's total and moms."""
  raise PortStub("src/lib/supplier-invoices/total-first.ts:rowNetFromInvoiceTotals")
