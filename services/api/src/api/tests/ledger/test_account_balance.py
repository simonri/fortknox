"""Port of src/lib/bookkeeping/__tests__/account-balance.test.ts (4 cases) against
api.accounts.account_balance.account_balance_through, on real rows: the TS queued Supabase answers for the
account_ib_floor RPC and the two-step entry-lines read; here the IB and the postings are verifikat in the migrated
database. The lines' read failure is a failing statement, the IB's a driver error raised where the read runs."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.accounts import account_balance
from api.accounts.account_balance import account_balance_through
from api.models.user import User
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.reconciliation.rows import failing_statements
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def driver_error(message: str) -> DBAPIError:
  return DBAPIError("SELECT", {}, Exception(message))


async def loan_after_one_year_end(session: AsyncSession, company: UUID, user: User) -> None:
  """2893 after one year-end: the loan of 2025 (credit 50 000) and the IB of 2026 that restates it."""
  p2025 = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
  p2026 = await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))
  await insert_entry(session, company, user.id, p2025, [("1930", 50000, 0), ("2893", 0, 50000)], entry_date=date(2025, 3, 1))
  await insert_entry(session, company, user.id, p2026, [("1930", 50000, 0), ("2893", 0, 50000)], entry_date=date(2026, 1, 1), source_type="opening_balance")


class TestAccountBalanceThrough:
  async def test_counts_from_the_latest_ingaende_balans_on_so_the_years_it_restates_count_once(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Every posting sums to -100 000; the balance is -50 000, read from the IB date on.
    await loan_after_one_year_end(session, company, user)
    # Booked after the day asked about: outside the window.
    p2026 = await insert_period(session, company, user.id, start=date(2027, 1, 1), end=date(2027, 12, 31))
    await insert_entry(session, company, user.id, p2026, [("2893", 1000, 0), ("1930", 0, 1000)], entry_date=date(2027, 2, 1))

    assert await account_balance_through(session, company, "2893", "2026-11-12") == Decimal("-50000")

  async def test_sums_all_history_through_the_day_for_an_account_that_never_had_an_ingaende_balans(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("1930", 50000, 0), ("2893", 0, 50000)], entry_date=date(2026, 2, 1))
    await insert_entry(session, company, user.id, period, [("2893", 12000, 0), ("1930", 0, 12000)], entry_date=date(2026, 6, 1))
    await insert_entry(session, company, user.id, period, [("2893", 5000, 0), ("1930", 0, 5000)], entry_date=date(2026, 11, 13))

    assert await account_balance_through(session, company, "2893", "2026-11-12") == Decimal("-38000")

  async def test_answers_none_never_0_when_the_lines_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    await loan_after_one_year_end(session, company, user)

    # The line read alone: the floor's own statement goes through.
    async with failing_statements(session, r"debit_amount[\s\S]* FROM journal_entry_lines", "connection reset", "08006"):
      assert await account_balance_through(session, company, "2893", "2026-11-12") is None

  async def test_raises_when_the_ingaende_balans_cannot_be_read(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Without the floor there is no balance to state.
    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
      raise driver_error("statement timeout")

    monkeypatch.setattr(account_balance, "account_ib_floor", refuse)
    with pytest.raises(Exception, match="Kunde inte läsa ingående balans: .*statement timeout"):
      await account_balance_through(session, company, "2893", "2026-11-12")
