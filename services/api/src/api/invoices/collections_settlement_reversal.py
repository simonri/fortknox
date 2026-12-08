"""A reversed collections payout voucher returns the payout to be booked again (src/lib/collections/settlement-reversal.ts).

Stub (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); invoicing.api.19 ports it.
"""

from typing import Any

from api.common.port_stub import PortStub


async def release_settlement_after_reversal(company_id: Any, journal_entry_id: str) -> Any:
  raise PortStub("src/lib/collections/settlement-reversal.ts:releaseSettlementAfterReversal")
