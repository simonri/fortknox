"""Annual report queries."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.asset_note_figures import PostedScheduleRow, TransitionSplitOpening
from api.models.assets import AssetTransitionSplit, DepreciationSchedule


async def transition_split_openings(session: AsyncSession, company_id: UUID) -> list[TransitionSplitOpening]:
  """The company's K3 transition splits."""
  rows = await session.scalars(select(AssetTransitionSplit).where(AssetTransitionSplit.company_id == company_id).order_by(AssetTransitionSplit.asset_id))
  return [
    TransitionSplitOpening(
      asset_id=str(row.asset_id),
      split_date=row.split_date.isoformat(),
      original_cost=row.original_cost,
      original_opening=row.original_opening,
      original_opening_date=row.original_opening_date.isoformat() if row.original_opening_date else None,
      original_salvage=row.original_salvage,
    )
    for row in rows
  ]


async def posted_schedules(session: AsyncSession, company_id: UUID) -> list[PostedScheduleRow]:
  """Posted (journal-linked) schedule rows for the whole company."""
  rows = await session.scalars(
    select(DepreciationSchedule)
    .where(DepreciationSchedule.company_id == company_id, DepreciationSchedule.journal_entry_id.is_not(None))
    .order_by(DepreciationSchedule.id)
  )
  return [PostedScheduleRow(str(row.asset_id), str(row.fiscal_period_id), row.planned_depreciation, str(row.journal_entry_id)) for row in rows]
