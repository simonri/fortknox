"""Port of tests/pg/gron-teknik-deduction-type.pg.test.ts (20260930200100_gron_teknik_deduction_type.sql): the two
columns that store the skattereduktion kind accept 'gron_teknik' (crm#209, #3135) and still refuse anything else.

- invoice_items.deduction_type accepts gron_teknik, keeps rot, rut and NULL, and refuses near misses ('gron',
  'GRON_TEKNIK') and garbage with 23514 on invoice_items_deduction_type_check.
- rot_rut_payout_requests.deduction_type accepts gron_teknik and refuses garbage with 23514 on
  rot_rut_payout_requests_deduction_type_check.
- Exactly one CHECK per table mentions deduction_type and it lists gron_teknik: a constraint whose name drifted would
  make the migration's DROP ... IF EXISTS a silent no-op and leave the old rot/rut CHECK in force next to the new one.
- enforce_single_active_rot_rut_request is kind-agnostic: a grön teknik invoice joins a gron_teknik begäran, and a
  second active begäran for the same invoice is still refused with 23505.
"""

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_invoice(session: AsyncSession, user_id: UUID, company_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Kund', 'individual')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_date, due_date, currency, vat_treatment, vat_rate, deduction_total)
      VALUES (:id, :u, :c, :customer, '2026-09-01', '2026-09-30', 'SEK', 'standard_25', 25, 1875)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "customer": customer_id},
  )
  return invoice_id


async def insert_item(session: AsyncSession, invoice_id: UUID, deduction_type: str | None, work_type: str | None = None) -> UUID:
  item_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_items
        (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount,
         deduction_type, deduction_amount, labor_hours, work_type, housing_designation)
      VALUES (:id, :invoice, 0, 'Solpaneler med montage', 1, 'st', 10000, 10000, 25, 2500,
              :deduction_type, :deduction_amount, 8, :work_type, 'Exempelby 1:1')
    """),
    {"id": item_id, "invoice": invoice_id, "deduction_type": deduction_type, "deduction_amount": 1875 if deduction_type else 0, "work_type": work_type},
  )
  return item_id


async def insert_request(session: AsyncSession, user_id: UUID, company_id: UUID, deduction_type: str, status: str = "generated") -> UUID:
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
      VALUES (:id, :c, :u, :t, 'GT 2026-09-30', :status, 1875, 'gron_teknik_2026-09-30.xml')
    """),
    {"id": request_id, "c": company_id, "u": user_id, "t": deduction_type, "status": status},
  )
  return request_id


async def insert_request_item(session: AsyncSession, request_id: UUID, invoice_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount) VALUES (:id, :r, :i, 1875)"),
    {"id": uuid4(), "r": request_id, "i": invoice_id},
  )


async def deduction_type_checks(session: AsyncSession, table: str) -> list[tuple[str, str]]:
  rows = await session.execute(
    text("""
      SELECT c.conname AS name, pg_get_constraintdef(c.oid) AS def
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
       WHERE n.nspname = 'public'
         AND t.relname = :t
         AND c.contype = 'c'
         AND pg_get_constraintdef(c.oid) LIKE '%deduction_type%'
    """),
    {"t": table},
  )
  return [(row[0], row[1]) for row in rows]


async def user_and_company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


class TestGronTeknikDeductionKind:
  async def test_invoice_items_accepts_gron_teknik_and_keeps_rot_rut_and_null(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)

    item_id = await insert_item(session, invoice_id, "gron_teknik", "INSTALLATION_SOLCELLER")
    stored = (
      await session.execute(text("SELECT deduction_type, work_type, deduction_amount FROM invoice_items WHERE id = :id"), {"id": item_id})
    ).one()
    assert (stored.deduction_type, stored.work_type) == ("gron_teknik", "INSTALLATION_SOLCELLER")
    assert stored.deduction_amount == Decimal(1875)

    assert await insert_item(session, invoice_id, "rot", "BYGG")
    assert await insert_item(session, invoice_id, "rut", "STAD")
    assert await insert_item(session, invoice_id, None)

  async def test_invoice_items_still_refuses_any_other_kind_with_23514_on_the_named_constraint(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)

    for bad in ("gron", "GRON_TEKNIK", "invalid"):
      async with refused(session) as refusal:
        await insert_item(session, invoice_id, bad, "INSTALLATION_SOLCELLER")
      assert (refusal.sqlstate, refusal.constraint) == ("23514", "invoice_items_deduction_type_check")

  async def test_rot_rut_payout_requests_accepts_gron_teknik_and_refuses_garbage_with_23514(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)

    assert await insert_request(session, user_id, company_id, "gron_teknik")
    assert await insert_request(session, user_id, company_id, "rot")
    async with refused(session) as refusal:
      await insert_request(session, user_id, company_id, "gront")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "rot_rut_payout_requests_deduction_type_check")

  async def test_leaves_exactly_one_deduction_type_check_per_table_and_it_lists_gron_teknik(self, session: AsyncSession) -> None:
    for table, name in (
      ("invoice_items", "invoice_items_deduction_type_check"),
      ("rot_rut_payout_requests", "rot_rut_payout_requests_deduction_type_check"),
    ):
      checks = await deduction_type_checks(session, table)
      assert [check[0] for check in checks] == [name]
      assert "gron_teknik" in checks[0][1]
      assert "rot" in checks[0][1]
      assert "rut" in checks[0][1]

  async def test_the_single_active_begaran_trigger_treats_a_gron_teknik_invoice_like_any_other(self, session: AsyncSession) -> None:
    user_id, company_id = await user_and_company(session)
    invoice_id = await seed_invoice(session, user_id, company_id)
    await insert_item(session, invoice_id, "gron_teknik", "INSTALLATION_LADDPUNKT")

    first = await insert_request(session, user_id, company_id, "gron_teknik")
    await insert_request_item(session, first, invoice_id)

    second = await insert_request(session, user_id, company_id, "gron_teknik")
    async with refused(session) as refusal:
      await insert_request_item(session, second, invoice_id)
    assert refusal.sqlstate == "23505"
