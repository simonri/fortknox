"""Port of tests/pg/asset-components.pg.test.ts (migration 20261031200101_asset_components): K3 components as register
rows with history.

Pinned: the asset row is a projection of its active components, read-only to every other writer;
commit_asset_depreciation (api.assets.service) requires and records the per-component split of a component asset; a
component's basis locks once its plan has posted, its life and salvage stay editable, and a posted component or split
cannot be deleted; no component on an asset whose depreciation was posted as a whole;
commit_asset_component_replacement (api.bookkeeping.posting_rpc) posts the derecognition voucher, marks the component,
registers the replacement and moves the projection, and refuses a voucher that does not match the register; a
derecognition is released only by the storno of its voucher; delete_never_posted_asset treats a derecognised component
as the books.

Runs in the test's session (api.tests.fixtures.pg conventions). The RLS policies of asset_components,
depreciation_schedule_components and asset_transition_splits, which the TS left implicit, are TestCompanyScope.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.assets.service import delete_never_posted_asset
from api.companies.scoping import company_scope
from api.models.assets import AssetComponent, AssetTransitionSplit, DepreciationScheduleComponent
from api.tests.assets.pg_assets import (
  building_depreciation_draft,
  commit_building_depreciation,
  entry_state,
  insert_building,
  insert_component,
  insert_draft,
  refused_with,
  replace_component,
  run,
  storno,
)
from api.tests.fixtures.pg import Seeded, as_user, commit_checks, refused, scalar, seed_company
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MID_YEAR = date(2026, 6, 30)


@dataclass(frozen=True, slots=True)
class ComponentAsset:
  seed: Seeded
  asset_id: UUID
  stomme: UUID
  tak: UUID


async def seed_component_asset(session: AsyncSession) -> ComponentAsset:
  """Two components (stomme 800 000 over 100 years, tak 200 000 over 25) on a fresh building."""
  seed = await seed_company(session)
  asset_id = await insert_building(session, seed)
  stomme = await insert_component(session, seed, asset_id, "Stomme", 800_000, 1200, sort=0)
  tak = await insert_component(session, seed, asset_id, "Tak", 200_000, 300, sort=1)
  return ComponentAsset(seed, asset_id, stomme, tak)


def share(component_id: UUID, amount: int, opening: int = 0, opening_date: str | None = None) -> dict[str, Any]:
  return {"component_id": str(component_id), "amount": amount, "expected_opening_amount": opening, "expected_opening_date": opening_date}


async def post_year(session: AsyncSession, s: ComponentAsset, stomme: int = 8000, tak: int = 8000) -> UUID:
  """Post the year's depreciation over the two components; answers the schedule row."""
  total = stomme + tak
  entry_id = await building_depreciation_draft(session, s.seed, total)
  rows = await commit_building_depreciation(session, s.seed, s.asset_id, entry_id, total, [share(s.stomme, stomme), share(s.tak, tak)])
  await commit_checks(session)
  return rows[0]["schedule_id"]


async def asset_row(session: AsyncSession, asset_id: UUID) -> dict[str, Any]:
  return dict(
    (
      await session.execute(
        text("""
          SELECT acquisition_cost, salvage_value, opening_accumulated_depreciation, opening_depreciation_date, k3_components
            FROM assets WHERE id = :id
        """),
        {"id": asset_id},
      )
    )
    .mappings()
    .one()
  )


async def replacement_draft(session: AsyncSession, seed: Seeded, *, cost: int, to_date: int, accumulated: int, loss: int, on: date = MID_YEAR) -> UUID:
  lines: list[tuple[str, int | Decimal, int | Decimal]] = []
  if to_date > 0:
    lines += [("7821", to_date, 0), ("1119", 0, to_date)]
  if accumulated > 0:
    lines.append(("1119", accumulated, 0))
  lines.append(("1110", 0, cost))
  if loss > 0:
    lines.append(("7972", loss, 0))
  return await insert_draft(session, seed, lines, entry_date=on)


class TestTheAssetRowIsAProjection:
  async def test_sums_the_active_components_into_cost_salvage_and_opening_and_lists_them_in_k3_components(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed, cost=1)
    await insert_component(session, seed, asset_id, "Stomme", 600_000, 1200, opening=60_000, opening_date=MID_YEAR)
    await insert_component(session, seed, asset_id, "Mark", 400_000, None, sort=1)

    row = await asset_row(session, asset_id)
    assert row["acquisition_cost"] == 1_000_000
    assert row["salvage_value"] == 0
    assert row["opening_accumulated_depreciation"] == 60_000
    assert row["opening_depreciation_date"] == MID_YEAR
    assert [c["cost"] for c in row["k3_components"]] == [600_000, 400_000]

  async def test_refuses_a_direct_write_of_k3_components_and_of_the_cost_of_a_component_asset(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    async with refused(session) as r:
      await run(session, "UPDATE assets SET k3_components = '[]'::jsonb WHERE id = :id", id=s.asset_id)
    assert r.sqlstate == "23514"
    async with refused(session) as r:
      await run(session, "UPDATE assets SET acquisition_cost = 5 WHERE id = :id", id=s.asset_id)
    assert r.sqlstate == "23514"
    # A plain asset keeps its own cost.
    plain = await insert_building(session, await seed_company(session))
    await run(session, "UPDATE assets SET acquisition_cost = 5 WHERE id = :id", id=plain)
    assert (await asset_row(session, plain))["acquisition_cost"] == 5

  async def test_refuses_an_insert_carrying_k3_components(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    async with refused(session) as r:
      await run(
        session,
        """
        INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months,
                            bas_asset_account, bas_accumulated_account, bas_expense_account, k3_components)
        VALUES (:u, :c, 'X', 'building', '2026-01-01', 100, 60, '1110', '1119', '7821', CAST(:components AS jsonb))
        """,
        u=seed.user_id,
        c=seed.company_id,
        components='[{"name":"a","cost":100,"useful_life_months":60}]',
      )
    assert r.sqlstate == "23514"

  async def test_validates_a_backfill_element_the_way_the_old_schema_did(self, session: AsyncSession) -> None:
    elements = [
      '{"name":"a","cost":100,"useful_life_months":60}',
      '{"name":"a","cost":"x","useful_life_months":60}',
      '{"name":"a","cost":100,"useful_life_months":60,"salvage_value":200}',
      '{"name":"a","cost":0,"useful_life_months":60}',
    ]
    valid = [await scalar(session, "SELECT public.asset_component_backfill_valid(CAST(:v AS jsonb))", v=v) for v in elements]
    assert valid == [True, False, False, False]


class TestTheComponentSplit:
  async def test_posts_and_records_the_split_summing_to_the_voucher(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    schedule_id = await post_year(session, s)
    rows = (await session.execute(text("SELECT component_id, amount FROM depreciation_schedule_components WHERE schedule_id = :id"), {"id": schedule_id})).all()
    assert sum(r.amount for r in rows) == 16_000
    assert {r.component_id for r in rows} == {s.stomme, s.tak}

  async def test_refuses_a_component_asset_without_a_split_a_split_that_misses_a_component_and_one_that_does_not_sum(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)

    async def attempt(components: list[dict[str, Any]] | None) -> None:
      entry_id = await building_depreciation_draft(session, s.seed, 16_000)
      await commit_building_depreciation(session, s.seed, s.asset_id, entry_id, 16_000, components)

    await refused_with(attempt(None), "PT409", "ASSET_COMPONENTS_CHANGED")
    await refused_with(attempt([share(s.stomme, 16_000)]), "PT409", "ASSET_COMPONENTS_CHANGED")
    await refused_with(attempt([share(s.stomme, 8000), share(s.tak, 7000)]), "23514")

  async def test_refuses_a_stale_component_opening_snapshot(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    opening_date = date(2026, 1, 31)
    a = await insert_component(session, seed, asset_id, "A", 500_000, 600, opening=10_000, opening_date=opening_date)
    b = await insert_component(session, seed, asset_id, "B", 500_000, 600, sort=1)
    entry_id = await building_depreciation_draft(session, seed, 2000)
    await refused_with(
      commit_building_depreciation(session, seed, asset_id, entry_id, 2000, [share(a, 1000), share(b, 1000)], opening=10_000, opening_date=opening_date),
      "PT409",
      "ASSET_OPENING_CHANGED",
    )

  async def test_posts_an_asset_without_components_as_before_and_refuses_a_split_for_it(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    entry_id = await building_depreciation_draft(session, seed, 5000)
    await refused_with(commit_building_depreciation(session, seed, asset_id, entry_id, 5000, [share(uuid4(), 5000)]), "PT409", "ASSET_COMPONENTS_CHANGED")
    ok = await building_depreciation_draft(session, seed, 5000)
    assert len(await commit_building_depreciation(session, seed, asset_id, ok, 5000)) == 1


class TestLocksOncePosted:
  async def test_locks_cost_and_opening_of_a_posted_component_keeps_its_life_editable(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    await post_year(session, s)
    for change in ("cost = 1", "opening_accumulated_depreciation = 100, opening_depreciation_date = '2026-06-30'"):
      async with refused(session, "ASSET_CORRECTION_BLOCKED") as r:
        await run(session, f"UPDATE asset_components SET {change} WHERE id = :id", id=s.tak)
      assert r.sqlstate == "PT409"
    await run(session, "UPDATE asset_components SET useful_life_months = 240 WHERE id = :id", id=s.tak)
    assert await scalar(session, "SELECT useful_life_months FROM asset_components WHERE id = :id", id=s.tak) == 240

  async def test_refuses_deleting_a_posted_component_and_its_split_rows(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    schedule_id = await post_year(session, s)
    for statement, row_id in (
      ("DELETE FROM asset_components WHERE id = :id", s.tak),
      ("DELETE FROM depreciation_schedule_components WHERE schedule_id = :id", schedule_id),
      ("UPDATE depreciation_schedule_components SET amount = 0 WHERE schedule_id = :id", schedule_id),
    ):
      async with refused(session) as r:
        await run(session, statement, id=row_id)
      assert r.sqlstate == "23514"

  async def test_refuses_a_component_on_an_asset_whose_depreciation_was_posted_as_a_whole(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    await commit_building_depreciation(session, seed, asset_id, await building_depreciation_draft(session, seed, 5000), 5000)
    async with refused(session, "ASSET_CORRECTION_BLOCKED") as r:
      await insert_component(session, seed, asset_id, "Tak", 100, 300)
    assert r.sqlstate == "PT409"

  async def test_takes_a_tillkommande_component_on_a_component_asset_with_history_without_an_opening(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    await post_year(session, s)
    year_end = date(2026, 12, 31)
    await insert_component(session, s.seed, s.asset_id, "Hiss", 50_000, 300, acquired=year_end, sort=2)
    assert (await asset_row(session, s.asset_id))["acquisition_cost"] == 1_050_000
    async with refused(session) as r:
      await insert_component(session, s.seed, s.asset_id, "Ventilation", 50_000, 300, opening=10, opening_date=year_end, acquired=year_end)
    assert r.sqlstate == "PT409"


class TestCommitAssetComponentReplacement:
  async def test_posts_the_voucher_derecognises_the_component_registers_the_new_one_and_moves_the_projection(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    entry_id = await replacement_draft(session, s.seed, cost=200_000, to_date=4000, accumulated=4000, loss=196_000)
    result = await replace_component(
      session,
      s.seed,
      s.asset_id,
      s.tak,
      entry_id,
      MID_YEAR,
      to_date=4000,
      cleared=4000,
      new_component={"name": "Nytt tak", "cost": 250_000, "useful_life_months": 360},
    )
    await commit_checks(session)
    assert result["voucher_number"] > 0

    components = {
      r.id: r
      for r in await session.execute(
        text("""
          SELECT id, derecognised_at, derecognition_depreciation, replaces_component_id, acquisition_date
            FROM asset_components WHERE asset_id = :a
        """),
        {"a": s.asset_id},
      )
    }
    assert components[s.tak].derecognised_at == MID_YEAR
    assert components[s.tak].derecognition_depreciation == 4000
    fresh = components[result["new_component_id"]]
    assert fresh.replaces_component_id == s.tak
    assert fresh.acquisition_date == MID_YEAR

    asset = await asset_row(session, s.asset_id)
    assert asset["acquisition_cost"] == 1_050_000
    assert sorted(c["component_id"] for c in asset["k3_components"]) == sorted([str(s.stomme), str(fresh.id)])
    assert (await entry_state(session, entry_id) or {}).get("status") == "posted"

  async def test_refuses_a_voucher_that_does_not_take_the_component_cost_off_the_asset_account(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    entry_id = await replacement_draft(session, s.seed, cost=150_000, to_date=0, accumulated=0, loss=150_000)
    await refused_with(replace_component(session, s.seed, s.asset_id, s.tak, entry_id, MID_YEAR), "23514")

  async def test_refuses_clearing_an_accumulated_depreciation_the_register_does_not_hold(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    entry_id = await replacement_draft(session, s.seed, cost=200_000, to_date=0, accumulated=5000, loss=195_000)
    await refused_with(replace_component(session, s.seed, s.asset_id, s.tak, entry_id, MID_YEAR, cleared=5000), "PT409", "ASSET_COMPONENT_STATE_CHANGED")

  async def test_refuses_the_last_component_without_a_replacement_that_is_a_disposal(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    only = await insert_component(session, seed, asset_id, "Allt", 1_000_000, 600)
    entry_id = await replacement_draft(session, seed, cost=1_000_000, to_date=0, accumulated=0, loss=1_000_000)
    await refused_with(replace_component(session, seed, asset_id, only, entry_id, MID_YEAR), "PT409", "ASSET_LAST_COMPONENT")

  async def test_refuses_a_mid_year_derecognition_once_the_year_is_depreciated(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    await post_year(session, s)
    entry_id = await replacement_draft(session, s.seed, cost=200_000, to_date=0, accumulated=8000, loss=192_000)
    await refused_with(replace_component(session, s.seed, s.asset_id, s.tak, entry_id, MID_YEAR, cleared=8000), "23514")

  async def test_keeps_a_derecognised_component_until_the_storno_of_its_voucher_releases_it(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    entry_id = await replacement_draft(session, s.seed, cost=200_000, to_date=0, accumulated=0, loss=200_000)
    await replace_component(
      session, s.seed, s.asset_id, s.tak, entry_id, MID_YEAR, new_component={"name": "Nytt tak", "cost": 200_000, "useful_life_months": 300}
    )
    release = """
      UPDATE asset_components SET derecognised_at = NULL, derecognition_journal_entry_id = NULL, derecognition_depreciation = 0
       WHERE id = :id
    """
    for statement in (release, "DELETE FROM asset_components WHERE id = :id"):
      async with refused(session) as r:
        await run(session, statement, id=s.tak)
      assert r.sqlstate == "23514"

    await storno(session, s.seed, entry_id, 900, entry_date=date(2026, 7, 1))

    await run(session, release, id=s.tak)
    asset = await asset_row(session, s.asset_id)
    assert str(s.tak) in [c["component_id"] for c in asset["k3_components"]]


class TestDeleteNeverPostedAssetWithComponents:
  async def test_deletes_a_fresh_component_asset_with_its_components(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    assert await delete_never_posted_asset(session, s.seed.company_id, s.asset_id) == "deleted"
    assert await scalar(session, "SELECT count(*) FROM asset_components WHERE asset_id = :a", a=s.asset_id) == 0

  async def test_answers_depreciation_posted_once_a_component_was_derecognised(self, session: AsyncSession) -> None:
    s = await seed_component_asset(session)
    on = date(2026, 3, 31)
    entry_id = await replacement_draft(session, s.seed, cost=200_000, to_date=0, accumulated=0, loss=200_000, on=on)
    await replace_component(session, s.seed, s.asset_id, s.tak, entry_id, on, new_component={"name": "Nytt tak", "cost": 200_000, "useful_life_months": 300})
    assert await delete_never_posted_asset(session, s.seed.company_id, s.asset_id) == "depreciation_posted"


class TestCompanyScope:
  """Added in the port, one per RLS policy: company_id IN (SELECT user_company_ids())."""

  async def test_company_a_user_cannot_read_update_or_delete_company_b_components(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_component_asset(session)
    mine = AssetComponent.asset_id == b.asset_id
    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(select(AssetComponent.id).where(mine))).all() == []
      updated = await session.execute(update(AssetComponent).where(mine).values(name="X").execution_options(synchronize_session=False))
      deleted = await session.execute(delete(AssetComponent).where(mine).execution_options(synchronize_session=False))
      assert (updated.rowcount, deleted.rowcount) == (0, 0)  # type: ignore[attr-defined]
    async with company_scope(session, b.seed.user_id, b.seed.company_id):
      names = (await session.execute(select(AssetComponent.name).where(mine))).scalars().all()
    assert sorted(names) == ["Stomme", "Tak"]

  async def test_company_a_user_cannot_insert_a_component_into_company_b(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_component_asset(session)
    async with as_user(session, a.user_id, a.company_id):
      async with refused(session, "(?i)row-level security") as r:
        await insert_component(session, Seeded(a.user_id, b.seed.company_id, b.seed.fiscal_period_id), b.asset_id, "Hiss", 100, 60)
    assert r.sqlstate == "42501"

  async def test_company_a_user_cannot_read_company_b_depreciation_splits(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_component_asset(session)
    query = select(DepreciationScheduleComponent.amount).where(DepreciationScheduleComponent.schedule_id == await post_year(session, b))
    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(query)).all() == []
    async with company_scope(session, b.seed.user_id, b.seed.company_id):
      assert (await session.execute(query)).scalars().all() == [8000, 8000]

  async def test_company_a_user_cannot_read_company_b_transition_splits(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    asset_id = await insert_building(session, b)
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :fp", fp=b.fiscal_period_id)
    transition_id = await scalar(
      session, "INSERT INTO k3_transitions (company_id, fiscal_period_id) VALUES (:c, :fp) RETURNING id", c=b.company_id, fp=b.fiscal_period_id
    )
    await run(
      session,
      """
      INSERT INTO asset_transition_splits (asset_id, company_id, transition_id, split_date, carried_accumulated, original_cost,
                                           original_salvage, original_opening)
      VALUES (:a, :c, :t, '2026-01-01', 0, 1000000, 0, 0)
      """,
      a=asset_id,
      c=b.company_id,
      t=transition_id,
    )
    query = select(AssetTransitionSplit.original_cost).where(AssetTransitionSplit.asset_id == asset_id)
    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(query)).all() == []
    async with company_scope(session, b.user_id, b.company_id):
      assert (await session.execute(query)).scalars().all() == [1_000_000]
