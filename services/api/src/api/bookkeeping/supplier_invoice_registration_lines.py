"""The moms of a supplier invoice's rows (src/lib/bookkeeping/supplier-invoice-registration-lines.ts).

Stub (PLAN 4.10): bookkeeping.api.15 ports the file. Needed by bookkeeping.delta.16 (test_vat_arithmetic_doors.py).
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


def group_vat_by_rate(items: Sequence[Mapping[str, Any]], to_amount: Callable[[float], float], vat_treatment: str | None) -> dict[float, float]:
  """groupVatByRate: the rows' ingående moms by momssats, each row's converted by `to_amount`."""
  raise PortStub("src/lib/bookkeeping/supplier-invoice-registration-lines.ts:groupVatByRate")
