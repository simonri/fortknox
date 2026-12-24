"""The årsredovisning narrative as stored (src/lib/bokslut/arsredovisning/narrative-service.ts): the reads. The saves come
with closing.api.03.

The columns NEWER_COLUMNS worked around while a deploy ran ahead of its migration always exist here: a Fortknox release runs
its migrations first."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.k2_fixed_asset_note import FixedAssetNoteRows, normalize_fixed_asset_note_rows
from api.closing.rows import column_values

# user_id and created_at stay out of the projection: callers only need the content and when it was last changed.
_INTERNAL_COLUMNS = {"user_id", "created_at"}

type NarrativeRow = dict[str, Any]
"""The narrative of a year: every column but the internal ones, dates as text and amounts as Decimal."""


async def get_narrative(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> NarrativeRow | None:
  """The persisted narrative of a fiscal period, None when the user has written nothing yet: the report then states its
  generated texts."""
  row = await repository.narrative(session, company_id, fiscal_period_id)
  return {key: value for key, value in column_values(row).items() if key not in _INTERNAL_COLUMNS} if row else None


async def list_fixed_asset_note_rows(session: AsyncSession, company_id: UUID) -> dict[str, FixedAssetNoteRows]:
  """The stated rows of the K2 anläggningstillgångar note of every räkenskapsår the company has a narrative for, by fiscal
  period. The note of a year reads the years before it: an omräkningsdifferens an earlier year stated is still in the post's
  opening balances (carried_from_earlier_years)."""
  return {period_id: normalize_fixed_asset_note_rows(rows) for period_id, rows in (await repository.fixed_asset_note_rows(session, company_id)).items()}
