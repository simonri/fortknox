"""The capital events as the page shows them (src/lib/bolaget/capital/view.ts, corporate.api.02).

Stubs for the routes of corporate.api.01, which land before the library."""

from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub


async def load_capital_view(ctx: OperationContext) -> dict[str, Any]:
  """loadCapitalView: {dividends, contributions, capital_changes}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/view.ts:loadCapitalView")
