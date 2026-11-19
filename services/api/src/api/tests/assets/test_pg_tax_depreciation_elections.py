"""Port of tests/pg/tax-depreciation-elections.pg.test.ts: the annual tax depreciation election snapshot on
fiscal_periods (its CHECK constraints and the kept guard_fiscal_period_tax_depreciation trigger), and the
enforce_ordinary_asset_depreciation_method trigger refusing new per-asset tax methods. Runs in the test's session
(api.tests.fixtures.pg conventions)."""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import insert_fiscal_period, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SNAPSHOT: dict[str, Any] = {
  "method": "rakenskapsenlig",
  "rule": "huvudregel_30",
  "opening": 100_000,
  "basis": 130_000,
  "deduction": 39_000,
  "closing": 91_000,
}


async def save_snapshot(session: AsyncSession, period_id: UUID, **overrides: Any) -> None:
  snapshot = {**SNAPSHOT, **overrides}
  await session.execute(
    text("""
      UPDATE fiscal_periods
         SET tax_depreciation_method = :method,
             tax_depreciation_rule = :rule,
             tax_depreciation_opening_value = :opening,
             tax_depreciation_base = :basis,
             tax_depreciation_deduction = :deduction,
             tax_depreciation_closing_value = :closing,
             tax_depreciation_calculation = CAST(:calc AS jsonb)
       WHERE id = :id
    """),
    {
      "id": period_id,
      **{k: snapshot[k] for k in ("method", "rule", "opening", "basis", "deduction", "closing")},
      "calc": json.dumps(
        {
          "version": 2,
          "elected_deduction": snapshot["deduction"],
          "maximum_deduction": max(snapshot["deduction"], SNAPSHOT["deduction"]),
          "book_conformity_confirmed": True if snapshot["method"] == "rakenskapsenlig" else None,
        }
      ),
    },
  )


async def with_predecessor(session: AsyncSession) -> tuple[UUID, UUID]:
  """The seeded 2026 period and a 2025 predecessor linked through previous_period_id."""
  owner = await seed_company(session)
  previous = await insert_fiscal_period(session, owner.user_id, owner.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :p WHERE id = :id"), {"id": owner.fiscal_period_id, "p": previous})
  return owner.fiscal_period_id, previous


class TestTaxDepreciationElectionConstraints:
  async def test_accepts_a_complete_rakenskapsenlig_annual_snapshot(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    await save_snapshot(session, owner.fiscal_period_id)
    stored = (await session.execute(text("SELECT tax_depreciation_method FROM fiscal_periods WHERE id = :id"), {"id": owner.fiscal_period_id})).scalar_one()
    assert stored == "rakenskapsenlig"

  async def test_rejects_an_incomplete_or_incoherent_annual_snapshot(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    async with refused(session):
      await session.execute(
        text("""
          UPDATE fiscal_periods
             SET tax_depreciation_method = 'restvarde',
                 tax_depreciation_rule = 'huvudregel_30',
                 tax_depreciation_opening_value = 100000,
                 tax_depreciation_base = 100000,
                 tax_depreciation_deduction = 25000,
                 tax_depreciation_closing_value = 75000,
                 tax_depreciation_calculation = '{
                   "version": 2,
                   "elected_deduction": 25000,
                   "maximum_deduction": 25000,
                   "book_conformity_confirmed": null
                 }'::jsonb
           WHERE id = :id
        """),
        {"id": owner.fiscal_period_id},
      )

  async def test_rejects_deduction_above_the_base_or_a_closing_value_that_does_not_reconcile(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    async with refused(session):
      await save_snapshot(session, owner.fiscal_period_id, basis=10_000, deduction=11_000, closing=0)
    async with refused(session):
      await save_snapshot(session, owner.fiscal_period_id, basis=100_000, deduction=30_000, closing=60_000)

  async def test_enforces_predecessor_method_and_opening_value_for_direct_writes(self, session: AsyncSession) -> None:
    current, previous = await with_predecessor(session)
    await save_snapshot(session, previous)

    async with refused(session, "(?i)opening value must equal"):
      await save_snapshot(session, current, opening=90_000, basis=100_000, deduction=30_000, closing=70_000)
    async with refused(session, "(?i)method must match"):
      await save_snapshot(session, current, method="restvarde", rule=None, opening=SNAPSHOT["closing"], basis=100_000, deduction=25_000, closing=75_000)

  async def test_blocks_an_earlier_snapshot_change_after_a_successor_snapshot_is_saved(self, session: AsyncSession) -> None:
    current, previous = await with_predecessor(session)
    await save_snapshot(session, previous)
    await save_snapshot(session, current, opening=SNAPSHOT["closing"], basis=SNAPSHOT["closing"], deduction=20_000, closing=71_000)

    async with refused(session, "(?i)later fiscal period already has"):
      await save_snapshot(session, previous, deduction=38_000, closing=92_000)

  async def test_blocks_snapshot_changes_after_the_fiscal_period_is_locked(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    await save_snapshot(session, owner.fiscal_period_id)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": owner.fiscal_period_id})

    async with refused(session, "(?i)locked for tax depreciation elections"):
      await session.execute(
        text("UPDATE fiscal_periods SET tax_depreciation_deduction = 38000, tax_depreciation_closing_value = 92000 WHERE id = :id"),
        {"id": owner.fiscal_period_id},
      )

  async def test_rejects_new_per_asset_tax_depreciation_methods(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    async with refused(session, "(?i)must be linear"):
      await session.execute(
        text("""
          INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value,
                              useful_life_months, depreciation_method, bas_asset_account, bas_accumulated_account,
                              bas_expense_account)
          VALUES (:u, :c, 'Legacy tax method', 'equipment', CURRENT_DATE, 100000, 0, 60, 'declining_balance_30', '1220', '1229', '7832')
        """),
        {"u": owner.user_id, "c": owner.company_id},
      )
