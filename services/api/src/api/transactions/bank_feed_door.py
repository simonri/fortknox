"""Who may read their bank through Open Payments from this installation (src/lib/bank-feed/door.ts, banking.api.11).

Stub (PLAN 4.10) for POST /bank/open-payments/invites (banking.api.10)."""

from typing import Any

from api.common.port_stub import PortStub
from api.transactions.operation_context import OperationContext


async def open_bank_feed_door(ctx: OperationContext) -> dict[str, Any]:
  """openBankFeedDoor: `{ok: True, connect}` with the adapter, or `{ok: False, reason}` ('no_connector' |
  'not_in_pilot' | 'subscription')."""
  raise PortStub("src/lib/bank-feed/door.ts:openBankFeedDoor")
