"""A building's tax plan in the register (src/lib/bokslut/assets/__tests__/building-tax-service.test.ts), and the INK2S 4.9
adjustment and temporary differences read from it, against Postgres.

INK2 is computed afresh, never stored, so a tax plan stated or changed today would move INK2S 4.9 and the taxable result of a
year already declared. A plan reaches only the years still open when it is stated (tax_plan_applies_from, set by the
database); once a year it reached is closed or locked, it cannot be changed."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.closing import asset_building_tax
from api.closing.asset_building_tax import (
  AssetTaxPlanInvalidError,
  AssetTaxPlanLockedError,
  BuildingTemporaryDifference,
  load_building_tax_adjustment,
  load_building_temporary_differences,
  set_asset_tax_plan,
)
from api.closing.asset_register import AssetNotFoundError
from api.closing.asset_service import get_asset
from api.tests.assets.pg_assets import (
  building_depreciation_draft,
  commit_building_depreciation,
  insert_asset,
  insert_building,
  insert_component,
  insert_unposted_schedule,
)
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PLAN: dict[str, Any] = {"tax_depreciation_rate": 2, "tax_depreciation_from": None, "tax_primary_allowance": False}


async def closed_2025(session: AsyncSession, seed: Seeded) -> UUID:
  return await insert_fiscal_period(
    session, seed.user_id, seed.company_id, is_closed=True, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
  )


async def state(session: AsyncSession, seed: Seeded, building: UUID, **changes: Any) -> dict[str, Any]:
  return await set_asset_tax_plan(session, seed.company_id, str(building), PLAN | changes)


async def stored(session: AsyncSession, seed: Seeded, building: UUID) -> tuple[Any, ...]:
  asset = await get_asset(session, seed.company_id, str(building))
  assert asset is not None
  return tuple(asset[name] for name in ("tax_depreciation_rate", "tax_depreciation_from", "tax_primary_allowance", "tax_plan_applies_from"))


class TestSetAssetTaxPlan:
  async def test_states_a_plan_from_the_first_year_still_open_and_says_so_on_a_dry_run(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    building = await insert_building(session, seed)
    await closed_2025(session, seed)
    preview = await set_asset_tax_plan(session, seed.company_id, str(building), PLAN, dry_run=True)
    assert (preview["tax_depreciation_rate"], preview["tax_plan_applies_from"]) == (2, "2026-01-01")
    assert await stored(session, seed, building) == (None, None, False, None)
    written = await state(session, seed, building)
    assert written == preview | {"updated_at": written["updated_at"]}

  async def test_a_dry_run_counts_a_year_behind_the_lock_date_as_done(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    building = await insert_building(session, seed)
    open_year = await set_asset_tax_plan(session, seed.company_id, str(building), PLAN, dry_run=True)
    assert open_year["tax_plan_applies_from"] == "2026-01-01"
    await session.execute(
      text(
        "INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-12-31') "
        + "ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through"
      ),
      {"u": seed.user_id, "c": seed.company_id},
    )
    locked = await set_asset_tax_plan(session, seed.company_id, str(building), PLAN, dry_run=True)
    assert locked["tax_plan_applies_from"] == "2027-01-01"

  async def test_changes_a_plan_whose_years_are_all_still_open(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    building = await insert_building(session, seed)
    await closed_2025(session, seed)
    await state(session, seed, building)
    changed = await state(session, seed, building, tax_depreciation_rate=3, tax_depreciation_from="2026-03-01", tax_primary_allowance=True)
    assert changed["tax_depreciation_rate"] == 3
    assert await stored(session, seed, building) == (3, "2026-03-01", True, "2026-01-01")
    # A null rate clears the whole plan.
    await state(session, seed, building, tax_depreciation_rate=None, tax_depreciation_from="2026-03-01", tax_primary_allowance=True)
    assert await stored(session, seed, building) == (None, None, False, None)

  async def test_refuses_to_change_or_clear_a_plan_a_closed_year_was_declared_with(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    building = await insert_building(session, seed)
    await state(session, seed, building)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": seed.fiscal_period_id})
    for rate in (3, None):
      with pytest.raises(AssetTaxPlanLockedError):
        await state(session, seed, building, tax_depreciation_rate=rate)
      with pytest.raises(AssetTaxPlanLockedError):
        await set_asset_tax_plan(session, seed.company_id, str(building), PLAN | {"tax_depreciation_rate": rate}, dry_run=True)
    assert await stored(session, seed, building) == (2, None, False, "2026-01-01")

  async def test_writes_nothing_when_the_plan_already_stands(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = await seed_company(session)
    building = await insert_building(session, seed)
    before = await state(session, seed, building)
    # A year the plan reached is closed: a change would be refused, the same plan is not a change.
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": seed.fiscal_period_id})
    reached = replace(monkeypatch, asset_building_tax, "_tax_plan_reaches_from")
    assert await state(session, seed, building) == before
    assert reached.args == []

  async def test_reads_the_databases_refusal_as_the_same_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = await seed_company(session)
    building = await insert_building(session, seed)
    await state(session, seed, building)
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": seed.fiscal_period_id})
    # The year was closed after the service read the fiscal years.
    replace(monkeypatch, asset_building_tax, "_tax_plan_reaches_from", returns=None)
    with pytest.raises(AssetTaxPlanLockedError) as refused:
      await state(session, seed, building, tax_depreciation_rate=3)
    assert refused.value.code == "TAX_PLAN_USED_BY_CLOSED_YEAR"

  async def test_refuses_a_plan_the_asset_cannot_carry(self, session: AsyncSession) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    ground = await insert_building(session, seed, category="land_improvement")
    refusals: list[tuple[UUID, dict[str, Any], str]] = [
      (await insert_asset(session, seed), {}, "En skattemässig avskrivningsplan anges för byggnader och markanläggningar"),
      (ground, {"tax_depreciation_rate": 10.5}, "En markanläggning skrivs av med högst fem procent per år"),
      (ground, {"tax_depreciation_from": "2025-12-31"}, "kan inte börja före anskaffningsdatum"),
      (ground, {"tax_primary_allowance": True}, "Primäravdrag görs bara för hyreshus"),
    ]
    for asset, changes, message in refusals:
      with pytest.raises(AssetTaxPlanInvalidError, match=message):
        await state(session, seed, asset, **changes)
    for missing in (uuid4(), await insert_building(session, other)):
      with pytest.raises(AssetNotFoundError):
        await state(session, seed, missing)


async def write_down(session: AsyncSession, seed: Seeded, asset: UUID, amount: int, on: date, *, kind: str = "impairment", voucher: int) -> None:
  entry = await insert_posted_journal_entry(session, seed, voucher_number=voucher, entry_date=on)
  await session.execute(
    text("""
      INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, kind, adjustment_date, fiscal_period_id, amount, reason,
                                           expense_account, accumulated_account, journal_entry_id)
      VALUES (:u, :c, :a, :kind, :on, :fp, :amount, 'Nedskrivning', '7720', '1118', :e)
    """),
    {"u": seed.user_id, "c": seed.company_id, "a": asset, "kind": kind, "on": on, "fp": seed.fiscal_period_id, "amount": amount, "e": entry},
  )


async def depreciate(session: AsyncSession, seed: Seeded, asset: UUID, amount: int, components: list[dict[str, Any]] | None = None) -> None:
  entry = await building_depreciation_draft(session, seed, amount)
  await commit_building_depreciation(session, seed, asset, entry, amount, components)


def period_2026(seed: Seeded) -> dict[str, Any]:
  return {"id": str(seed.fiscal_period_id), "period_start": "2026-01-01", "period_end": "2026-12-31"}


async def test_ink2s_4_9_from_the_years_posted_depreciation_and_net_write_down(session: AsyncSession) -> None:
  seed, other = await seed_company(session), await seed_company(session)
  assert await load_building_tax_adjustment(session, seed.company_id, period_2026(seed)) == {"net": 0, "lines": [], "warnings": []}
  planned, unposted, foreign = [await insert_building(session, owner) for owner in (seed, seed, other)]
  land = await insert_building(session, seed, category="land", life=0, asset_account="1130", accumulated_account="1118", expense_account="7820")
  await insert_asset(session, seed)
  for owner, asset in ((seed, planned), (seed, unposted), (other, foreign)):
    await state(session, owner, asset)
  await depreciate(session, seed, planned, 30_000)
  await depreciate(session, other, foreign, 30_000)
  # Another year's depreciation is not this year's.
  next_year = await insert_fiscal_period(session, seed.user_id, seed.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
  later = await building_depreciation_draft(session, seed, 40_000, entry_date=date(2027, 12, 31), fiscal_period_id=next_year)
  await commit_building_depreciation(session, seed, planned, later, 40_000, fiscal_period_id=next_year)
  await insert_unposted_schedule(session, seed, unposted, 77_000)
  await write_down(session, seed, land, 50_000, date(2026, 6, 30), voucher=901)
  await write_down(session, seed, land, 5_000, date(2026, 12, 31), kind="impairment_reversal", voucher=902)

  adjustment = await load_building_tax_adjustment(session, seed.company_id, period_2026(seed))
  assert {line["asset_id"]: (line["book"], line["tax"]) for line in adjustment["lines"]} == {
    str(planned): (30_000, 20_000),
    str(unposted): (0, 20_000),
    str(land): (45_000, 0),
  }
  assert adjustment["net"] == 35_000


async def test_temporary_differences_of_the_buildings_with_a_tax_plan(session: AsyncSession) -> None:
  seed = await seed_company(session)
  plain, split, unplanned = [await insert_building(session, seed) for _ in range(3)]
  frame = await insert_component(session, seed, split, "Stomme", 700_000, 600)
  mark = await insert_component(session, seed, split, "Mark", 300_000, None, sort=1)
  for asset in (plain, split):
    await state(session, seed, asset)
  await depreciate(session, seed, plain, 30_000)
  await depreciate(session, seed, split, 35_000, [{"component_id": str(key), "amount": amount} for key, amount in ((frame, 35_000), (mark, 0))])
  await depreciate(session, seed, unplanned, 20_000)

  differences = await load_building_temporary_differences(session, seed.company_id, period_2026(seed))
  assert sorted(differences, key=lambda row: row.carrying_amount) == [
    # Tax: 700 000 at 2 %, and the mark at cost.
    BuildingTemporaryDifference(str(split), "Fastighet", Decimal(965_000), Decimal(986_000)),
    BuildingTemporaryDifference(str(plain), "Fastighet", Decimal(970_000), Decimal(980_000)),
  ]
  # At the year's opening none of it was posted, and a plan that does not reach the asked year is left out.
  opening = {"id": "", "period_start": "2026-01-01", "period_end": "2026-01-01"}
  assert {row.carrying_amount for row in await load_building_temporary_differences(session, seed.company_id, opening)} == {Decimal(1_000_000)}
  assert await load_building_temporary_differences(session, seed.company_id, period_2026(seed), year_start="2025-01-01") == []
