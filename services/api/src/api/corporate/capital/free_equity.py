"""The beloppsspärr for a value transfer (ABL 17:3-4) (src/lib/bolaget/capital/free-equity.ts, corporate.api.02).

Stub for the services of corporate.api.01, which land before it."""

from decimal import Decimal
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.money import Number


class FreeEquityCheck(TypedDict):
  basis: Literal["balance_sheet", "unavailable"]
  fiscal_period_id: str | None
  balance_date: str | None
  # The årsstämma date recorded for that year's årsredovisning, if any.
  adopted_on: str | None
  # Fritt eget kapital on the balance sheet.
  free_equity: Decimal | None
  # Dividends and fondemissions from fritt eget kapital decided after the balance date.
  later_transfers: Decimal
  # What is left for this transfer.
  available: Decimal | None
  amount: Decimal
  exceeds: bool


async def check_free_equity(
  session: AsyncSession, company_id: UUID, decided_on: str, amount: Number, *, exclude_dividend_id: str | None = None
) -> FreeEquityCheck:
  """checkFreeEquity: the fritt eget kapital left on the last balance sheet before the decision, against `amount`. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/free-equity.ts:checkFreeEquity")
