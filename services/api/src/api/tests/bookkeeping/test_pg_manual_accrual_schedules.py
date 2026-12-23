"""Port of tests/pg/manual-accrual-schedules.pg.test.ts (20261109170300_manual_accrual_schedules, accounted#164): a third
source, 'manual', that names no invoice, keeps the 17xx/29xx balance-account range, and dissolves into a resultatkonto
only."""

from uuid import UUID, uuid4

import pytest
from api.tests.bookkeeping.test_pg_accrual_schedules import insert_supplier, insert_supplier_invoice
from api.tests.fixtures.pg import Seeded, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def schedule(
  session: AsyncSession,
  s: Seeded,
  *,
  direction: str = "expense",
  source_kind: str = "manual",
  supplier_invoice_id: UUID | None = None,
  balance_account: str = "1790",
  target_account: str = "6540",
) -> None:
  await session.execute(
    text("""
      INSERT INTO accrual_schedules
        (id, user_id, company_id, direction, source_kind, supplier_invoice_id, balance_account, target_account,
         total_amount, period_start, period_end, months)
      VALUES (:id, :u, :c, :direction, :kind, :si, :balance, :target, 1200, '2026-01-01', '2026-12-31', 12)
    """),
    {
      "id": uuid4(),
      "u": s.user_id,
      "c": s.company_id,
      "direction": direction,
      "kind": source_kind,
      "si": supplier_invoice_id,
      "balance": balance_account,
      "target": target_account,
    },
  )


async def supplier_invoice(session: AsyncSession, s: Seeded) -> UUID:
  return await insert_supplier_invoice(session, s.company_id, s.user_id, await insert_supplier(session, s.company_id, s.user_id))


class TestManualAccrualScheduleSourceConstraints:
  async def test_accepts_a_manual_plan_without_an_invoice_or_origin_entry_in_either_direction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await schedule(session, s)
    await schedule(session, s, direction="revenue", balance_account="2970", target_account="3041")

  async def test_refuses_a_manual_plan_that_also_names_a_supplier_invoice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await supplier_invoice(session, s)
    async with refused(session, "(?i)one_source|source_kind_matches_invoice"):
      await schedule(session, s, supplier_invoice_id=invoice_id)

  async def test_refuses_an_invoice_plan_that_names_no_invoice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "(?i)one_source|source_kind_matches_invoice|direction_matches_source"):
      await schedule(session, s, source_kind="invoice")

  async def test_keeps_the_balance_account_range_on_manual_plans(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "(?i)balance_account_range"):
      await schedule(session, s, balance_account="1510")

  async def test_refuses_a_manual_plan_dissolving_into_a_balance_account_an_invoice_plan_keeps_its_wider_range(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "(?i)manual_target_result_account"):
      await schedule(session, s, target_account="1930")
    await schedule(session, s, source_kind="invoice", supplier_invoice_id=await supplier_invoice(session, s), target_account="1460")
