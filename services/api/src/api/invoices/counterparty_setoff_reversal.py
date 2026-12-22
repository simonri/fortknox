"""A kvittning voucher, reversed (src/lib/invoices/counterparty-setoff/reversal.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); invoicing.api.22 ports them.
The RPC the sync calls is ported: api.parties.setoff_rpc.reverse_counterparty_setoff.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def assert_counterparty_setoff_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/invoices/counterparty-setoff/reversal.ts:assertCounterpartySetoffReversible")


async def sync_counterparty_setoff_after_reversal(session: Any, company_id: Any, user_id: str, journal_entry_id: str, storno: Mapping[str, Any]) -> None:
  raise PortStub("src/lib/invoices/counterparty-setoff/reversal.ts:syncCounterpartySetoffAfterReversal")
