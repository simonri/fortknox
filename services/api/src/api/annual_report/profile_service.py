"""The annual report compliance profile as stored (src/lib/bokslut/arsredovisning/profile-service.ts): the read. The save
comes with closing.api.03."""

from typing import cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.compliance_types import AnnualReportProfile, empty_annual_report_profile
from api.closing.rows import column_values


async def get_annual_report_profile(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> AnnualReportProfile:
  """The profile of a fiscal period, every question unanswered when none is saved."""
  row = await repository.profile(session, company_id, fiscal_period_id)
  if row is None:
    return empty_annual_report_profile(str(company_id), str(fiscal_period_id))
  return cast(AnnualReportProfile, column_values(row, tuple(AnnualReportProfile.__annotations__)))
