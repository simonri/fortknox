"""Currency revaluation at balansdagen (lib/bookkeeping/currency-revaluation.ts). Typed stubs at the path ledger.api.07
ports it to (PLAN 4.10, RULINGS 14): the year-end service (bookkeeping.api.01) calls them before ledger lands."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def preview_currency_revaluation(session: AsyncSession, company_id: UUID | str, closing_date: str) -> dict[str, Any]:
  """previewCurrencyRevaluation: {items, lines, closingRates, totalGain, totalLoss, netEffect, unconvertedFx,
  unconvertedFxCount, missingClosingRates} for the open foreign-currency items at `closing_date`. Writes nothing."""
  raise PortStub("src/lib/bookkeeping/currency-revaluation.ts:previewCurrencyRevaluation")


async def execute_currency_revaluation(
  session: AsyncSession,
  company_id: UUID | str,
  closing_date: str,
  fiscal_period_id: UUID | str,
  user_id: UUID | str | None = None,
) -> dict[str, Any] | None:
  """executeCurrencyRevaluation: post the balansdagen revaluation verifikat ({entry, ...}); None when nothing is to be
  revalued."""
  raise PortStub("src/lib/bookkeeping/currency-revaluation.ts:executeCurrencyRevaluation")
