"""Port of tests/pg/booking-links-other-account-row.pg.test.ts: a bank row booked from Bokför links the verifikat's
other bank-fed account too (linkOtherAccountRows, lib/reconciliation/voucher-bank-link.ts).

Booking the 1930 row of a transfer to the 1940 savings account, or a payout against the payment provider's balance on
1686, posted a verifikat with a line on that other account. Its row there stayed under Att bokföra, where it was
booked as the transfer a second time. Each booking door now runs the bank matcher for the verifikat on its other
accounts: an exact amount on the same day links, a rival leaves the row for a person.

The doors run as they do in the app (categorize_transaction behind categorize, the chat's approval and v1;
bulk_book_transactions behind bulk book), in the test's session as the company's owner. Every case is needs_stub:
linkOtherAccountRows is api.reconciliation.voucher_bank_link.link_other_account_rows (reconciliation.api.05), and
categorizeTransaction is api.transactions.categorize_core.categorize_transaction (banking.delta.17). The TS's
`unsupported == []` checks (requests its PostgREST-over-pg shim could not serve) have no counterpart: no PostgREST layer.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.tests.fixtures.pg import insert_cash_account, insert_transaction, seed_company, set_active_company
from api.transactions.bulk_book import bulk_book_transactions
from api.transactions.categorize_core import categorize_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  pytest.mark.needs_stub("api.reconciliation.voucher_bank_link.link_other_account_rows, api.transactions.categorize_core.categorize_transaction"),
]

DAY = date(2026, 3, 16)


@dataclass(frozen=True, slots=True)
class Books:
  user_id: UUID
  company_id: UUID
  cash1930: UUID
  cash1940: UUID
  cash1686: UUID


async def books(session: AsyncSession) -> Books:
  """Checking account 1930 (primary), savings 1940 and the payment provider's balance on 1686, all bank-fed."""
  seeded = await seed_company(session)
  await set_active_company(session, seeded.user_id, seeded.company_id)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      SELECT :u, :c, n, name, cls, atype, nbal, true
      FROM (VALUES
        ('1686', 'Fordringar för kontokort och kuponger', 1, 'asset', 'debit'),
        ('1930', 'Företagskonto', 1, 'asset', 'debit'),
        ('1940', 'Övriga bankkonton', 1, 'asset', 'debit')
      ) AS t(n, name, cls, atype, nbal)
    """),
    {"u": seeded.user_id, "c": seeded.company_id},
  )
  cash1930 = await insert_cash_account(session, seeded.company_id, "1930", is_primary=True)
  cash1940 = await insert_cash_account(session, seeded.company_id, "1940")
  cash1686 = await insert_cash_account(session, seeded.company_id, "1686")
  return Books(seeded.user_id, seeded.company_id, cash1930, cash1940, cash1686)


async def row(session: AsyncSession, b: Books, cash: UUID, amount: int) -> UUID:
  return await insert_transaction(session, b.company_id, b.user_id, transaction_date=DAY, amount=amount, cash_account_id=cash)


async def pointer_of(session: AsyncSession, transaction_id: UUID) -> UUID | None:
  return (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :t"), {"t": transaction_id})).scalar_one()


async def lines_of(session: AsyncSession, journal_entry_id: Any) -> list[tuple[str, Decimal, Decimal]]:
  rows = await session.execute(
    text("""
      SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines
      WHERE journal_entry_id = :e ORDER BY account_number
    """),
    {"e": journal_entry_id},
  )
  return [(r[0], r[1], r[2]) for r in rows]


async def book_transfer(session: AsyncSession, b: Books, row1930: UUID) -> str:
  """Bokför on the 1930 row: the transfer, its counter account 1940."""
  outcome = await run_with_actor(
    CommitActor(type="user"),
    lambda: categorize_transaction(
      session,
      b.user_id,
      b.company_id,
      str(row1930),
      {"is_business": True, "category": "expense_other", "account_override": "1940"},
      on_booked="refuse",
      invoice_match_intercept=False,
    ),
  )
  assert outcome["ok"] is True and outcome["dryRun"] is False, outcome
  entry = str(outcome["booked"]["journal_entry_id"])
  assert await lines_of(session, entry) == [("1930", Decimal(0), Decimal(5000)), ("1940", Decimal(5000), Decimal(0))]
  return entry


class TestABankRowBookedFromBokforLinksTheOtherAccountOfItsVerifikat:
  async def test_categorize_the_transfer_booked_from_its_1930_row_takes_the_open_1940_row_too(self, session: AsyncSession) -> None:
    b = await books(session)
    row1930 = await row(session, b, b.cash1930, -5000)
    row1940 = await row(session, b, b.cash1940, 5000)

    entry = await book_transfer(session, b, row1930)

    assert str(await pointer_of(session, row1930)) == entry
    assert str(await pointer_of(session, row1940)) == entry

  async def test_categorize_two_open_rows_of_the_amount_on_the_other_account_stay_for_a_person(self, session: AsyncSession) -> None:
    b = await books(session)
    row1930 = await row(session, b, b.cash1930, -5000)
    first = await row(session, b, b.cash1940, 5000)
    second = await row(session, b, b.cash1940, 5000)

    entry = await book_transfer(session, b, row1930)

    assert str(await pointer_of(session, row1930)) == entry
    assert await pointer_of(session, first) is None
    assert await pointer_of(session, second) is None

  async def test_bulk_book_a_payout_booked_against_the_1686_balance_takes_the_open_1686_row(self, session: AsyncSession) -> None:
    b = await books(session)
    payout = await row(session, b, b.cash1930, 980)
    balance = await row(session, b, b.cash1686, -980)

    outcome = await run_with_actor(
      CommitActor(type="user"),
      lambda: bulk_book_transactions(
        session,
        b.company_id,
        b.user_id,
        structlog.get_logger("pg-test"),
        {
          "tx_ids": [str(payout)],
          "entry_description": "Utbetalning från betaltjänsten",
          "manual_lines": [
            {"account_number": "1930", "debit_amount": 980, "credit_amount": 0, "currency": "SEK"},
            {"account_number": "1686", "debit_amount": 0, "credit_amount": 980, "currency": "SEK"},
          ],
        },
      ),
    )

    assert outcome.ok is True, outcome
    entry = str(outcome.data["journal_entry_id"])
    assert str(await pointer_of(session, balance)) == entry
