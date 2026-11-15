"""Report services. Stubs for the parts other modules need before reports is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def record_app_release(raw_version: str | None) -> str | None:
  """Record the running version in app_releases (BFNAR 2013:2 p. 9.16) if this process has not already. Never
  raises once ported; returns the 12-character version, None when unknown."""
  raise PortStub("src/lib/reports/app-releases.ts:recordAppRelease")


def sru_amount(amount: Any) -> str:
  """An SRU amount field: whole kronor, öre truncated (truncateToWholeKronor), as a string."""
  raise PortStub("src/lib/reports/sru/format.ts:sruAmount")


async def report_historical_cash_twin_repairs(session: AsyncSession, company_id: UUID | None, started_event_id: UUID | None) -> list[dict[str, Any]]:
  """The `report_historical_cash_twin_repairs(p_company_id, p_started_event_id)` RPC (db_objects: reports,
  python_service; called by src/lib/cash-accounts/heal-twins.ts), read-only: one inspect_historical_cash_twin_repair
  report per CashAccountTwinsMerged started event without a paired completion (every company when company_id is
  None). Naming a started event requires a company (22023)."""
  raise PortStub("function:report_historical_cash_twin_repairs")


async def inspect_historical_cash_twin_repair(session: AsyncSession, company_id: UUID, started_event_id: UUID) -> dict[str, Any]:
  """The `inspect_historical_cash_twin_repair(p_company_id, p_started_event_id)` RPC (db_objects: python_service,
  the helper of report_historical_cash_twin_repairs that moves with it, PLAN 4.1 step 5), read-only: classifies one
  started event against the current rows ('partial', 'consistent-with-completion', 'contradictory',
  'insufficient-evidence') with its issues, limitations and redacted retired-row facts. An unknown company or event
  is P0002."""
  raise PortStub("function:inspect_historical_cash_twin_repair")
