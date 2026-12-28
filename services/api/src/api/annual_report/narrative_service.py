"""The årsredovisning narrative as stored (src/lib/bokslut/arsredovisning/narrative-service.ts).

A refused save raises the database's own error. The reachable one is a caller mistake: 23514 from
`arsredovisning_narratives_agm_decision_consistency`, which the request schema only catches when both fields arrive together. A
save writes only the fields it sends, so it can still leave the stored row with `agm_disposition_outcome = 'alternative_decision'`
and a blank decision.

The columns NEWER_COLUMNS worked around while a deploy ran ahead of its migration always exist here: a Fortknox release runs
its migrations first."""

from collections.abc import Callable, Mapping
from typing import Any, Literal, TypedDict, cast
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.k2_fixed_asset_note import FixedAssetNoteRows, normalize_fixed_asset_note_rows
from api.closing.rows import column_values
from api.models.closing import ArsredovisningNarrative

# user_id and created_at stay out of the projection: callers only need the content and when it was last changed.
_INTERNAL_COLUMNS = {"user_id", "created_at"}

# How many times save_merged_narrative reads, merges and writes before it gives up. An attempt only fails because another save
# landed between its read and its write, so this many overlapping saves all land.
MERGED_SAVE_ATTEMPTS = 5

type NarrativeRow = dict[str, Any]
"""The narrative of a year: every column but the internal ones, dates as text and amounts as Decimal."""

type NarrativeOverrides = Mapping[str, Any]
"""The fields a save sends, keyed by column; None clears one."""


class AgmDecision(TypedDict):
  """What the årsstämma decided, as recorded on the narrative."""

  agm_date: str | None
  agm_disposition_outcome: Literal["proposal_approved", "alternative_decision"] | None
  agm_disposition_decision: str | None


def _narrative(row: ArsredovisningNarrative) -> NarrativeRow:
  return {key: value for key, value in column_values(row).items() if key not in _INTERNAL_COLUMNS}


async def get_narrative(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> NarrativeRow | None:
  """The persisted narrative of a fiscal period, None when the user has written nothing yet: the report then states its
  generated texts."""
  row = await repository.narrative(session, company_id, fiscal_period_id)
  return _narrative(row) if row else None


async def list_fixed_asset_note_rows(session: AsyncSession, company_id: UUID) -> dict[str, FixedAssetNoteRows]:
  """The stated rows of the K2 anläggningstillgångar note of every räkenskapsår the company has a narrative for, by fiscal
  period. The note of a year reads the years before it: an omräkningsdifferens an earlier year stated is still in the post's
  opening balances (carried_from_earlier_years)."""
  return {period_id: normalize_fixed_asset_note_rows(rows) for period_id, rows in (await repository.fixed_asset_note_rows(session, company_id)).items()}


async def get_medelantal_override(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> int | None:
  """The medelantal anställda override alone, for a period other than the one being built: the iXBRL note shows the jämförelseår
  in the same table, so last year's manual figure must win there too. A failed read is None: a missing jämförelsetal must never
  block the current year's document."""
  try:
    async with session.begin_nested():
      return await repository.medelantal_override(session, company_id, fiscal_period_id)
  except SQLAlchemyError:
    return None


async def get_agm_decision(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> AgmDecision | None:
  """The AGM date and decision alone. A locked version froze the fastställelseintyg as it stood at lock time, but the AGM is
  recorded after the board has signed, so the filed intyg reads it from here. None when no narrative exists; a failed read raises,
  because filing without the AGM the user did record would be wrong."""
  row = await repository.narrative(session, company_id, fiscal_period_id)
  return cast(AgmDecision, column_values(row, tuple(AgmDecision.__annotations__))) if row else None


def _owned(company_id: UUID, user_id: UUID, fiscal_period_id: UUID, fields: NarrativeOverrides) -> dict[str, Any]:
  """The row a save writes: who saved it, the narrative it is, and the fields it sends."""
  return {"user_id": user_id, "company_id": company_id, "fiscal_period_id": fiscal_period_id, **fields}


async def upsert_narrative(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, fields: NarrativeOverrides) -> NarrativeRow:
  """Save the given fields of the fiscal period's narrative; the others keep what they hold."""
  return _narrative(await repository.upsert_narrative(session, _owned(company_id, user_id, fiscal_period_id, fields)))


async def save_merged_narrative(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, merge: Callable[[NarrativeRow | None], NarrativeOverrides]
) -> NarrativeRow | None:
  """Save fields worked out from the stored row: the keyed fields a save merges into the stored ones. `merge` gets the row as it
  is stored, and the write only lands on that same row: an update conditional on the updated_at the read returned (a trigger sets
  it on every update), or a plain insert when there was no row. When another save landed in between, the row is read and merged
  again, so two overlapping saves (two tabs, or an agent and a person) cannot drop each other's keys. None when another save
  landed before every attempt: nothing was written."""
  for _attempt in range(MERGED_SAVE_ATTEMPTS):
    stored = await get_narrative(session, company_id, fiscal_period_id)
    values = _owned(company_id, user_id, fiscal_period_id, merge(stored))
    if stored is None:
      saved = await repository.insert_narrative(session, values)
    else:
      saved = await repository.update_narrative_at(session, values, stored["updated_at"])
    if saved is not None:
      return _narrative(saved)
  return None
