"""Amounts as the bookkeeping providers state them (src/lib/providers/amounts.ts).

Stub (PLAN 4.10): import_export.api.13 ports the file. Needed by bookkeeping.delta.16 (test_vat_arithmetic_doors.py).
"""

from api.common.port_stub import PortStub


def line_vat_from_percent(line_net: float, tax_percent: float | None) -> float | None:
  """lineVatFromPercent: the moms of a line's net, the rate stated as a percent (25) or a fraction (0.25)."""
  raise PortStub("src/lib/providers/amounts.ts:lineVatFromPercent")
