"""Port of tests/pg/invoice-credit-undone.pg.test.ts: invoices.credit_undone_at, the mark of a credit note whose credit
was undone (Ångra kreditering, api.invoices.uncredit_invoice).

Only a cancelled credit note carries it, and while it does the row cannot leave 'cancelled': the credit flow reopens a
cancelled, unissued draft with its KR number, and an undone credit note was issued, so its number must never be issued a
second time (ML 17 kap 24 § p. 2). Cancelled, it frees the credit cap like any cancelled credit note."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Seeded, constraint_definition, refused, seed_company
from api.tests.invoicing.conftest import insert_invoice, invoice_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSTRAINT = "invoices_credit_undone_is_cancelled_credit_note"
DAY = date(2026, 11, 6)
UNDO = "status = 'cancelled', credit_undone_at = now()"


@dataclass
class Credited:
  session: AsyncSession
  s: Seeded
  original: UUID
  credit_note: UUID

  async def set(self, invoice: UUID, assignments: str) -> None:
    await self.session.execute(text(f"UPDATE invoices SET {assignments} WHERE id = :id"), {"id": invoice})

  async def credit_again(self) -> UUID:
    return await insert(self.session, self.s, "KR2", -42975, credited_invoice_id=self.original)


async def insert(session: AsyncSession, s: Seeded, prefix: str, total: int, *, status: str = "sent", **columns: Any) -> UUID:
  return await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status=status,
    invoice_number=f"{prefix}-{uuid4()}",
    customer_id=None,
    invoice_date=DAY,
    due_date=DAY,
    subtotal=Decimal(0),
    vat_amount=Decimal(0),
    total=Decimal(total),
    **columns,
  )


async def original_with_credit_note(session: AsyncSession) -> Credited:
  s = await seed_company(session)
  original = await insert(session, s, "F", 42975)
  return Credited(session, s, original, await insert(session, s, "KR", -42975, credited_invoice_id=original))


async def test_the_constraint_is_validated(session: AsyncSession) -> None:
  definition, validated = await constraint_definition(session, "invoices", CONSTRAINT)
  assert definition
  assert validated is True


async def test_marks_a_cancelled_credit_note_as_undone(session: AsyncSession) -> None:
  c = await original_with_credit_note(session)
  await c.set(c.credit_note, UNDO)
  row = await invoice_row(session, c.credit_note)
  assert row["status"] == "cancelled"
  assert row["credit_undone_at"] is not None


async def test_refuses_the_mark_on_an_issued_credit_note_and_on_an_invoice_that_credits_nothing(session: AsyncSession) -> None:
  c = await original_with_credit_note(session)
  async with refused(session, CONSTRAINT):
    await c.set(c.credit_note, "credit_undone_at = now()")
  async with refused(session, CONSTRAINT):
    await c.set(c.original, UNDO)
  async with refused(session, CONSTRAINT):
    await insert(session, c.s, "F", 100, status="cancelled", credit_undone_at=datetime.now(UTC))


async def test_keeps_an_undone_credit_note_cancelled(session: AsyncSession) -> None:
  c = await original_with_credit_note(session)
  await c.set(c.credit_note, UNDO)
  async with refused(session, CONSTRAINT):
    await c.set(c.credit_note, "status = 'draft'")


async def test_the_original_takes_a_full_credit_again_once_the_credit_is_undone(session: AsyncSession) -> None:
  c = await original_with_credit_note(session)
  async with refused(session, "(?i)exceeds the invoice total"):
    await c.credit_again()
  await c.set(c.credit_note, UNDO)
  assert (await invoice_row(session, await c.credit_again()))["credited_invoice_id"] == c.original
