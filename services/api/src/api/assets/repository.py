"""Asset register queries the routes run themselves (assets.api.01, assets.delta.01)."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.assets import DepreciationSchedule


async def posted_depreciation_asset_ids(session: AsyncSession, company_id: UUID, asset_ids: Sequence[Any]) -> set[str]:
  """The ids (as strings) of the given assets with at least one posted depreciation schedule row, i.e. one carrying
  its journal entry. asset-api.ts loadPostedDepreciationAssetIds (its id slices and paging were PostgREST's row cap),
  which v1 and MCP read too: closing.api.03 calls this one. An empty id list reads nothing."""
  if not asset_ids:
    return set()
  rows = await session.scalars(
    select(DepreciationSchedule.asset_id).where(
      DepreciationSchedule.company_id == company_id,
      DepreciationSchedule.asset_id.in_([UUID(str(i)) for i in asset_ids]),
      DepreciationSchedule.journal_entry_id.is_not(None),
    )
  )
  return {str(asset_id) for asset_id in rows}
