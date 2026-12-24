"""What the VAT module reads of company_settings and the räkenskapsår: read only (company_settings is written through
api.companies)."""

from collections.abc import Sequence
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.bookkeeping import FiscalPeriod, JournalEntry
from api.models.platform import KontantmetodCutoffEntry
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


class VatLockFactsRepository:
  """The two facts the period lock verdict reads: the company lock date and the räkenskapsår."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def locked_through(self) -> date | None:
    statement = select(CompanySettings.bookkeeping_locked_through).where(CompanySettings.company_id == self.company_id)
    return (await self.session.execute(statement)).scalar_one_or_none()

  async def list_fiscal_years(self) -> Sequence[RowMapping]:
    statement = select(FiscalPeriod.id, FiscalPeriod.period_start, FiscalPeriod.period_end, FiscalPeriod.is_closed, FiscalPeriod.locked_at).where(
      FiscalPeriod.company_id == self.company_id
    )
    return (await self.session.execute(statement)).mappings().all()


class KontantmetodCutoffFactsRepository:
  """What the momsdeklaration asks about a cash company's year-end cut-off."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def get_settings(self) -> RowMapping | None:
    statement = select(CompanySettings.accounting_method, CompanySettings.entity_type).where(CompanySettings.company_id == self.company_id)
    return (await self.session.execute(statement)).mappings().one_or_none()

  async def list_fiscal_years_ending_in(self, start: str, end: str) -> Sequence[RowMapping]:
    statement = select(FiscalPeriod.id, FiscalPeriod.period_start, FiscalPeriod.period_end, FiscalPeriod.is_closed).where(
      FiscalPeriod.company_id == self.company_id,
      FiscalPeriod.period_end >= date.fromisoformat(start),
      FiscalPeriod.period_end <= date.fromisoformat(end),
    )
    return (await self.session.execute(statement)).mappings().all()

  async def list_posted_markers(self, kinds: Sequence[str], start: str, end: str) -> Sequence[RowMapping]:
    """The cut-off markers of these kinds whose verifikat is posted inside the period."""
    statement = (
      select(KontantmetodCutoffEntry.kind, JournalEntry.entry_date)
      .join(JournalEntry, JournalEntry.id == KontantmetodCutoffEntry.journal_entry_id)
      .where(
        KontantmetodCutoffEntry.company_id == self.company_id,
        KontantmetodCutoffEntry.kind.in_(kinds),
        JournalEntry.status == "posted",
        JournalEntry.entry_date >= date.fromisoformat(start),
        JournalEntry.entry_date <= date.fromisoformat(end),
      )
    )
    return (await self.session.execute(statement)).mappings().all()


class VoucherVatImpactRepository:
  """What the momsdeklaration effect of a staged voucher asks of the company."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def get_vat_settings(self) -> RowMapping | None:
    statement = select(CompanySettings.vat_registered, CompanySettings.moms_period).where(CompanySettings.company_id == self.company_id)
    return (await self.session.execute(statement)).mappings().one_or_none()
