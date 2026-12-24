"""Port of tests/pg/bank-account-identity.pg.test.ts (5): one bank account, one identity. Two cash_accounts rows are the
same bank account when their normalized IBAN and currency match: the ingest guard always said so, the booking guard
compared row ids, so a reconnect twin (1930 and 1940 on one IBAN) hid a booked copy of the same movement."""

from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.reconciliation.accounts import list_reconciliation_accounts
from api.tests.banking.pg_world import insert_cash_account, insert_transaction
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, seed_company, set_active_company
from api.transactions.booking_duplicate import BookedDuplicateCandidate, detect_booked_duplicate_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE4550000000058398257466"
DAY = date(2026, 3, 10)


@dataclass(frozen=True, slots=True)
class Books:
  session: AsyncSession
  owner: Seeded

  async def cash_account(self, ledger: str, iban: str = IBAN) -> str:
    return await insert_cash_account(self.session, self.owner.company_id, ledger, iban=iban, is_primary=ledger == "1930")

  async def booked(self, ledger: str, voucher_number: int = 1) -> str:
    lines = [Line(ledger, credit_amount="345.5"), Line("6110", debit_amount="345.5")]
    return str(await insert_posted_journal_entry(self.session, self.owner, voucher_number=voucher_number, entry_date=DAY, lines=lines))

  async def bank_row(self, cash_account_id: str, entry: str | None = None) -> str:
    return await insert_transaction(
      self.session,
      self.owner.company_id,
      self.owner.user_id,
      amount="-345.5",
      transaction_date=DAY,
      cash_account_id=cash_account_id,
      journal_entry_id=entry,
    )

  async def duplicate_of(self, transaction_id: str, cash_account_id: str) -> BookedDuplicateCandidate | None:
    target = {"id": transaction_id, "date": "2026-03-10", "amount": -345.5, "currency": "SEK", "cash_account_id": cash_account_id}
    async with as_user(self.session, self.owner.user_id, self.owner.company_id):
      return await detect_booked_duplicate_transaction(self.session, self.owner.company_id, target)

  async def rail(self) -> list[tuple[Any, bool]]:
    """The bank accounts of the reconciliation rail: (ledger, superseded)."""
    async with as_user(self.session, self.owner.user_id, self.owner.company_id):
      accounts = await list_reconciliation_accounts(self.session, self.owner.company_id, today="2026-11-01", with_status=False)
    return [(a["account_number"], a["superseded_by"] is not None) for a in accounts if a["kind"] == "bank"]


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Books:
  owner = await seed_company(session)
  await set_active_company(session, owner.user_id, owner.company_id)
  return Books(session, owner)


class TestTheBookingGuardReadsOneBankAccount:
  async def test_finds_a_booked_copy_of_the_movement_on_the_twin_row(self, b: Books) -> None:
    first, twin = await b.cash_account("1930"), await b.cash_account("1940")
    stored = await b.bank_row(first, await b.booked("1930"))
    hit = await b.duplicate_of(await b.bank_row(twin), twin)
    assert hit is not None
    assert str(hit["transaction_id"]) == stored

  async def test_two_accounts_with_their_own_ibans_stay_two_accounts(self, b: Books) -> None:
    first, other = await b.cash_account("1930"), await b.cash_account("1940", "SE7280000810340009783242")
    await b.bank_row(first, await b.booked("1930"))
    assert await b.duplicate_of(await b.bank_row(other), other) is None


class TestTheReconciliationRailKeepsTheAccountWithTheBookkeepingHistory:
  async def test_folds_away_the_row_without_history_however_new_it_is(self, b: Books) -> None:
    await b.cash_account("1930")
    twin = await b.cash_account("1940")
    await b.booked("1930")
    # A balance refresh moves updated_at: liveness says nothing about history.
    await b.session.execute(text("UPDATE cash_accounts SET balance = 100 WHERE id = :id"), {"id": twin})
    assert await b.rail() == [("1930", False), ("1940", True)]

  async def test_folds_away_neither_row_of_an_account_split_over_two_ledgers(self, b: Books) -> None:
    await b.cash_account("1930")
    await b.cash_account("1940")
    await b.booked("1930", 1)
    await b.booked("1940", 2)
    assert await b.rail() == [("1930", False), ("1940", False)]

  async def test_reads_a_spaced_iban_as_the_same_account(self, b: Books) -> None:
    await b.cash_account("1930")
    await b.cash_account("1940", "se45 5000 0000 0583 9825 7466")
    assert [superseded for _, superseded in await b.rail()].count(True) == 1
