"""Year-end closing (lib/core/bookkeeping/year-end-service.ts). bookkeeping.api.11 ports it; until then the functions
the year-end route calls are typed stubs (DECISIONS 2026-11-16, bookkeeping.api.01: the service is the whole
1373-line file and posts through the engine of bookkeeping.api.05)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def validate_year_end_readiness(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """validateYearEndReadiness: {ready, errors, warnings, ...} for the period's year-end. Raises 'Fiscal period not
  found' for a period outside the company."""
  raise PortStub("src/lib/core/bookkeeping/year-end-service.ts:validateYearEndReadiness")


async def preview_year_end_closing(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """previewYearEndClosing: the closing entry and result-transfer lines the year-end would post."""
  raise PortStub("src/lib/core/bookkeeping/year-end-service.ts:previewYearEndClosing")


async def execute_year_end_closing(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """executeYearEndClosing: post the closing entry, close and lock the period, and seed the next period's opening
  balances. Raises with stable English keywords the route maps (next period has opening balance, no activity, prior
  open, not balanced, not found)."""
  raise PortStub("src/lib/core/bookkeeping/year-end-service.ts:executeYearEndClosing")
