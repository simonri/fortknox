"""The saved tax depreciation election (src/lib/bokslut/assets/tax-depreciation-service.ts) against Postgres, with the
guard_fiscal_period_tax_depreciation trigger on."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.closing import service as closing
from api.tests.assets.pg_assets import insert_asset
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MAIN_RULE: dict[str, Any] = {"method": "rakenskapsenlig", "selected_rule": "huvudregel_30", "book_conformity_confirmed": True}


async def save(session: AsyncSession, seed: Seeded, period_id: UUID, **election: Any) -> Any:
  return await closing.save_tax_depreciation_election(session, seed.company_id, seed.user_id, str(period_id), {**MAIN_RULE, **election})  # type: ignore[typeddict-item]


async def next_year(session: AsyncSession, seed: Seeded) -> UUID:
  return await insert_fiscal_period(session, seed.user_id, seed.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))


async def test_saves_the_election_with_its_calculation_and_carries_the_closing_value_to_the_next_year(session: AsyncSession) -> None:
  seed = await seed_company(session)
  await insert_asset(session, seed)  # 100 000 kr of equipment acquired 2026-01-01
  successor = await next_year(session, seed)
  before = await closing.load_tax_depreciation_view(session, seed.company_id, str(seed.fiscal_period_id))
  assert (before["status"], before["openingSource"], before["snapshot"]) == ("needs_method", "manual_required", None)

  view = await save(session, seed, seed.fiscal_period_id, opening_tax_value=50_000, elected_deduction=40_000)
  assert (view["status"], view["openingSource"], view["isStale"]) == ("ready", "saved", False)
  assert view["snapshot"] | {"calculation": None} == {
    "method": "rakenskapsenlig",
    "selectedRule": "huvudregel_30",
    "openingTaxValue": 50_000,
    "basis": 150_000,
    "deduction": 40_000,
    "closingTaxValue": 110_000,
    "calculation": None,
  }
  calculation = view["snapshot"]["calculation"]
  assert (calculation["version"], calculation["saved_by"], calculation["maximum_deduction"], calculation["elected_deduction"]) == (
    2,
    str(seed.user_id),
    45_000,
    40_000,
  )
  assert calculation["cohorts"] == [{"label": "2026", "acquisitionCost": 100_000, "elapsedMonths": 12, "remainingRate": 0.8, "closingValue": 80_000}]
  assert calculation["saved_at"].endswith("Z")

  after = await closing.load_tax_depreciation_view(session, seed.company_id, str(successor))
  assert (after["status"], after["openingSource"], after["openingTaxValue"], after["methodLocked"]) == ("needs_rule", "previous_period", 110_000, True)
  preview = await closing.preview_tax_depreciation_election(
    session, seed.company_id, str(successor), {"method": "rakenskapsenlig", "selected_rule": "kompletteringsregel_20"}
  )
  assert preview["result"] is not None
  assert (preview["result"]["deduction"], preview["result"]["closingTaxValue"], preview["snapshot"]) == (50_000, 60_000, None)


async def test_refuses_a_change_that_breaks_the_chain_of_years(session: AsyncSession) -> None:
  seed = await seed_company(session)
  successor = await next_year(session, seed)
  await save(session, seed, seed.fiscal_period_id, opening_tax_value=100_000, elected_deduction=30_000)
  await save(session, seed, successor, elected_deduction=21_000)
  with pytest.raises(closing.TaxDepreciationValidationError, match="räkenskapsårskedjan skulle brytas"):
    await save(session, seed, seed.fiscal_period_id, elected_deduction=10_000)
  # The refused save leaves the session usable and the election as it was.
  view = await closing.load_tax_depreciation_view(session, seed.company_id, str(successor))
  assert (view["openingTaxValue"], view["isStale"]) == (70_000, False)


@pytest.mark.parametrize("closed", ["is_closed = true, closed_at = now()", "locked_at = now()"])
async def test_refuses_an_election_on_a_closed_or_locked_year(session: AsyncSession, closed: str) -> None:
  seed = await seed_company(session)
  await session.execute(text(f"UPDATE fiscal_periods SET {closed} WHERE id = :id"), {"id": seed.fiscal_period_id})
  with pytest.raises(closing.TaxDepreciationPeriodLockedError):
    await save(session, seed, seed.fiscal_period_id, opening_tax_value=100_000, elected_deduction=30_000)


async def test_does_not_see_another_companys_year(session: AsyncSession) -> None:
  seed, other = await seed_company(session), await seed_company(session)
  for period_id in (str(other.fiscal_period_id), str(uuid4()), "not-a-uuid"):
    with pytest.raises(RuntimeError, match="Fiscal period not found"):
      await closing.load_tax_depreciation_view(session, seed.company_id, period_id)
