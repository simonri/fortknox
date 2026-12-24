"""Database access of the VAT module."""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import insert, or_, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.auth import Profile
from api.models.bookkeeping import FiscalPeriod, JournalEntry
from api.models.parties import Customer
from api.models.platform import KontantmetodCutoffEntry
from api.models.tax import Deadline
from api.models.tenancy import CompanySettings
from api.models.vat import VatCheckReview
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
    """In a savepoint, for insert_completed's reason: completing a stale pending row beside the period's record is refused too."""
    statement = (
      update(Deadline)
      .where(Deadline.id == deadline_id, Deadline.company_id == self.company_id, *guards)
      .values(**values)
      .returning(*_DEADLINE_COLUMNS)
      .execution_options(synchronize_session="fetch")
    )
    async with self.session.begin_nested():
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


class VatCheckReviewRepository:
  """vat_check_reviews (append-only) and the names of the people behind the rows."""

  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = UUID(str(company_id))

  async def list_for_period(self, period_start: str, period_end: str) -> Sequence[RowMapping]:
    """The period's rows, newest first."""
    statement = (
      select(
        VatCheckReview.check_code,
        VatCheckReview.action,
        VatCheckReview.fingerprint,
        VatCheckReview.note,
        VatCheckReview.source,
        VatCheckReview.actor,
        VatCheckReview.created_at,
      )
      .where(
        VatCheckReview.company_id == self.company_id,
        VatCheckReview.period_start == date.fromisoformat(period_start),
        VatCheckReview.period_end == date.fromisoformat(period_end),
      )
      .order_by(VatCheckReview.created_at.desc())
      .limit(500)
    )
    return (await self.session.execute(statement)).mappings().all()

  async def list_profiles(self, user_ids: Sequence[str]) -> Sequence[RowMapping]:
    statement = select(Profile.id, Profile.email, Profile.full_name).where(Profile.id.in_([UUID(user_id) for user_id in user_ids]))
    return (await self.session.execute(statement)).mappings().all()

  async def insert(self, *, period_start: str, period_end: str, actor: UUID | str, **values: Any) -> RowMapping:
    statement = (
      insert(VatCheckReview)
      .values(
        company_id=self.company_id,
        period_start=date.fromisoformat(period_start),
        period_end=date.fromisoformat(period_end),
        actor=UUID(str(actor)),
        **values,
      )
      .returning(VatCheckReview.created_at)
    )
    return (await self.session.execute(statement)).mappings().one()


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
