"""The register rows the depreciation figures of the note read (asset-note-figures.ts loadTransitionSplitOpenings and
loadPostedSchedules): the posted schedules and the transition splits of the company, and no other's."""

from decimal import Decimal

import pytest
from api.annual_report.asset_note_figures import TransitionSplitOpening
from api.annual_report.repository import posted_schedules, transition_split_openings
from api.tests.assets.pg_assets import insert_unposted_schedule
from api.tests.integrity.test_pg_k3_transition import company, depreciated_building, insert_asset, split, start_transition
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_posted_schedules_are_the_companys_journal_linked_rows(session: AsyncSession) -> None:
  seed, other = await company(session), await company(session)
  asset_id = await depreciated_building(session, seed)
  await insert_unposted_schedule(session, seed.seeded, asset_id)
  await depreciated_building(session, other)

  (row,) = await posted_schedules(session, seed.company_id)
  assert (row.asset_id, row.fiscal_period_id, row.planned_depreciation) == (str(asset_id), str(seed.previous_period_id), Decimal(12_000))
  assert row.journal_entry_id is not None


async def test_transition_splits_hold_the_plain_asset_from_before_the_split(session: AsyncSession) -> None:
  seed, other = await company(session), await company(session)
  await insert_asset(session, seed)
  for owner in (other, seed):
    asset_id = await depreciated_building(session, owner)
    await start_transition(session, owner)
    await split(session, owner, asset_id)

  assert await transition_split_openings(session, seed.company_id) == [
    TransitionSplitOpening(str(asset_id), "2026-01-01", Decimal(1_000_000), Decimal(108_000), "2024-12-31", Decimal(0))
  ]
