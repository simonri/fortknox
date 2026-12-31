"""Port of tests/pg/building-tax-plan.pg.test.ts: migration 20261031200901_building_tax_depreciation, the tax plan of a
building or markanläggning (IL 19 kap. 5-5 a §§, 20 kap. 5 §).

Pinned here (assets_tax_depreciation_check):
- a rate is above 0 and at most 100 percent, and only on a building or a markanläggning; a markanläggning at most 10 percent;
- the primäravdrag only on a building;
- the plan never starts before the acquisition;
- no rate at all is allowed (no tax plan stated);
- set_asset_tax_plan_applies_from: a stated plan reaches the years from the day after the last closed or locked year (every
  year when none is); once a year it reached is closed or locked, the plan cannot be changed or cleared
  (TAX_PLAN_USED_BY_CLOSED_YEAR); the date is never set by a caller.
"""

from datetime import date
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, refused, scalar, seed_company
from api.tests.integrity.test_pg_schema_05_functions import applies_from, building
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHECK_VIOLATION = "23514"


async def insert_asset(
  session: AsyncSession, seeded: Seeded, category: str, *, rate: int | None = None, plan_from: date | None = None, primary: bool = False
) -> None:
  await session.execute(
    text("""
      INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months, depreciation_method,
        bas_asset_account, bas_accumulated_account, bas_expense_account, tax_depreciation_rate, tax_depreciation_from, tax_primary_allowance)
      VALUES (:u, :c, 'Tillgång', :category, '2026-01-01', 1000000, 0, 600, 'linear', '1110', '1119', '7821', :rate, :plan_from, :primary)
    """),
    {"u": seeded.user_id, "c": seeded.company_id, "category": category, "rate": rate, "plan_from": plan_from, "primary": primary},
  )


async def set_rate(session: AsyncSession, asset_id: UUID, rate: int | None) -> None:
  await session.execute(text("UPDATE assets SET tax_depreciation_rate = :r WHERE id = :a"), {"r": rate, "a": asset_id})


class TestAssetsTaxDepreciationCheck:
  async def test_takes_a_tax_plan_on_a_building_and_a_markanlaggning_and_none_at_all(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_asset(session, seeded, "building", rate=2, plan_from=date(2026, 3, 1), primary=True)
    await insert_asset(session, seeded, "land_improvement", rate=5)
    await insert_asset(session, seeded, "building")
    assert await scalar(session, "SELECT count(*) FROM assets WHERE company_id = :c", c=seeded.company_id) == 3

  @pytest.mark.parametrize(("category", "rate"), [("building", 0), ("building", 101), ("machinery", 20), ("land_improvement", 12)])
  async def test_refuses_a_rate_outside_0_100_on_another_category_or_above_10_on_a_markanlaggning(
    self, session: AsyncSession, category: str, rate: int
  ) -> None:
    seeded = await seed_company(session)
    async with refused(session) as refusal:
      await insert_asset(session, seeded, category, rate=rate)
    assert (refusal.sqlstate, refusal.constraint) == (CHECK_VIOLATION, "assets_tax_depreciation_check")

  async def test_refuses_the_primaravdrag_off_a_building_and_a_plan_before_the_acquisition(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with refused(session) as off_a_building:
      await insert_asset(session, seeded, "land_improvement", rate=5, primary=True)
    async with refused(session) as before_acquisition:
      await insert_asset(session, seeded, "building", rate=2, plan_from=date(2025, 12, 31))
    for refusal in (off_a_building, before_acquisition):
      assert (refusal.sqlstate, refusal.constraint) == (CHECK_VIOLATION, "assets_tax_depreciation_check")


class TestSetAssetTaxPlanAppliesFrom:
  async def test_reaches_every_year_while_none_is_closed_and_only_the_open_ones_after(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    asset_id = await building(session, seeded)
    await set_rate(session, asset_id, 2)
    # The company's only year is 2026, the asset older: every year.
    assert await applies_from(session, asset_id) == date(2020, 1, 1)
    await set_rate(session, asset_id, None)
    assert await applies_from(session, asset_id) is None

    await insert_fiscal_period(
      session, seeded.user_id, seeded.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), is_closed=True
    )
    await set_rate(session, asset_id, 2)
    assert await applies_from(session, asset_id) == date(2026, 1, 1)

  async def test_fixes_the_plan_once_a_year_it_reached_is_closed_and_keeps_the_date_out_of_a_callers_hands(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    asset_id = await building(session, seeded)
    await set_rate(session, asset_id, 2)
    await session.execute(text("UPDATE assets SET tax_plan_applies_from = '2030-01-01' WHERE id = :a"), {"a": asset_id})
    assert await applies_from(session, asset_id) == date(2020, 1, 1)

    # The year the plan reached is closed (declared): it may not move.
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": seeded.fiscal_period_id})
    for rate in (3, None):
      async with refused(session) as refusal:
        await set_rate(session, asset_id, rate)
      assert (refusal.sqlstate, refusal.message.splitlines()[0]) == ("PT409", "TAX_PLAN_USED_BY_CLOSED_YEAR")
    # Anything else on the asset still changes.
    await session.execute(text("UPDATE assets SET name = 'Kontorshuset' WHERE id = :a"), {"a": asset_id})
    assert await scalar(session, "SELECT name FROM assets WHERE id = :a", a=asset_id) == "Kontorshuset"
