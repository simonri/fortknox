"""syncCurrencyRevaluationReversals and revaluationReversalLines (src/lib/bookkeeping/currency-revaluation.ts at
f55bc8614, accounted#58): the återföring of a balansdag revaluation on the next year's first day, through the real
engine against the migrated database.

The syncCurrencyRevaluationReversals block of src/lib/bookkeeping/__tests__/currency-revaluation-reversal.test.ts
(bookkeeping.delta.10), whose subject is ledger's: posts nothing a second time, resolves no next year when the year
holds no revaluation, stornoes the återföring of a revaluation stornoed since, and the återföring's lines stand on
the opposite side and balance. The file's two-balansdag scenarios run through the payment doors and stay with it.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.currency.revaluation import revaluation_reversal_lines, sync_currency_revaluation_reversals
from api.models.user import User
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REVALUATION = [("1510", 500, 0), ("3960", 0, 500), ("7960", 120, 0), ("2440", 0, 120)]


class Years:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.resolved = 0

  async def setup(self) -> None:
    self.closed = await insert_period(self.session, self.company, self.user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
    self.next = await insert_period(self.session, self.company, self.user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))

  async def next_period(self) -> dict[str, Any]:
    self.resolved += 1
    return {"id": str(self.next), "period_start": "2025-01-01"}

  async def revaluation(self) -> UUID:
    entry_id, _ = await insert_entry(
      self.session,
      self.company,
      self.user.id,
      self.closed,
      REVALUATION,
      entry_date=date(2024, 12, 31),
      source_type="currency_revaluation",
      voucher_number=900,  # clear of the engine's own sequence, which starts at 1 for the storno
      description="Omvärdering utländsk valuta 2024-12-31",
    )
    return entry_id

  async def sync(self) -> dict[str, Any]:
    return dict(await sync_currency_revaluation_reversals(self.session, self.company, self.user.id, self.closed, self.next_period))

  async def reversals(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("""
        SELECT id::text AS id, source_id::text AS source_id, status, entry_date, description FROM journal_entries
        WHERE company_id = :c AND fiscal_period_id = :p AND source_type = 'currency_revaluation'
      """),
      {"c": self.company, "p": self.next},
    )
    return [dict(row) for row in rows.mappings().all()]


@pytest_asyncio.fixture
async def years(session: AsyncSession, company: UUID, user: User) -> Years:
  y = Years(session, company, user)
  await y.setup()
  return y


class TestSyncCurrencyRevaluationReversals:
  async def test_reads_one_query_and_resolves_no_next_year_when_the_year_holds_no_revaluation(self, years: Years) -> None:
    assert await years.sync() == {"posted": [], "stornoed": []}
    assert years.resolved == 0

  async def test_posts_the_atterforing_on_the_next_years_first_day_naming_the_revaluation(self, years: Years, session: AsyncSession) -> None:
    revaluation = await years.revaluation()

    result = await years.sync()

    (entry,) = result["posted"]
    (row,) = await years.reversals()
    assert (row["id"], row["source_id"], row["status"], row["entry_date"]) == (str(entry["id"]), str(revaluation), "posted", date(2025, 1, 1))
    assert row["description"] == "Återföring omvärdering utländsk valuta 2024-12-31"
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY account_number"),
        {"e": row["id"]},
      )
    ).all()
    assert [tuple(line) for line in lines] == [
      ("1510", Decimal(0), Decimal(500)),
      ("2440", Decimal(120), Decimal(0)),
      ("3960", Decimal(500), Decimal(0)),
      ("7960", Decimal(0), Decimal(120)),
    ]

  async def test_posts_nothing_a_second_time(self, years: Years) -> None:
    await years.revaluation()
    assert len((await years.sync())["posted"]) == 1

    assert await years.sync() == {"posted": [], "stornoed": []}
    assert len(await years.reversals()) == 1

  async def test_stornoes_the_atterforing_of_a_revaluation_stornoed_since_and_posts_no_new_one(self, years: Years) -> None:
    revaluation = await years.revaluation()
    (posted,) = (await years.sync())["posted"]
    await engine.reverse_entry(years.session, years.company, years.user.id, str(revaluation))

    result = await years.sync()

    assert result == {"posted": [], "stornoed": [str(posted["id"])]}
    statuses = {row["id"]: row["status"] for row in await years.reversals()}
    assert statuses[str(posted["id"])] == "reversed"


class TestRevaluationReversalLines:
  async def test_every_line_stands_on_the_opposite_side_and_the_verifikat_balances(self) -> None:
    lines = revaluation_reversal_lines(
      [
        {"account_number": "1510", "debit_amount": "1000.004", "credit_amount": None, "line_description": "Omvärdering kundfordringar"},
        {"account_number": "3960", "debit_amount": 0, "credit_amount": 1000, "line_description": None},
      ]
    )
    assert lines == [
      {"account_number": "1510", "debit_amount": Decimal(0), "credit_amount": Decimal(1000), "line_description": "Återföring: Omvärdering kundfordringar"},
      {"account_number": "3960", "debit_amount": Decimal(1000), "credit_amount": Decimal(0), "line_description": "Återföring:"},
    ]
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)
