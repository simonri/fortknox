"""The business events of the SQL posting doors (src/lib/bookkeeping/sql-posting-business-events.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.13 (ore-settlement-band's batch payment event cases); bookkeeping.api.15
ports it.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.port_stub import PortStub


def batch_allocation_settled_amount(facts: Mapping[str, Any], transaction_currency: str) -> Decimal:
  """The debt an allocation settles in the invoice's currency, as match_batch_allocate records it on the payment row."""
  raise PortStub("src/lib/bookkeeping/sql-posting-business-events.ts:batchAllocationSettledAmount")
