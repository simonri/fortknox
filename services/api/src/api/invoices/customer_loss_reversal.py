"""A kundförlust voucher, reversed (src/lib/customer-loss/reversal.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); invoicing.api.20 ports them.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def assert_customer_loss_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/customer-loss/reversal.ts:assertCustomerLossReversible")


async def sync_customer_loss_after_reversal(session: Any, company_id: Any, user_id: str, journal_entry_id: str, storno: Mapping[str, Any]) -> None:
  raise PortStub("src/lib/customer-loss/reversal.ts:syncCustomerLossAfterReversal")
