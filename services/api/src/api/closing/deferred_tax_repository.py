"""Queries of the uppskjuten skatt: a year's inputs (deferred_tax_assessments) and the items its vouchers were computed from
(deferred_tax_items, written only by commit_deferred_tax)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.rows import column_values
from api.models.bookkeeping import FiscalPeriod, JournalEntry, JournalEntryStatus
from api.models.tax import DeferredTaxAssessment, DeferredTaxItem

_ASSESSMENT = ("loss_recognised", "loss_reason", "manual_items")
_PERIOD = ("id", "period_start", "period_end", "is_closed", "locked_at", "closing_entry_id")


async def fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, Any] | None:
  columns = (getattr(FiscalPeriod, name) for name in _PERIOD)
  row = (await session.execute(select(*columns).where(FiscalPeriod.company_id == company_id, FiscalPeriod.id == fiscal_period_id))).one_or_none()
  return column_values(row, _PERIOD) if row else None


async def assessment(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, Any] | None:
  """The year's saved inputs, None when nobody has saved any."""
  columns = (getattr(DeferredTaxAssessment, name) for name in _ASSESSMENT)
  row = (
    await session.execute(
      select(*columns).where(DeferredTaxAssessment.company_id == company_id, DeferredTaxAssessment.fiscal_period_id == fiscal_period_id)
    )
  ).one_or_none()
  return dict(row._mapping) if row else None


async def save_assessment(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, stated: Mapping[str, Any]) -> None:
  """Insert or replace the year's inputs, in the name of `user_id`."""
  values = {name: stated[name] for name in _ASSESSMENT} | {"updated_by": user_id}
  statement = insert(DeferredTaxAssessment).values(company_id=company_id, fiscal_period_id=fiscal_period_id, **values)
  await session.execute(
    statement.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id"], set_={name: statement.excluded[name] for name in values})
  )


async def posted_items(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """{kind, deferred_tax, fiscal_period_id, period_end} of every item whose voucher stands."""
  rows = await session.execute(
    select(DeferredTaxItem.kind, DeferredTaxItem.deferred_tax, DeferredTaxItem.fiscal_period_id, FiscalPeriod.period_end)
    .join(FiscalPeriod, FiscalPeriod.id == DeferredTaxItem.fiscal_period_id)
    .join(JournalEntry, JournalEntry.id == DeferredTaxItem.journal_entry_id)
    .where(DeferredTaxItem.company_id == company_id, JournalEntry.status == JournalEntryStatus.POSTED)
  )
  return [column_values(row, ("kind", "deferred_tax", "fiscal_period_id", "period_end")) for row in rows]
