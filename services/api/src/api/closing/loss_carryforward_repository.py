"""Queries of the underskottsregister (tax_loss_carryforwards) and of what its rows point at."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.rows import column_values
from api.models.agent import TaxAssessmentNotice
from api.models.bookkeeping import FiscalPeriod
from api.models.documents import DocumentAttachment
from api.models.tax import TaxLossCarryforward

_STATED = (
  "brought_forward",
  "result_before_deficit",
  "group_contributions_received",
  "amount_block_reduction",
  "amount_block_manual",
  "group_block_reduction",
  "group_block_manual",
  "carried_forward",
  "ownership_change_date",
  "ownership_change_source",
  "amount_block_applies",
  "acquisition_cost",
  "capital_contributions",
  "group_block_applies",
  "group_block_last_year",
  "source",
  "note",
  "document_id",
  "tax_assessment_notice_id",
)
_COLUMNS = ("id", "company_id", "fiscal_period_id", *_STATED, "updated_at")
_PERIOD_COLUMNS = ("id", "name", "period_start", "period_end")


async def register_rows(session: AsyncSession, company_id: UUID) -> list[tuple[dict[str, Any], dict[str, Any]]]:
  """Every row of the register with its fiscal period {id, name, period_start, period_end}, oldest first."""
  rows = await session.execute(
    select(TaxLossCarryforward, FiscalPeriod)
    .join(FiscalPeriod, FiscalPeriod.id == TaxLossCarryforward.fiscal_period_id)
    .where(TaxLossCarryforward.company_id == company_id, FiscalPeriod.company_id == company_id)
    .order_by(FiscalPeriod.period_start)
    .execution_options(populate_existing=True)
  )
  return [(column_values(row, _COLUMNS), column_values(period, _PERIOD_COLUMNS)) for row, period in rows]


async def fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, Any] | None:
  columns = [getattr(FiscalPeriod, name) for name in _PERIOD_COLUMNS]
  row = (await session.execute(select(*columns).where(FiscalPeriod.company_id == company_id, FiscalPeriod.id == fiscal_period_id))).one_or_none()
  return column_values(row, _PERIOD_COLUMNS) if row else None


async def has_document(session: AsyncSession, company_id: UUID, document_id: UUID) -> bool:
  found = select(DocumentAttachment.id).where(DocumentAttachment.company_id == company_id, DocumentAttachment.id == document_id)
  return await session.scalar(found) is not None


async def has_tax_assessment_notice(session: AsyncSession, company_id: UUID, notice_id: UUID) -> bool:
  found = select(TaxAssessmentNotice.id).where(TaxAssessmentNotice.company_id == company_id, TaxAssessmentNotice.id == notice_id)
  return await session.scalar(found) is not None


async def latest_tax_assessment_notice(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, Any] | None:
  """The fiscal year's latest standing slutskattebesked: {id, decision_date}."""
  row = (
    await session.execute(
      select(TaxAssessmentNotice.id, TaxAssessmentNotice.decision_date)
      .where(TaxAssessmentNotice.company_id == company_id, TaxAssessmentNotice.fiscal_period_id == fiscal_period_id, TaxAssessmentNotice.archived_at.is_(None))
      .order_by(TaxAssessmentNotice.decision_date.desc())
      .limit(1)
    )
  ).one_or_none()
  return column_values(row, ("id", "decision_date")) if row else None


async def save_register_row(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, stated: Mapping[str, Any]) -> dict[str, Any]:
  """Insert or replace the fiscal year's row, in the name of `user_id`."""
  values = {name: stated[name] for name in _STATED} | {"updated_by": user_id}
  statement = insert(TaxLossCarryforward).values(company_id=company_id, fiscal_period_id=fiscal_period_id, **values)
  statement = statement.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id"], set_={name: statement.excluded[name] for name in values})
  row = (await session.execute(statement.returning(*(getattr(TaxLossCarryforward, name) for name in _COLUMNS)))).one()
  return column_values(row, _COLUMNS)
