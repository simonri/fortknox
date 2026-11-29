"""Port of tests/pg/supplier-credit-note-not-payable.pg.test.ts (invoicing.tests.02): the
supplier_invoices_credit_note_not_payable CHECK. A supplier credit note is a reversal, never a payable: it must not sit
in the attest/payment lifecycle (registered, approved, overdue, paid, partially_paid). Ordinary supplier invoices keep
the whole lifecycle.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAYABLE_STATES = ("registered", "approved", "overdue", "paid", "partially_paid")


@dataclass(frozen=True, slots=True)
class SupplierInvoicePair:
  company_id: UUID
  original_id: UUID
  credit_note_id: UUID
  insert_credit_note: Callable[[str], Awaitable[UUID]]


async def seed_supplier_invoice_pair(session: AsyncSession) -> SupplierInvoicePair:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id)

  supplier_id = (
    await session.execute(
      text("INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Hi3G Access AB') RETURNING id"), {"u": user_id, "c": company_id}
    )
  ).scalar_one()

  original_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, status, subtotal, vat_amount, total, remaining_amount)
      VALUES (:id, :u, :c, :s, 4, '528285626420', '2026-08-03', '2026-08-17', 'credited', 1048, 262, 1310, 0)
    """),
    {"id": original_id, "u": user_id, "c": company_id, "s": supplier_id},
  )

  next_arrival = iter(range(5, 1000))

  async def insert_credit_note(status: str) -> UUID:
    credit_note_id = uuid4()
    arrival = next(next_arrival)
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
           invoice_date, due_date, status, subtotal, vat_amount, total, remaining_amount, is_credit_note, credited_invoice_id)
        VALUES (:id, :u, :c, :s, :a, :n, '2026-09-04', '2026-09-04', :st, 1048, 262, 1310, 0, true, :o)
      """),
      {
        "id": credit_note_id,
        "u": user_id,
        "c": company_id,
        "s": supplier_id,
        "a": arrival,
        "n": f"KREDIT-528285626420-{arrival}",
        "st": status,
        "o": original_id,
      },
    )
    return credit_note_id

  return SupplierInvoicePair(company_id, original_id, await insert_credit_note("credited"), insert_credit_note)


async def set_status(session: AsyncSession, invoice_id: UUID, status: str) -> int:
  result = await session.execute(text("UPDATE supplier_invoices SET status = :s WHERE id = :id"), {"s": status, "id": invoice_id})
  return result.rowcount  # type: ignore[attr-defined]


class TestSupplierInvoicesCreditNoteNotPayable:
  @pytest.mark.parametrize("status", PAYABLE_STATES)
  async def test_rejects_moving_a_credit_note_to(self, session: AsyncSession, status: str) -> None:
    pair = await seed_supplier_invoice_pair(session)
    async with refused(session) as refusal:
      await set_status(session, pair.credit_note_id, status)
    assert refusal.sqlstate == "23514"

  async def test_rejects_inserting_a_credit_note_at_the_attest_entry_state(self, session: AsyncSession) -> None:
    # The state every creation path used before 20260904190000.
    pair = await seed_supplier_invoice_pair(session)
    async with refused(session) as refusal:
      await pair.insert_credit_note("registered")
    assert refusal.sqlstate == "23514"

  async def test_lets_a_credit_note_rest_at_credited_and_be_soft_deleted_to_reversed(self, session: AsyncSession) -> None:
    pair = await seed_supplier_invoice_pair(session)
    assert await set_status(session, pair.credit_note_id, "reversed") == 1

  async def test_leaves_ordinary_supplier_invoices_on_the_payable_lifecycle(self, session: AsyncSession) -> None:
    pair = await seed_supplier_invoice_pair(session)
    for status in ("registered", "approved", "overdue", "partially_paid", "paid"):
      assert await set_status(session, pair.original_id, status) == 1
