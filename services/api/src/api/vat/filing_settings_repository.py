"""What places a company's VAT periods in time: read only (company_settings is written through api.companies)."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.bookkeeping import FiscalPeriod
from api.models.tenancy import CompanySettings


class VatFilingSettingsRepository:
  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def get_settings(self) -> RowMapping | None:
    """The company_settings columns a filing needs."""
    statement = select(
      CompanySettings.entity_type,
      CompanySettings.fiscal_year_start_month,
      CompanySettings.vat_taxable_base_over_40m,
      CompanySettings.vat_has_eu_trade,
      CompanySettings.vat_filing_method,
    ).where(CompanySettings.company_id == self.company_id)
    return (await self.session.execute(statement)).mappings().one_or_none()

  async def list_fiscal_periods(self) -> Sequence[RowMapping]:
    statement = select(FiscalPeriod.name, FiscalPeriod.period_start, FiscalPeriod.period_end).where(FiscalPeriod.company_id == self.company_id)
    return (await self.session.execute(statement)).mappings().all()
