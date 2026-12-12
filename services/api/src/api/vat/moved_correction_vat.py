"""Where a rättelse lands and whether the move changes VAT (src/lib/vat/moved-correction-vat.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.03 (POST /bookkeeping/journal-entries/{id}/correct, which treats a
refusal or an unread landing as none, as the TS's `.catch(() => null)` did); vat.api.02 ports it.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


async def correction_landing(
  session: Any, company_id: Any, original: Mapping[str, Any], corrected_lines: Sequence[Mapping[str, Any]], correction_date: str | None = None
) -> dict[str, Any]:
  """correctionLanding: {target: StornoTarget ({date, fiscal_period_id, moved}), vatWarning: VoucherWarning | None}."""
  raise PortStub("src/lib/vat/moved-correction-vat.ts:correctionLanding")
