"""Port of src/lib/bookkeeping/__tests__/delete-correction-returns-bank-anchors.pg.test.ts (4 cases, #2364): deleting a
correction verifikat hands the bank anchors correctEntry moved onto it (the transactions pointer and the
transaction_voucher_links rows) back to the corrected original, before the FKs drop them with the row."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_lines, insert_posted_journal_entry, insert_transaction, post, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SALE = (Line("1930", debit_amount=0, credit_amount=1000), Line("4000", debit_amount=1000))
STORNO = (Line("1930", debit_amount=1000), Line("4000", credit_amount=1000))


async def posted(session: AsyncSession, s: Seeded, number: int, **kw: Any) -> UUID:
  return await insert_posted_journal_entry(session, s, voucher_number=number, lines=STORNO if kw.get("source_type") == "storno" else SALE, **kw)


async def seed(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '4000', 'Inköp', 4, 'expense', 'debit')
      ON CONFLICT DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  return s


async def corrected(session: AsyncSession) -> tuple[Seeded, UUID, UUID, UUID]:
  """correctEntry's end state: A1 reversed by storno A2, correction A3 (correction_of_id = A1) posted."""
  s = await seed(session)
  original = await posted(session, s, 1)
  storno = await posted(session, s, 2, source_type="storno", reverses_id=original)
  correction = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                   source_type, status, correction_of_id)
      VALUES (:id, :u, :c, :fp, 3, 'A', DATE '2026-06-01', 'Test entry', 'correction', 'draft', :orig)
    """),
    {"id": correction, "u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "orig": original},
  )
  await insert_lines(session, correction, SALE)
  await post(session, correction)
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
  return s, original, storno, correction


async def link(session: AsyncSession, s: Seeded, transaction_id: UUID, entry_id: UUID, amount: int) -> None:
  await session.execute(
    text("""
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (:id, :u, :c, :t, :je, :a, 'bank_line')
    """),
    {"id": uuid4(), "u": s.user_id, "c": s.company_id, "t": transaction_id, "je": entry_id, "a": amount},
  )


async def links_of(session: AsyncSession, transaction_id: UUID) -> list[tuple[UUID, str, Decimal]]:
  rows = await session.execute(
    text("SELECT journal_entry_id, role, allocated_amount FROM transaction_voucher_links WHERE transaction_id = :t ORDER BY journal_entry_id"),
    {"t": transaction_id},
  )
  return [(r[0], r[1], r[2]) for r in rows]


async def pointer_of(session: AsyncSession, transaction_id: UUID) -> UUID | None:
  return (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": transaction_id})).scalar_one()


async def is_booked(session: AsyncSession, transaction_id: UUID) -> bool:
  return (await session.execute(text("SELECT public.is_transaction_booked(:t)"), {"t": transaction_id})).scalar_one()


async def delete(session: AsyncSession, s: Seeded, entry_id: UUID) -> None:
  async with as_user(session, s.user_id, s.company_id):
    await engine.delete_last_voucher(session, s.company_id, str(entry_id))


async def test_bulk_book_n1_pointer_and_link_go_back_to_the_original_then_deleting_the_storno_leaves_the_row_booked(session: AsyncSession) -> None:
  s, original, storno, correction = await corrected(session)
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1000, journal_entry_id=correction)
  await session.execute(text("UPDATE transactions SET is_business = true WHERE id = :t"), {"t": tx})
  await link(session, s, tx, correction, -1000)

  await delete(session, s, correction)
  assert await pointer_of(session, tx) == original
  assert await links_of(session, tx) == [(original, "bank_line", Decimal("-1000.00"))]

  await delete(session, s, storno)
  assert (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": original})).scalar_one() == "posted"
  assert await is_booked(session, tx) is True


async def test_samlingsverifikat_every_link_goes_back_to_the_original(session: AsyncSession) -> None:
  s, original, storno, correction = await corrected(session)
  tx_a = await insert_transaction(session, s.company_id, s.user_id, amount=-600)
  tx_b = await insert_transaction(session, s.company_id, s.user_id, amount=-400)
  await link(session, s, tx_a, correction, -600)
  await link(session, s, tx_b, correction, -400)

  await delete(session, s, correction)
  assert await links_of(session, tx_a) == [(original, "bank_line", Decimal("-600.00"))]
  assert await links_of(session, tx_b) == [(original, "bank_line", Decimal("-400.00"))]
  assert await pointer_of(session, tx_a) is None
  # Mid-undo the original is reversed: nothing books the rows yet.
  assert await is_booked(session, tx_a) is False

  await delete(session, s, storno)
  assert await is_booked(session, tx_a) is True
  assert await is_booked(session, tx_b) is True


async def test_a_link_the_original_already_holds_is_not_duplicated(session: AsyncSession) -> None:
  s, original, _storno, correction = await corrected(session)
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1000)
  await link(session, s, tx, original, -1000)
  await link(session, s, tx, correction, -1000)

  await delete(session, s, correction)
  assert await links_of(session, tx) == [(original, "bank_line", Decimal("-1000.00"))]


async def test_deleting_a_plain_voucher_still_lets_the_fks_release_the_row(session: AsyncSession) -> None:
  s = await seed(session)
  entry_id = await posted(session, s, 1)
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=-1000, journal_entry_id=entry_id)
  await link(session, s, tx, entry_id, -1000)

  await delete(session, s, entry_id)
  assert await pointer_of(session, tx) is None
  assert await links_of(session, tx) == []
  assert await is_booked(session, tx) is False
