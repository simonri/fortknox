"""src/lib/core/bookkeeping/__tests__/journal-entry-transactions.test.ts, against the database.

The TS queued one PostgREST result per query and asserted on the filters sent; here the anchors are real rows. The
"resolved once, company-scoped" assertions become rows: a transaction reached through two anchors is listed once, and
another company's transaction reached through a payment row (payment rows are not filtered by company) is not listed.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_entry_transactions import get_journal_entry_linked_transactions
from api.tests.fixtures.pg import Seeded, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def replica(session: AsyncSession, sql: str, params: dict[str, Any]) -> None:
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text(sql), params)
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def bank(s: Seeded, session: AsyncSession, day: str, amount: int, description: str = "BGGIRERING", je: str | None = None) -> str:
  tx = await insert_transaction(
    session, s.company_id, s.user_id, amount=amount, transaction_date=date.fromisoformat(day), description=description, journal_entry_id=None
  )
  if je is not None:
    await replica(session, "UPDATE transactions SET journal_entry_id = :je WHERE id = :id", {"je": je, "id": tx})
  return str(tx)


async def voucher_link(session: AsyncSession, s: Seeded, tx: str, je: str) -> None:
  await replica(
    session,
    "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :je, 500)",
    {"u": s.user_id, "c": s.company_id, "t": tx, "je": je},
  )


async def invoice_payment(session: AsyncSession, s: Seeded, tx: str, je: str) -> None:
  await replica(
    session,
    """
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id, transaction_id)
      VALUES (:u, :c, :i, DATE '2026-09-01', 100, :je, :t)
    """,
    {"u": s.user_id, "c": s.company_id, "i": uuid4(), "je": je, "t": tx},
  )


async def supplier_payment(session: AsyncSession, s: Seeded, tx: str, je: str) -> None:
  await replica(
    session,
    """
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id, transaction_id)
      VALUES (:u, :c, :i, DATE '2026-09-01', 100, :je, :t)
    """,
    {"u": s.user_id, "c": s.company_id, "i": uuid4(), "je": je, "t": tx},
  )


async def skattekonto(session: AsyncSession, company_id: UUID, je: str, day: str, description: str, amount: Decimal | int) -> str:
  row_id = str(uuid4())
  await replica(
    session,
    """
      INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
      VALUES (:id, :c, :k, :d, :t, :a, 'booked', :je)
    """,
    {"id": row_id, "c": company_id, "k": row_id, "d": date.fromisoformat(day), "t": description, "a": amount, "je": je},
  )
  return row_id


class TestGetJournalEntryLinkedTransactions:
  async def test_returns_the_1_1_pointer_as_a_bank_handelse(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    tx = await bank(s, session, "2026-09-05", 123, je=je)
    assert await get_journal_entry_linked_transactions(session, s.company_id, je) == [
      {"kind": "bank", "id": tx, "date": "2026-09-05", "description": "BGGIRERING", "amount": 123, "currency": "SEK"}
    ]

  async def test_follows_the_junction_and_payment_rows_and_resolves_them_once_company_scoped(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    je = str(uuid4())
    # The pointer stays NULL on a split.
    tx_a = await bank(s, session, "2026-09-01", 500)
    tx_b = await bank(s, session, "2026-09-03", -200, "Faktura 1001")
    tx_c = await bank(s, session, "2026-09-02", -300, "Leverantör")
    foreign = await bank(other, session, "2026-09-04", 999, "Annat AB")
    await voucher_link(session, s, tx_a, je)
    # tx-a appears in two anchors but is listed once.
    await invoice_payment(session, s, tx_a, je)
    await invoice_payment(session, s, tx_b, je)
    await supplier_payment(session, s, tx_c, je)
    # A payment row is not itself company-keyed in the lookup: the by-id read is what keeps this one out.
    await invoice_payment(session, s, foreign, je)
    refs = await get_journal_entry_linked_transactions(session, s.company_id, je)
    assert [r["id"] for r in refs] == [tx_b, tx_c, tx_a]

  async def test_returns_a_skattekonto_row_with_its_skatteverket_columns_mapped(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    row = await skattekonto(session, s.company_id, je, "2026-09-05", "Intäktsränta", Decimal("123.00"))
    assert await get_journal_entry_linked_transactions(session, s.company_id, je) == [
      {"kind": "skattekonto", "id": row, "date": "2026-09-05", "description": "Intäktsränta", "amount": 123, "currency": None}
    ]

  async def test_sorts_bank_and_skattekonto_rows_together_newest_first(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    old = await bank(s, session, "2026-08-30", 10, je=je)
    new = await bank(s, session, "2026-09-10", 20, je=je)
    mid = await skattekonto(session, s.company_id, je, "2026-09-05", "Inbetalning", 5)
    assert [r["id"] for r in await get_journal_entry_linked_transactions(session, s.company_id, je)] == [new, mid, old]

  async def test_resolves_to_nothing_for_an_entry_with_no_handelse(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await get_journal_entry_linked_transactions(session, s.company_id, str(uuid4())) == []
