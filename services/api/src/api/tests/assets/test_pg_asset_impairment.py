"""Port of tests/pg/asset-impairment.pg.test.ts (migration 20261031200301_asset_impairment_land_start): nedskrivning
(ÅRL 4:5, K3 27), mark that is never depreciated, and the depreciation start date (K3 17.18).

Pinned: a land asset has useful_life_months 0 and nothing depreciation-shaped, and 0 months is refused for every other
category; depreciation_start_date is not before the acquisition and locks once a planenlig avskrivning has posted;
commit_asset_value_adjustment (api.bookkeeping.posting_rpc) posts a write-down or reversal on the balansdag, capped at
the carrying amount or the write-down outstanding, never a goodwill reversal, never behind later depreciation, and only
a voucher that books exactly the amount; a row counts while its voucher is posted; a component asset allocates the
write-down over its active components, an impaired component cannot be replaced, and a plain asset written down cannot
be split; the rows are immutable, and a written-down asset is "the books" for delete_never_posted_asset and the opening
lock.

Runs in the test's session (api.tests.fixtures.pg conventions). The asset_value_adjustments_select policy, which the TS
left implicit, is TestCompanyScope.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.assets.service import delete_never_posted_asset
from api.bookkeeping.posting_rpc import commit_asset_value_adjustment
from api.companies.scoping import company_scope
from api.models.assets import AssetValueAdjustment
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
from api.tests.fixtures.pg import Seeded, commit_checks, insert_fiscal_period, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR_END = date(2026, 12, 31)
WRITE_DOWN = ("7720", "1118")
REVERSAL = ("7770", "1118")
LAND = {"category": "land", "asset_account": "1130", "accumulated_account": "1118", "expense_account": "7820"}


async def write_down_draft(session: AsyncSession, seed: Seeded, amount: int | Decimal, accounts: tuple[str, str] = WRITE_DOWN, on: date = YEAR_END) -> UUID:
  return await insert_draft(session, seed, [(accounts[0], amount, 0), (accounts[1], 0, amount)], entry_date=on)


async def reversal_draft(session: AsyncSession, seed: Seeded, amount: int | Decimal, accounts: tuple[str, str] = REVERSAL) -> UUID:
  return await insert_draft(session, seed, [(accounts[1], amount, 0), (accounts[0], 0, amount)])


async def adjust(
  session: AsyncSession,
  seed: Seeded,
  asset_id: UUID,
  entry_id: UUID,
  kind: str,
  amount: int | Decimal,
  *,
  on: date = YEAR_END,
  accounts: tuple[str, str] | None = None,
  components: list[tuple[UUID, int]] | None = None,
) -> dict[str, Any]:
  expense, accumulated = accounts or (WRITE_DOWN if kind == "impairment" else REVERSAL)
  result = await commit_asset_value_adjustment(
    session,
    seed.company_id,
    entry_id,
    seed.fiscal_period_id,
    {
      "asset_id": str(asset_id),
      "kind": kind,
      "adjustment_date": on,
      "amount": amount,
      "recoverable_amount": 500_000,
      "reason": "Marknadsvärdet har fallit betydligt (K3 27.4).",
      "expense_account": expense,
      "accumulated_account": accumulated,
      "components": None if components is None else [{"component_id": str(component_id), "amount": part} for component_id, part in components],
    },
  )
  await commit_checks(session)
  return result


async def net_impairment(session: AsyncSession, asset_id: UUID, component_id: UUID | None = None) -> Decimal:
  net = await scalar(session, "SELECT public.asset_net_impairment(CAST(:a AS uuid), CAST(:k AS uuid))", a=asset_id, k=component_id)
  assert net is not None
  return net


async def post_depreciation(
  session: AsyncSession, seed: Seeded, asset_id: UUID, amount: int, *, fiscal_period_id: UUID | None = None, on: date = YEAR_END
) -> None:
  entry_id = await building_depreciation_draft(session, seed, amount, entry_date=on, fiscal_period_id=fiscal_period_id)
  await commit_building_depreciation(session, seed, asset_id, entry_id, amount, fiscal_period_id=fiscal_period_id)


class TestLandAndTheDepreciationStartDate:
  async def test_registers_land_with_useful_life_months_0_and_refuses_0_for_any_other_category(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    land_id = await insert_building(session, seed, **LAND, life=0)
    assert await scalar(session, "SELECT useful_life_months FROM assets WHERE id = :id", id=land_id) == 0
    async with refused(session) as r:
      await insert_building(session, seed, life=0)
    assert r.sqlstate == "23514"

  async def test_refuses_a_land_asset_with_a_useful_life_an_opening_or_a_start_date(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    async with refused(session) as r:
      await insert_building(session, seed, **LAND, life=120)
    assert r.sqlstate == "23514"
    async with refused(session) as r:
      await insert_building(session, seed, **LAND, life=0, opening=1000, opening_date=date(2026, 6, 30))
    assert r.sqlstate == "23514"
    async with refused(session) as r:
      await insert_building(session, seed, **LAND, life=0, start=date(2026, 3, 1))
    assert r.sqlstate == "23514"

  async def test_refuses_components_on_a_land_asset(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    land_id = await insert_building(session, seed, **LAND, life=0)
    async with refused(session) as r:
      await insert_component(session, seed, land_id, "Mark", 1_000_000, None)
    assert r.sqlstate == "23514"

  async def test_refuses_a_start_date_before_the_acquisition_and_locks_it_once_depreciation_has_posted(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    async with refused(session) as r:
      await insert_building(session, seed, start=date(2025, 12, 31))
    assert r.sqlstate == "23514"

    asset_id = await insert_building(session, seed, start=date(2026, 3, 1))
    await run(session, "UPDATE assets SET depreciation_start_date = '2026-04-01' WHERE id = :id", id=asset_id)

    await post_depreciation(session, seed, asset_id, 15_000)
    async with refused(session, "ASSET_CORRECTION_BLOCKED") as r:
      await run(session, "UPDATE assets SET depreciation_start_date = '2026-05-01' WHERE id = :id", id=asset_id)
    assert r.sqlstate == "PT409"
    # Other edits still pass.
    await run(session, "UPDATE assets SET name = 'Kontorshus' WHERE id = :id", id=asset_id)


class TestCommitAssetValueAdjustment:
  async def test_posts_a_write_down_on_the_balansdag_and_records_it(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    await post_depreciation(session, seed, asset_id, 20_000)
    entry_id = await write_down_draft(session, seed, 180_000)

    assert (await adjust(session, seed, asset_id, entry_id, "impairment", 180_000))["voucher_number"] > 0

    stored = await session.execute(
      text("SELECT kind, amount, component_id, accumulated_account FROM asset_value_adjustments WHERE journal_entry_id = :e"), {"e": entry_id}
    )
    assert [dict(r) for r in stored.mappings()] == [{"kind": "impairment", "amount": Decimal("180000.00"), "component_id": None, "accumulated_account": "1118"}]
    assert await net_impairment(session, asset_id) == 180_000
    assert (await entry_state(session, entry_id) or {}).get("status") == "posted"

  async def test_refuses_a_date_that_is_not_the_last_day_of_the_fiscal_year(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    on = date(2026, 6, 30)
    entry_id = await write_down_draft(session, seed, 10_000, on=on)
    await refused_with(adjust(session, seed, asset_id, entry_id, "impairment", 10_000, on=on), "PT409", "NOT_AT_BALANCE_SHEET_DATE")

  async def test_caps_a_write_down_at_the_carrying_amount(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed, cost=100_000)
    await post_depreciation(session, seed, asset_id, 20_000)
    amount = Decimal("80000.01")
    entry_id = await write_down_draft(session, seed, amount)
    await refused_with(adjust(session, seed, asset_id, entry_id, "impairment", amount), "PT409", "EXCEEDS_CARRYING_AMOUNT")

  async def test_refuses_a_voucher_that_does_not_book_the_amount_on_the_two_accounts(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    wrong_account = await write_down_draft(session, seed, 10_000, ("7720", "1119"))
    await refused_with(adjust(session, seed, asset_id, wrong_account, "impairment", 10_000), "23514")
    wrong_amount = await write_down_draft(session, seed, 9_000)
    await refused_with(adjust(session, seed, asset_id, wrong_amount, "impairment", 10_000), "23514")

  async def test_reverses_at_most_the_write_down_outstanding_and_never_on_goodwill(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    await adjust(session, seed, asset_id, await write_down_draft(session, seed, 50_000), "impairment", 50_000)

    amount = Decimal("50000.01")
    too_much = await reversal_draft(session, seed, amount)
    await refused_with(adjust(session, seed, asset_id, too_much, "impairment_reversal", amount), "PT409", "EXCEEDS_WRITE_DOWN")
    await adjust(session, seed, asset_id, await reversal_draft(session, seed, 20_000), "impairment_reversal", 20_000)
    assert await net_impairment(session, asset_id) == 30_000

    goodwill = await insert_building(session, seed, category="immaterial", asset_account="1070", accumulated_account="1079", expense_account="7817", life=60)
    down, back = ("7710", "1078"), ("7760", "1078")
    await adjust(session, seed, goodwill, await write_down_draft(session, seed, 10_000, down), "impairment", 10_000, accounts=down)
    await refused_with(
      adjust(session, seed, goodwill, await reversal_draft(session, seed, 10_000, back), "impairment_reversal", 10_000, accounts=back),
      "PT409",
      "GOODWILL_REVERSAL_FORBIDDEN",
    )

  async def test_refuses_a_write_down_behind_depreciation_posted_for_a_later_year(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    next_year = await insert_fiscal_period(session, seed.user_id, seed.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    await post_depreciation(session, seed, asset_id, 20_000, fiscal_period_id=next_year, on=date(2027, 12, 31))
    entry_id = await write_down_draft(session, seed, 10_000)
    await refused_with(adjust(session, seed, asset_id, entry_id, "impairment", 10_000), "PT409", "LATER_DEPRECIATION_POSTED")

  async def test_stops_counting_a_write_down_once_its_voucher_is_reversed(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    entry_id = await write_down_draft(session, seed, 40_000)
    await adjust(session, seed, asset_id, entry_id, "impairment", 40_000)
    await storno(session, seed, entry_id, 900)
    assert await net_impairment(session, asset_id) == 0
    back = await reversal_draft(session, seed, 1_000)
    await refused_with(adjust(session, seed, asset_id, back, "impairment_reversal", 1_000), "PT409", "EXCEEDS_WRITE_DOWN")

  async def test_keeps_the_rows_immutable_and_the_asset_on_the_books(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    asset_id = await insert_building(session, seed)
    entry_id = await write_down_draft(session, seed, 10_000)
    await adjust(session, seed, asset_id, entry_id, "impairment", 10_000)

    for statement in (
      "UPDATE asset_value_adjustments SET amount = 1 WHERE journal_entry_id = :e",
      "DELETE FROM asset_value_adjustments WHERE journal_entry_id = :e",
    ):
      async with refused(session) as r:
        await run(session, statement, e=entry_id)
      assert r.sqlstate == "23514"

    assert await delete_never_posted_asset(session, seed.company_id, asset_id) == "depreciation_posted"
    async with refused(session, "ASSET_CORRECTION_BLOCKED") as r:
      await run(session, "UPDATE assets SET opening_accumulated_depreciation = 1000, opening_depreciation_date = '2026-06-30' WHERE id = :id", id=asset_id)
    assert r.sqlstate == "PT409"
    async with refused(session, "ASSET_CORRECTION_BLOCKED") as r:
      await insert_component(session, seed, asset_id, "Stomme", 1_000_000, 1200)
    assert r.sqlstate == "PT409"


@dataclass(frozen=True, slots=True)
class ComponentAsset:
  seed: Seeded
  asset_id: UUID
  stomme: UUID
  tak: UUID


async def component_asset(session: AsyncSession) -> ComponentAsset:
  seed = await seed_company(session)
  asset_id = await insert_building(session, seed, cost=1)
  stomme = await insert_component(session, seed, asset_id, "Stomme", 800_000, 1200, sort=0)
  tak = await insert_component(session, seed, asset_id, "Tak", 200_000, 300, sort=1)
  return ComponentAsset(seed, asset_id, stomme, tak)


class TestCommitAssetValueAdjustmentOnAComponentAsset:
  async def test_requires_the_allocation_over_active_components_and_records_one_row_each(self, session: AsyncSession) -> None:
    s = await component_asset(session)
    entry_id = await write_down_draft(session, s.seed, 100_000)
    await refused_with(adjust(session, s.seed, s.asset_id, entry_id, "impairment", 100_000), "PT409", "ASSET_COMPONENTS_CHANGED")
    await refused_with(adjust(session, s.seed, s.asset_id, entry_id, "impairment", 100_000, components=[(s.stomme, 80_000), (s.tak, 10_000)]), "23514")

    await adjust(session, s.seed, s.asset_id, entry_id, "impairment", 100_000, components=[(s.stomme, 80_000), (s.tak, 20_000)])
    assert await net_impairment(session, s.asset_id, s.stomme) == 80_000
    assert await net_impairment(session, s.asset_id, s.tak) == 20_000

  async def test_caps_each_component_at_its_own_carrying_amount(self, session: AsyncSession) -> None:
    s = await component_asset(session)
    entry_id = await write_down_draft(session, s.seed, 250_000)
    await refused_with(
      adjust(session, s.seed, s.asset_id, entry_id, "impairment", 250_000, components=[(s.stomme, 40_000), (s.tak, 210_000)]),
      "PT409",
      "EXCEEDS_CARRYING_AMOUNT",
    )

  async def test_refuses_to_replace_a_component_with_a_write_down_outstanding(self, session: AsyncSession) -> None:
    s = await component_asset(session)
    entry_id = await write_down_draft(session, s.seed, 50_000)
    await adjust(session, s.seed, s.asset_id, entry_id, "impairment", 50_000, components=[(s.stomme, 40_000), (s.tak, 10_000)])
    replacement = await insert_draft(session, s.seed, [("1110", 0, 200_000), ("7972", 200_000, 0)])
    await refused_with(replace_component(session, s.seed, s.asset_id, s.tak, replacement, YEAR_END), "PT409", "ASSET_COMPONENT_IMPAIRED")


class TestCompanyScope:
  """Added in the port: the asset_value_adjustments_select policy, company_id IN (SELECT user_company_ids())."""

  async def test_company_a_user_cannot_read_company_b_value_adjustments(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    asset_id = await insert_building(session, b)
    await adjust(session, b, asset_id, await write_down_draft(session, b, 10_000), "impairment", 10_000)
    query = select(AssetValueAdjustment.amount).where(AssetValueAdjustment.asset_id == asset_id)
    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.execute(query)).all() == []
    async with company_scope(session, b.user_id, b.company_id):
      assert (await session.execute(query)).scalars().all() == [10_000]
