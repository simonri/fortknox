"""Port of tests/pg/supplier-arrival-number.pg.test.ts (migration 20260709130000_supplier_invoice_start_number), against
api.supplier_invoices.service.get_next_arrival_number (the RPC's port).

company_settings.next_arrival_number is a start floor for the ankomstnummer series: the next number is
GREATEST(MAX(arrival_number) + 1, floor), never moving backwards, and a signed-in caller must be a member of the
company. Accounted's withUserContext is as_user; its superuser pool (no auth.uid()) is a session without a user.
"""

from uuid import UUID

import pytest
from api.supplier_invoices.rpc_common import RpcRaise
from api.supplier_invoices.service import get_next_arrival_number
from api.tests.fixtures.pg import as_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def ensure_settings(session: AsyncSession, user_id: UUID, company_id: UUID, next_arrival_number: int) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, next_arrival_number) VALUES (:u, :c, :n)
      ON CONFLICT (company_id) DO UPDATE SET next_arrival_number = EXCLUDED.next_arrival_number
    """),
    {"u": user_id, "c": company_id, "n": next_arrival_number},
  )


async def insert_supplier_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, arrival_number: int) -> None:
  supplier_id = (
    await session.execute(
      text("INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Test Supplier') RETURNING id"), {"u": user_id, "c": company_id}
    )
  ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
      VALUES (:u, :c, :s, :n, :number, DATE '2026-06-01', DATE '2026-06-30')
    """),
    {"u": user_id, "c": company_id, "s": supplier_id, "n": arrival_number, "number": f"INV-{arrival_number}"},
  )


class TestConfigurableStartFloor:
  async def test_returns_1_when_there_are_no_invoices_and_no_settings_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await get_next_arrival_number(session, s.company_id) == 1

  async def test_returns_1_when_the_floor_is_the_default_and_no_invoices_exist(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await ensure_settings(session, s.user_id, s.company_id, 1)
    assert await get_next_arrival_number(session, s.company_id) == 1

  async def test_starts_the_series_at_the_configured_floor_when_no_invoices_exist(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await ensure_settings(session, s.user_id, s.company_id, 248)
    assert await get_next_arrival_number(session, s.company_id) == 248

  async def test_continues_max_plus_1_once_an_invoice_reaches_the_floor(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await ensure_settings(session, s.user_id, s.company_id, 248)
    await insert_supplier_invoice(session, s.user_id, s.company_id, 248)
    assert await get_next_arrival_number(session, s.company_id) == 249

  async def test_ignores_a_floor_set_below_the_current_max(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_supplier_invoice(session, s.user_id, s.company_id, 300)
    await ensure_settings(session, s.user_id, s.company_id, 248)
    assert await get_next_arrival_number(session, s.company_id) == 301

  async def test_is_scoped_per_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    await ensure_settings(session, a.user_id, a.company_id, 500)
    await ensure_settings(session, b.user_id, b.company_id, 1)
    assert await get_next_arrival_number(session, a.company_id) == 500
    assert await get_next_arrival_number(session, b.company_id) == 1


class TestMembershipHardening:
  async def test_rejects_a_caller_who_is_not_a_member_of_the_target_company(self, session: AsyncSession) -> None:
    intruder = await seed_company(session)
    target = await seed_company(session)
    await ensure_settings(session, target.user_id, target.company_id, 10)

    async with as_user(session, intruder.user_id):
      with pytest.raises(RpcRaise, match="(?i)unauthorized"):
        await get_next_arrival_number(session, target.company_id)

  async def test_allows_a_member_of_the_target_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await ensure_settings(session, s.user_id, s.company_id, 7)
    async with as_user(session, s.user_id):
      assert await get_next_arrival_number(session, s.company_id) == 7

  async def test_trusts_service_callers_without_a_user_through_the_guard(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert isinstance(await get_next_arrival_number(session, s.company_id), int)
