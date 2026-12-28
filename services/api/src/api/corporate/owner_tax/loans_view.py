"""The owner loans as the page shows them (src/lib/bolaget/owner-tax/loans-view.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub


async def load_owner_loans_view(ctx: OperationContext, as_of: str | None = None) -> Any:
  """loadOwnerLoansView. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/loans-view.ts:loadOwnerLoansView")


def special_list(view: Any, year: int) -> list[dict[str, Any]]:
  """specialList: Särskild förteckning (ABL 21:10). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/loans-view.ts:specialList")


async def load_board_loans_note(ctx: OperationContext, balance_date: str) -> Any:
  """loadBoardLoansNote: ÅRL 5 kap. note on loans to the board and VD. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/loans-view.ts:loadBoardLoansNote")
