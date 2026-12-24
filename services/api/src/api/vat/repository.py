"""Database access of the VAT module."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import insert, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.bookkeeping import FiscalPeriod
from api.models.parties import Customer
from api.models.tax import Deadline
from api.models.tenancy import CompanySettings
from api.vat.filing_record import VAT_FILING_DEADLINE_TYPES

# The columns every filing query answers (DeadlineRow).
_DEADLINE_COLUMNS = (
  Deadline.id,
  Deadline.tax_deadline_type,
  Deadline.tax_period,
  Deadline.is_completed,
  Deadline.completed_at,
  Deadline.status,
  Deadline.notes,
  Deadline.due_date,
)


class VatFilingRepository:
  """The momsdeklaration filing record: the period's moms deadline. Every query filters by company_id."""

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

  async def list_completed(self) -> Sequence[RowMapping]:
    """The completed, undismissed moms deadlines, most recently completed first."""
    statement = (
      select(*_DEADLINE_COLUMNS)
      .where(
        Deadline.company_id == self.company_id,
        Deadline.tax_deadline_type.in_(VAT_FILING_DEADLINE_TYPES),
        Deadline.is_completed.is_(True),
        Deadline.dismissed_at.is_(None),
      )
      .order_by(Deadline.completed_at.desc())
    )
    return (await self.session.execute(statement)).mappings().all()

  async def find_period_row(self, tax_period: str) -> RowMapping | None:
    """The deadline row that represents the period, completed or not. Every moms cadence is searched on purpose: tax_period
    formats differ per cadence, so the period key alone is unambiguous, and a row left behind by a cadence change is still
    the period's record. A completed row wins over a pending one: the generator can leave a stale pending row next to the
    filing record (it inserts the replacement before deleting, and never deletes a past-due row), and the filing record is
    the one every writer must see."""
    statement = (
      select(*_DEADLINE_COLUMNS)
      .where(
        Deadline.company_id == self.company_id,
        Deadline.tax_deadline_type.in_(VAT_FILING_DEADLINE_TYPES),
        Deadline.tax_period == tax_period,
        Deadline.dismissed_at.is_(None),
      )
      .order_by(Deadline.is_completed.desc(), Deadline.created_at.asc())
      .limit(1)
    )
    return (await self.session.execute(statement)).mappings().one_or_none()

  async def mark_unless_confirmed(self, deadline_id: UUID, values: Mapping[str, Any]) -> RowMapping | None:
    """The "never overwrite a Skatteverket confirmation" rule lives in the UPDATE's own filter, not only in the read before
    it: the kvittens cron can confirm this very row in between, and an update keyed on id alone would then relabel a
    receipted filing as a manual one (and make it unmarkable). Completed AND confirmed is the one state refused."""
    return await self._update(
      deadline_id,
      values,
      or_(Deadline.is_completed.is_(False), Deadline.status.is_(None), Deadline.status != "confirmed"),
    )

  async def unmark_unless_confirmed(self, deadline_id: UUID, values: Mapping[str, Any]) -> RowMapping | None:
    """Same atomic guard as marking: only a row that is STILL a completed, unconfirmed filing is put back to pending."""
    return await self._update(
      deadline_id,
      values,
      Deadline.is_completed.is_(True),
      or_(Deadline.status.is_(None), Deadline.status != "confirmed"),
    )

  async def confirm(self, deadline_id: UUID, values: Mapping[str, Any]) -> RowMapping | None:
    return await self._update(deadline_id, values)

  async def _update(self, deadline_id: UUID, values: Mapping[str, Any], *guards: Any) -> RowMapping | None:
    statement = (
      update(Deadline)
      .where(Deadline.id == deadline_id, Deadline.company_id == self.company_id, *guards)
      .values(**values)
      .returning(*_DEADLINE_COLUMNS)
      .execution_options(synchronize_session="fetch")
    )
    return (await self.session.execute(statement)).mappings().one_or_none()

  async def insert_completed(self, values: Mapping[str, Any]) -> RowMapping:
    """In a savepoint: idx_deadlines_vat_filing_period_unique refuses the row when another writer completed the period first,
    and the caller then reads that record in the same transaction."""
    statement = insert(Deadline).values(company_id=self.company_id, **values).returning(*_DEADLINE_COLUMNS)
    async with self.session.begin_nested():
      return (await self.session.execute(statement)).mappings().one()


class VatCustomerRepository:
  """The customer columns a VIES check writes."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  async def mark_vat_number_validated(self, company_id: UUID, customer_id: UUID | str, vat_number: str, now: datetime) -> None:
    statement = (
      update(Customer)
      .where(Customer.id == UUID(str(customer_id)), Customer.company_id == company_id)
      .values(vat_number=vat_number, vat_number_validated=True, vat_number_validated_at=now)
    )
    await self.session.execute(statement)
