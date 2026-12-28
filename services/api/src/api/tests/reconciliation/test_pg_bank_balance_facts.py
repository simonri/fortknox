"""Port of tests/pg/bank-balance-facts.pg.test.ts (20261026235930_bank_balance_facts): get_bank_balance_facts sums a
cash account's rows through a day, leaves ignored rows out of the sum and counts them apart, counts the rows without a
verifikat (not ignored, not private, anchored nowhere), scopes rows as get_bank_reconciliation_facts does, and tells a
signed-in user outside the company nothing; check_bank_balance over the real books, trial balance included, splits the
bank's difference from the balance sheet into its parts to the öre.

The function is api.reconciliation.bank_balance_check.get_bank_balance_facts, called as the company's signed-in owner.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.reconciliation.bank_balance_check import check_bank_balance, get_bank_balance_facts
from api.tests.banking.pg_world import subset
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.fixtures.nested_plans import main_tree_scans, statement_plans
from api.tests.fixtures.pg import Seeded, as_user, insert_user, seed_company
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, fiscal_year, junction, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Books:
  """A company with a 2025 and a 2026, its bank account on 1930, and an owner who reads it."""

  def __init__(self, session: AsyncSession, seeded: Seeded, year_2025: UUID, cash: UUID) -> None:
    self.session, self.seeded, self.cash = session, seeded, cash
    self.periods = {2025: year_2025, 2026: seeded.fiscal_period_id}
    self.numbers = 0

  async def verifikat(self, on: str, *lines: L) -> UUID:
    self.numbers += 1
    day = date.fromisoformat(on)
    return await entry(self.session, self.seeded, self.numbers, lines, on=day, fiscal_period_id=self.periods[day.year])

  async def on_bank(self, on: str, amount: int) -> UUID:
    """A verifikat that moves 1930 by `amount` (+ in, - out) against 3001."""
    return await self.verifikat(on, *bank_lines(amount, other="3001"))

  async def row(self, on: str, amount: int, **options: Any) -> UUID:
    return await transaction(self.session, self.seeded, amount, date.fromisoformat(on), **{"cash_account_id": self.cash, **options})

  async def facts(self, through: str, *, include_unassigned: bool = True, reader: UUID | None = None) -> dict[str, Any]:
    async with as_user(self.session, reader or self.seeded.user_id):
      return dict(await get_bank_balance_facts(self.session, self.seeded.company_id, str(self.cash), include_unassigned, "SEK", through))


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  seeded = await seed_company(session)
  year = await fiscal_year(session, seeded, 2025)
  return Books(session, seeded, year, await cash_account(session, seeded.company_id, "1930", is_primary=True))


@pytest_asyncio.fixture
async def bank(session: AsyncSession, books: Books) -> Books:
  await books.row("2026-03-01", 1000)
  await books.row("2026-03-05", -200, journal_entry_id=await books.on_bank("2026-03-05", -200))
  await books.row("2026-03-07", 50, is_ignored=True)
  # Booked through the 1:N door: anchored, though journal_entry_id stays NULL.
  linked = await books.row("2026-03-08", -30)
  await junction(session, books.seeded, linked, await books.on_bank("2026-03-08", -30), -30)
  # Marked private: nothing to book in this company.
  private = await books.row("2026-03-09", 80)
  await session.execute(text("UPDATE transactions SET is_business = false WHERE id = :id"), {"id": private})
  await books.row("2026-04-01", 500)
  # No cash account: the primary account's row.
  await books.row("2026-03-10", 70, cash_account_id=None)
  # Another bank account, another currency: never this account's.
  await books.row("2026-03-02", 999, cash_account_id=await cash_account(session, books.seeded.company_id, "1931"))
  await books.row("2026-03-03", 5, currency="EUR")
  return books


class TestGetBankBalanceFacts:
  async def test_reads_the_open_rows_once_not_once_per_bank_row(self, session: AsyncSession, bank: Books) -> None:
    # Joined to open_bank_rows, the function's generic plan was a nested loop that ran the whole view again for every
    # bank row (seen 2026-11-12: 1 071 rows took 1.5 s, 4 657 rows timed out). The rows being summed must be scanned
    # on their own, with no join above them.
    await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    plans = await statement_plans(session, lambda: bank.facts("2026-12-31"))
    own = [p for p in plans if "open_rows AS MATERIALIZED" in p["query"]]
    assert len(own) == 1
    scans = main_tree_scans(own[0]["plan"], "transactions")
    assert scans
    assert [s for s in scans if s["under_join"]] == []

  async def test_sums_the_rows_through_the_day_ignored_rows_apart_and_counts_the_ones_without_a_verifikat(self, bank: Books) -> None:
    assert await bank.facts("2026-03-31") == {
      "history_start": "2026-03-01",
      "rows_count": 5,
      "rows_total": 920,
      "unbooked_count": 2,
      "unbooked_total": 1070,
      "ignored_count": 1,
      "ignored_total": 50,
    }
    assert subset(await bank.facts("2026-04-30"), {"rows_total": 1420, "unbooked_count": 3, "unbooked_total": 1570})
    assert await bank.facts("2026-02-28") == {
      "history_start": None,
      "rows_count": 0,
      "rows_total": 0,
      "unbooked_count": 0,
      "unbooked_total": 0,
      "ignored_count": 0,
      "ignored_total": 0,
    }

  async def test_claims_the_rows_without_a_cash_account_only_for_the_primary_account(self, bank: Books) -> None:
    facts = await bank.facts("2026-03-31", include_unassigned=False)
    assert subset(facts, {"rows_count": 4, "rows_total": 850, "unbooked_count": 1, "unbooked_total": 1000})

  async def test_tells_a_signed_in_user_outside_the_company_nothing(self, session: AsyncSession, bank: Books) -> None:
    facts = await bank.facts("2026-03-31", reader=await insert_user(session))
    assert subset(facts, {"history_start": None, "rows_count": 0, "rows_total": 0})


class TestCheckBankBalanceOverTheRealBooks:
  async def test_splits_the_difference_from_the_balance_sheet_into_its_parts_to_the_ore(
    self, session: AsyncSession, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    use_accounted_opening_sql(monkeypatch)
    # The books carry 5 000 into 2026: the derived opening balance.
    await books.verifikat("2025-12-15", *bank_lines(5000, other="2081"))
    # The bank's rows: a booked deposit, an unbooked payment, and a real deposit the user ignored.
    await books.row("2026-02-01", 3000, journal_entry_id=await books.on_bank("2026-02-01", 3000))
    await books.row("2026-02-10", -500)
    await books.row("2026-02-15", 800, is_ignored=True)
    # A verifikat on 1930 with no bank row behind it.
    await books.on_bank("2026-03-01", 200)
    await session.execute(text("UPDATE cash_accounts SET balance = 9000, balance_updated_at = '2026-03-31T10:00:00Z' WHERE id = :id"), {"id": books.cash})
    account = (
      (
        await session.execute(
          text("""
            SELECT id::text AS id, ledger_account, currency, is_primary, balance, to_jsonb(balance_updated_at) #>> '{}' AS balance_updated_at
              FROM cash_accounts WHERE id = :id
          """),
          {"id": books.cash},
        )
      )
      .mappings()
      .one()
    )

    async with as_user(session, books.seeded.user_id):
      result = await check_bank_balance(session, books.seeded.company_id, account)

    assert result["refusal"] is None
    assert subset(
      result["check"],
      {
        "as_of": "2026-03-31",
        "bank_balance": 9000,
        # 5 000 carried in + 3 000 + 200.
        "booked_balance": 8200,
        "difference": 800,
        "unbooked": {"count": 1, "total": -500},
        # The bank held 9 000 - 2 500 = 6 500 before its first row (the ignored 800 counts there), the books 5 000 on
        # the day before.
        "before_history": {"history_start": "2026-02-01", "bank_balance": 6500, "booked_balance": 5000, "difference": 1500},
        "ignored": {"count": 1, "total": 800},
        # The 200 on 1930 that no bank row carries.
        "rest": -200,
      },
    )
