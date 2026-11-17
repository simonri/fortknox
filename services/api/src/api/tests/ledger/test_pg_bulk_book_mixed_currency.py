"""Port of tests/pg/bulk-book-mixed-currency.pg.test.ts (20260726100000_bulk_book_transactions_currency_guard).

bulk_book_transactions used to sum the transactions' amounts across the selection without looking at their currency,
so a SEK + EUR batch produced one scalar (100 EUR + 100 SEK = 200) and a samlingsverifikat stating an amount that
matched no affärshändelse. BFL 4 kap 6 § requires one redovisningsvaluta and BFL 5 kap 7 § the real belopp: the guard
refuses with BULK_BOOK_MIXED_CURRENCY. A HOMOGENEOUS non-SEK batch is refused too (BULK_BOOK_FOREIGN_CURRENCY): the
line debit/credit columns are always kronor and the booking has no exchange rate. A NULL currency reads as the column
default SEK.

needs_stub: bulk_book_transactions is banking's python_service RPC, a PortStub in api.transactions.service until
banking ports it (PLAN 4.10). The TS called it as the member (withUserContext): here under `as_user`.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.transactions.service import bulk_book_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.transactions.service.bulk_book_transactions")]


async def seed_tenant(session: AsyncSession) -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  fiscal_period_id = await insert_fiscal_period(session, user_id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31))
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      SELECT :u, :c, n, name, cls, atype, nbal, true
      FROM (VALUES
        ('1930', 'Bankkonto',             1, 'asset',     'debit'),
        ('2611', 'Utgående moms 25%',     2, 'liability', 'credit'),
        ('3001', 'Försäljning 25% moms',  3, 'revenue',   'credit')
      ) AS t(n, name, cls, atype, nbal)
    """),
    {"u": user_id, "c": company_id},
  )
  return Seeded(user_id, company_id, fiscal_period_id)


async def insert_transaction(session: AsyncSession, seeded: Seeded, amount: int, currency: Any = "SEK") -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
      VALUES (:id, :u, :c, '2026-06-05', 'Bank tx', :amount, :currency, 'uncategorized')
    """),
    {"id": tx_id, "u": seeded.user_id, "c": seeded.company_id, "amount": amount, "currency": currency},
  )
  return tx_id


def samlingsverifikation(amount: int, currency: str = "SEK", description: str = "Samlingsverifikation 2026-06-05") -> dict[str, Any]:
  return {
    "description": description,
    "lines": [
      {"account_number": "1930", "debit_amount": amount, "credit_amount": 0, "currency": currency},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": amount, "currency": currency},
    ],
  }


async def company_rows(session: AsyncSession, table: str, company_id: UUID) -> list[Any]:
  column = "transaction_id" if table == "transaction_voucher_links" else "id"
  return list((await session.execute(text(f"SELECT {column} FROM {table} WHERE company_id = :c"), {"c": company_id})).all())


async def test_refuses_a_mixed_currency_selection_on_the_create_new_path(session: AsyncSession) -> None:
  seeded = await seed_tenant(session)
  sek_tx = await insert_transaction(session, seeded, 100, "SEK")
  eur_tx = await insert_transaction(session, seeded, 100, "EUR")

  # The caller-built lines look internally consistent against the naive scalar sum (200) the old body computed: that
  # is exactly the booking the guard must stop.
  async with as_user(session, seeded.user_id, seeded.company_id):
    result = await bulk_book_transactions(session, [sek_tx, eur_tx], None, samlingsverifikation(200), seeded.company_id)
    assert result["ok"] is False
    assert result["code"] == "BULK_BOOK_MIXED_CURRENCY"
    assert {"SEK", "EUR"} <= set(result["details"]["currencies"])

    # Nothing was posted and nothing was linked.
    assert await company_rows(session, "journal_entries", seeded.company_id) == []
    assert await company_rows(session, "transaction_voucher_links", seeded.company_id) == []


async def test_refuses_a_mixed_currency_selection_on_the_link_existing_path(session: AsyncSession) -> None:
  seeded = await seed_tenant(session)
  sek_tx = await insert_transaction(session, seeded, 100, "SEK")
  eur_tx = await insert_transaction(session, seeded, 100, "EUR")

  # A posted verifikat whose bank net (+200) matches the naive scalar sum, so only the currency guard can reject this.
  entry_id = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=1,
    entry_date=date(2026, 6, 5),
    description="Manual dagssumma",
    lines=(Line("1930", debit_amount=Decimal(200)), Line("3001", credit_amount=Decimal(200))),
  )

  async with as_user(session, seeded.user_id, seeded.company_id):
    result = await bulk_book_transactions(session, [sek_tx, eur_tx], entry_id, None, seeded.company_id)
    assert result["ok"] is False
    assert result["code"] == "BULK_BOOK_MIXED_CURRENCY"

    links = (await session.execute(text("SELECT transaction_id FROM transaction_voucher_links WHERE journal_entry_id = :e"), {"e": entry_id})).all()
    assert links == []


async def test_treats_a_null_currency_as_the_column_default_sek_and_still_books(session: AsyncSession) -> None:
  seeded = await seed_tenant(session)
  legacy_tx = await insert_transaction(session, seeded, 100, None)
  sek_tx = await insert_transaction(session, seeded, 200, "SEK")

  async with as_user(session, seeded.user_id, seeded.company_id):
    result = await bulk_book_transactions(session, [legacy_tx, sek_tx], None, samlingsverifikation(300), seeded.company_id)
  assert result["ok"] is True
  assert result["linked_tx_count"] == 2
  assert result["tx_sum"] == 300


async def test_refuses_a_homogeneous_non_sek_selection_because_the_ledger_columns_are_always_kronor(session: AsyncSession) -> None:
  seeded = await seed_tenant(session)
  eur1 = await insert_transaction(session, seeded, 100, "EUR")
  eur2 = await insert_transaction(session, seeded, 200, "EUR")

  # The old body accepted this batch and wrote 300 into the always-SEK debit/credit columns: a verifikat read as 300
  # kronor by balansräkning, moms and SIE while the affärshändelse was 300 euro.
  async with as_user(session, seeded.user_id, seeded.company_id):
    result = await bulk_book_transactions(
      session, [eur1, eur2], None, samlingsverifikation(300, "EUR", "Samlingsverifikation EUR 2026-06-05"), seeded.company_id
    )
    assert result["ok"] is False
    assert result["code"] == "BULK_BOOK_FOREIGN_CURRENCY"
    assert result["details"]["currency"] == "EUR"

    # Nothing was posted and nothing was linked.
    assert await company_rows(session, "journal_entries", seeded.company_id) == []
    assert await company_rows(session, "transaction_voucher_links", seeded.company_id) == []
