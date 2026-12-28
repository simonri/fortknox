"""Corporate (Bolaget) queries."""

from datetime import date
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.bookkeeping import FiscalPeriod
from api.models.corporate import ShareRegisterEvent
from api.models.tenancy import Company


async def has_share_register_events(session: AsyncSession, company_id: UUID) -> bool:
  return bool(await session.scalar(select(exists().where(ShareRegisterEvent.company_id == company_id))))


async def company_name(session: AsyncSession, company_id: UUID) -> str | None:
  return await session.scalar(select(Company.name).where(Company.id == company_id))


async def period_end_in_year(session: AsyncSession, company_id: UUID, year: int) -> date | None:
  """The last day of the räkenskapsår that ends in the year (the latest, of two)."""
  return await session.scalar(
    select(FiscalPeriod.period_end)
    .where(FiscalPeriod.company_id == company_id, FiscalPeriod.period_end >= date(year, 1, 1), FiscalPeriod.period_end <= date(year, 12, 31))
    .order_by(FiscalPeriod.period_end.desc())
    .limit(1)
  )
