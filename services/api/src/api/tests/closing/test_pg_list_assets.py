"""api.closing.service.list_assets (listAssets of src/lib/bokslut/assets/asset-service.ts) against Postgres."""

from datetime import date
from decimal import Decimal

import pytest
from api.closing.service import list_assets
from api.tests.assets.pg_assets import insert_asset, insert_building, insert_component
from api.tests.fixtures.pg import insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_gives_each_asset_its_components_and_its_adjustments_with_the_vouchers_status(session: AsyncSession) -> None:
  seed, other = await seed_company(session), await seed_company(session)
  await insert_asset(session, other)
  building = await insert_building(session, seed)
  roof = await insert_component(session, seed, building, "Tak", 1_000_000, 600)
  machine = await insert_asset(session, seed)
  entry = await insert_posted_journal_entry(session, seed, voucher_number=1, entry_date=date(2026, 6, 30))
  await session.execute(
    text("""
      INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, kind, adjustment_date, fiscal_period_id, amount, reason,
                                           expense_account, accumulated_account, journal_entry_id)
      VALUES (:u, :c, :a, 'impairment', '2026-06-30', :fp, 1000.50, 'Nedskrivning', '7730', '1218', :e)
    """),
    {"u": seed.user_id, "c": seed.company_id, "a": machine, "fp": seed.fiscal_period_id, "e": entry},
  )

  assets = {asset["id"]: asset for asset in await list_assets(session, seed.company_id)}
  assert set(assets) == {str(building), str(machine)}
  assert assets[str(machine)]["acquisition_date"] == "2026-01-01"
  assert assets[str(machine)]["acquisition_cost"] == Decimal(100_000)
  assert assets[str(machine)]["components"] == []
  (adjustment,) = assets[str(machine)]["value_adjustments"]
  assert (adjustment["amount"], adjustment["adjustment_date"], adjustment["journal_entry"]) == (Decimal("1000.50"), "2026-06-30", {"status": "posted"})
  (component,) = assets[str(building)]["components"]
  assert (component["id"], component["name"], component["cost"]) == (str(roof), "Tak", Decimal(1_000_000))


async def test_active_only_leaves_out_the_disposed(session: AsyncSession) -> None:
  seed = await seed_company(session)
  kept, sold = await insert_asset(session, seed), await insert_asset(session, seed, disposed=True)
  assert {asset["id"] for asset in await list_assets(session, seed.company_id)} == {str(kept), str(sold)}
  assert [asset["id"] for asset in await list_assets(session, seed.company_id, active_only=True)] == [str(kept)]
