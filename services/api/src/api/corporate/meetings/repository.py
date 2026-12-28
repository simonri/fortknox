"""Meetings' queries. Ids are text, as the services compare them."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.closing import AnnualReportVersion, ArsredovisningNarrative


async def latest_annual_report(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[str, dict[str, Any] | None] | None:
  """(id, report_data) of the year's latest årsredovisning version that is not superseded."""
  version = AnnualReportVersion
  statement = (
    select(version.id, version.report_data)
    .where(version.company_id == company_id, version.fiscal_period_id == UUID(fiscal_period_id), version.status != "superseded")
    .order_by(version.version_number.desc())
    .limit(1)
  )
  row = (await session.execute(statement)).one_or_none()
  return (str(row.id), row.report_data) if row is not None else None


async def narrative_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[str | None, Decimal | None] | None:
  """(resultatdisposition, proposed_dividend) of the year's narrative."""
  narrative = ArsredovisningNarrative
  statement = select(narrative.resultatdisposition, narrative.proposed_dividend).where(
    narrative.company_id == company_id, narrative.fiscal_period_id == UUID(fiscal_period_id)
  )
  row = (await session.execute(statement)).one_or_none()
  return (row.resultatdisposition, row.proposed_dividend) if row is not None else None
