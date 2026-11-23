"""Port of tests/pg/supplier-invoice-bank-entered.pg.test.ts (migration 20260906210200_supplier_invoice_bank_entered,
#2220): the nullable bank_entered_at column and the kept clear_supplier_invoice_bank_entered trigger, which drops the
mark when a payment lands (paid_amount up, or the row reaching 'paid') and leaves it alone for every other write.

The two RLS cases (the UPDATE policy reaching the column, a member of another company seeing nothing) run on tenancy's
company_scope, the ORM scoping that replaces RLS (PLAN 4.2).
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.purchasing import SupplierInvoice
from api.tests.fixtures.pg import insert_company_member, insert_user, seed_company
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARK = datetime(2026, 9, 6, 10, 0, tzinfo=UTC)
_DEFAULT_MARK = object()


async def seed(session: AsyncSession, *, status: str = "approved", bank_entered_at: object = _DEFAULT_MARK) -> tuple[UUID, UUID, UUID]:
  s = await seed_company(session)
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, bankgiro) VALUES (:id, :u, :c, 'Derome Bygg AB', '5050-1055')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, subtotal, vat_amount, total,
         remaining_amount, status, approved_at, bank_entered_at)
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, DATE '2026-06-23', DATE '2026-07-07', 590, 147.5, 737.5, 737.5, :status,
              TIMESTAMPTZ '2026-06-24T08:00:00Z', :mark)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "s": supplier_id,
      "number": f"CD-{str(invoice_id)[:8]}",
      "status": status,
      "mark": MARK if bank_entered_at is _DEFAULT_MARK else bank_entered_at,
    },
  )
  return s.user_id, s.company_id, invoice_id


async def read_mark(session: AsyncSession, invoice_id: UUID) -> datetime | None:
  return (await session.execute(text("SELECT bank_entered_at FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()


async def write(session: AsyncSession, invoice_id: UUID, assignments: str) -> None:
  await session.execute(text(f"UPDATE supplier_invoices SET {assignments} WHERE id = :id"), {"id": invoice_id})


class TestBankEnteredAt:
  async def test_defaults_to_null(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session, bank_entered_at=None)
    assert await read_mark(session, invoice_id) is None

  async def test_is_cleared_when_a_full_payment_lands(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session)
    # The mark-paid and bank-match routes write exactly these fields.
    await write(session, invoice_id, "status = 'paid', paid_amount = 737.5, remaining_amount = 0, paid_at = now()")
    assert await read_mark(session, invoice_id) is None

  async def test_is_cleared_when_a_partial_payment_lands(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session)
    await write(session, invoice_id, "status = 'partially_paid', paid_amount = 200, remaining_amount = 537.5")
    assert await read_mark(session, invoice_id) is None

  async def test_is_cleared_when_the_row_reaches_paid_even_without_paid_amount_moving(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session)
    await write(session, invoice_id, "status = 'paid'")
    assert await read_mark(session, invoice_id) is None

  async def test_survives_the_overdue_cron_flip_and_the_flip_back(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session)
    await write(session, invoice_id, "status = 'overdue'")
    assert await read_mark(session, invoice_id) == MARK
    await write(session, invoice_id, "status = 'approved'")
    assert await read_mark(session, invoice_id) == MARK

  async def test_survives_a_metadata_edit_that_touches_neither_status_nor_paid_amount(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session)
    await write(session, invoice_id, "due_date = DATE '2026-07-21', notes = 'x'")
    assert await read_mark(session, invoice_id) == MARK

  async def test_is_left_alone_by_a_payment_reversal(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session, status="partially_paid")
    await write(session, invoice_id, "paid_amount = 200, remaining_amount = 537.5")
    assert await read_mark(session, invoice_id) is None
    await write(session, invoice_id, "bank_entered_at = TIMESTAMPTZ '2026-09-07T10:00:00Z'")
    await write(session, invoice_id, "status = 'approved', paid_amount = 0, remaining_amount = 737.5, paid_at = NULL")
    assert await read_mark(session, invoice_id) == datetime(2026, 9, 7, 10, 0, tzinfo=UTC)

  async def test_does_not_override_a_value_written_explicitly_in_the_same_statement(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session)
    await write(session, invoice_id, "status = 'paid', paid_amount = 737.5, remaining_amount = 0, bank_entered_at = TIMESTAMPTZ '2026-09-08T10:00:00Z'")
    assert await read_mark(session, invoice_id) == datetime(2026, 9, 8, 10, 0, tzinfo=UTC)

  async def test_is_writable_by_a_company_member(self, session: AsyncSession) -> None:
    user_id, company_id, invoice_id = await seed(session, bank_entered_at=None)
    marked = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)
    async with company_scope(session, user_id, company_id):
      updated = (
        await session.execute(update(SupplierInvoice).where(SupplierInvoice.id == invoice_id).values(bank_entered_at=marked).returning(SupplierInvoice.id))
      ).all()
    assert len(updated) == 1
    assert await read_mark(session, invoice_id) == marked

  async def test_is_invisible_to_a_member_of_another_company(self, session: AsyncSession) -> None:
    _, _, invoice_id = await seed(session, bank_entered_at=None)
    outsider = await insert_user(session)
    other = await seed_company(session)
    await insert_company_member(session, other.company_id, outsider, "owner")
    async with company_scope(session, outsider, other.company_id):
      updated = (
        await session.execute(
          update(SupplierInvoice).where(SupplierInvoice.id == invoice_id).values(bank_entered_at=datetime.now(UTC)).returning(SupplierInvoice.id)
        )
      ).all()
    assert updated == []
    assert await read_mark(session, invoice_id) is None
