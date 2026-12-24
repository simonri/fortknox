"""Port of src/lib/salary/__tests__/agi-avgifter-liability-account.test.ts (13 cases).

accounted#68: the skattekonto's AGI draw must clear the account the company's own avgifter liability sits on, 2731 (the
salary module) or the group account 2730 (other payroll systems, SIE history), never the other. The read's cases ran on a
queued client; here they read real verifikat.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.agi.avgifter_liability_account import AVGIFTER_LIABILITY_ACCOUNTS, find_avgifter_liability_account, pick_avgifter_liability_account
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.salary.conftest import rename_table
from sqlalchemy.ext.asyncio import AsyncSession

type Line = dict[str, Any]


def credit(account_number: str, amount: float) -> Line:
  return {"account_number": account_number, "debit_amount": 0, "credit_amount": amount}


def debit(account_number: str, amount: float) -> Line:
  return {"account_number": account_number, "debit_amount": amount, "credit_amount": 0}


def entry(entry_date: str, *lines: Line) -> dict[str, Any]:
  return {"entry_date": entry_date, "lines": list(lines)}


class TestAvgifterLiabilityAccounts:
  def test_names_the_salary_module_account_and_the_bas_group_account(self) -> None:
    assert AVGIFTER_LIABILITY_ACCOUNTS == ("2731", "2730")


class TestPickAvgifterLiabilityAccount:
  def test_answers_2730_when_the_payroll_books_the_liability_on_the_group_account(self) -> None:
    assert pick_avgifter_liability_account([entry("2026-09-25", credit("2730", 22319)), entry("2026-09-12", debit("2730", 21645))]) == "2730"

  def test_answers_2731_after_a_salary_run_here(self) -> None:
    assert pick_avgifter_liability_account([entry("2026-09-25", credit("2731", 9426.5))]) == "2731"

  def test_takes_the_newest_booking_when_the_company_moved_from_2730_to_2731(self) -> None:
    entries = [entry("2026-03-25", credit("2731", 9426)), entry("2026-02-12", debit("2730", 8800)), entry("2026-01-25", credit("2730", 8800))]
    assert pick_avgifter_liability_account(entries) == "2731"

  def test_skips_draws_and_payments_to_reach_the_liability_booking(self) -> None:
    assert pick_avgifter_liability_account([entry("2026-10-12", debit("2731", 5000)), entry("2026-09-30", credit("2730", 5000))]) == "2730"

  def test_follows_a_move_between_the_two_accounts_to_the_account_it_moves_the_liability_to(self) -> None:
    # The company moved its open liability onto 2731: the next draw clears it there.
    moved = [entry("2026-09-30", debit("2730", 6284), credit("2731", 6284)), entry("2026-09-25", credit("2730", 3142))]
    assert pick_avgifter_liability_account(moved) == "2731"
    # The other way: the wrong draws moved off 2731 onto the liability on 2730.
    back = [entry("2026-09-30", debit("2731", 96569), credit("2730", 96569)), entry("2026-09-25", credit("2731", 100))]
    assert pick_avgifter_liability_account(back) == "2730"

  def test_skips_an_ingaende_balans_that_carries_the_liability_on_both_accounts(self) -> None:
    entries = [entry("2026-01-01", credit("2730", 1200), credit("2731", 800), debit("1930", 2000)), entry("2025-12-25", credit("2731", 800))]
    assert pick_avgifter_liability_account(entries) == "2731"

  def test_answers_none_when_the_newest_date_books_the_liability_on_both_accounts(self) -> None:
    entries = [entry("2026-09-25", credit("2730", 100)), entry("2026-09-25", credit("2731", 200)), entry("2026-08-25", credit("2731", 200))]
    assert pick_avgifter_liability_account(entries) is None

  def test_answers_none_with_no_liability_booking_at_all(self) -> None:
    assert pick_avgifter_liability_account([]) is None
    assert pick_avgifter_liability_account([entry("2026-09-12", debit("2731", 100))]) is None

  def test_counts_an_ingaende_balans_that_carries_the_liability_on_one_account(self) -> None:
    assert pick_avgifter_liability_account([entry("2026-01-01", credit("2730", 18000), debit("1930", 18000))]) == "2730"

  def test_ignores_lines_on_other_accounts_and_an_entry_with_no_lines(self) -> None:
    entries = [{"entry_date": "2026-09-26", "lines": None}, entry("2026-09-25", debit("7510", 3142), credit("2730", 3142))]
    assert pick_avgifter_liability_account(entries) == "2730"


@pytest.mark.asyncio
class TestFindAvgifterLiabilityAccount:
  async def test_reads_the_newest_posted_liability_bookings_before_the_cutoff_without_skattekonto_or_storno(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for number in ("2730", "2731", "7510"):
      await insert_account(session, company, user.id, number)
    period = await insert_period(session, company, user.id, start=date(2025, 9, 1), end=date(2026, 12, 31))

    async def book(account: str, day: date, **kwargs: Any) -> None:
      await insert_entry(session, company, user.id, period, [("7510", 100, 0), (account, 0, 100)], entry_date=day, **kwargs)

    await book("2730", date(2026, 9, 25))
    # None of these may vote for 2731.
    await book("2731", date(2026, 9, 28), source_type="system")
    await book("2731", date(2026, 9, 29), source_type="storno")
    await book("2731", date(2026, 9, 30), status="draft")
    await book("2731", date(2026, 10, 13))
    assert await find_avgifter_liability_account(session, company, "2026-10-12") == "2730"
    assert await find_avgifter_liability_account(session, company, "2026-10-13") == "2731"
    # Read thirteen months back, no further.
    await book("2731", date(2025, 9, 11))
    assert await find_avgifter_liability_account(session, company, "2026-09-24") == "2731"
    assert await find_avgifter_liability_account(session, company, "2027-12-01") is None

  async def test_answers_none_on_a_failed_read_so_the_caller_keeps_its_account(self, session: AsyncSession, company: UUID) -> None:
    await rename_table(session, "journal_entry_lines")
    assert await find_avgifter_liability_account(session, company, "2026-10-12") is None
