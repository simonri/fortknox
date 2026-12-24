"""Port of src/lib/transactions/__tests__/bulk-ignore.test.ts (11): the selection a staged gnubok_bulk_ignore_transactions
pins, and the commit that re-applies it (api.transactions.bulk_ignore), on real rows.

The filters the TS read off its recorded builder calls are rows here: one row per filter that only that filter keeps out.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db_error import DatabaseError
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row, posted_entry
from api.tests.banking.conftest import insert_cash_account, refuse, replica
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.tenancy.conftest import make_company
from api.transactions.bulk_ignore import BULK_IGNORE_MAX_ROWS, BulkIgnoreSelection, apply_bulk_ignore, find_bulk_ignore_candidates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, cash: UUID, other_cash: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.cash = cash
    self.other_cash = other_cash
    self.ignore = BulkIgnoreSelection(cash_account_id=str(cash), before_date="2026-01-01", ignored=True)
    self.restore = BulkIgnoreSelection(cash_account_id=str(cash), before_date="2026-01-01", ignored=False)

  async def tx(self, tx_date: date = date(2025, 6, 1), **columns: Any) -> str:
    values = {
      "user_id": self.user.id,
      "company_id": self.company,
      "cash_account_id": self.cash,
      "date": tx_date,
      "description": "Kortköp",
      "amount": -100,
      "currency": "SEK",
      **columns,
    }
    return str(await insert_row(self.session, "transactions", **values))

  async def many(self, dates: list[date]) -> list[str]:
    """Rows in one statement."""
    ids = [str(uuid4()) for _ in dates]
    await self.session.execute(
      text(
        "INSERT INTO transactions (id, user_id, company_id, cash_account_id, date, description, amount, currency)"
        + " SELECT i, :u, :c, :cash, d, 'Kortköp', -100, 'SEK' FROM unnest(CAST(:ids AS uuid[]), CAST(:dates AS date[])) AS t(i, d)"
      ),
      {"u": self.user.id, "c": self.company, "cash": self.cash, "ids": ids, "dates": dates},
    )
    return ids

  async def ignored(self, *ids: str) -> list[bool]:
    found = await self.session.execute(text("SELECT id::text, is_ignored FROM transactions WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": list(ids)})
    by_id = {row[0]: row[1] for row in found}
    return [by_id[i] for i in ids]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  cash = await insert_cash_account(session, company)
  other = await insert_cash_account(session, company, ledger_account="1940")
  return World(session, company, user, cash, other)


class TestFindBulkIgnoreCandidates:
  async def test_reads_open_rows_of_the_one_cash_account_strictly_before_the_date_with_no_pointer_and_no_invoice_link(
    self, session: AsyncSession, company: UUID, user: User, world: World
  ) -> None:
    newest = await world.tx(date(2025, 12, 30))
    oldest = await world.tx(date(2024, 3, 2))
    await world.tx(date(2026, 1, 1))
    await world.tx(cash_account_id=world.other_cash)
    await world.tx(is_ignored=True)
    await world.tx(is_business=False)
    await world.tx(journal_entry_id=await posted_entry(session, company, user))
    reversed_entry = await posted_entry(session, company, user)
    await world.tx(journal_entry_id=reversed_entry)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": reversed_entry})
    await world.tx(invoice_id=uuid4())
    await world.tx(supplier_invoice_id=uuid4())
    await world.tx(company_id=await make_company(session, user, active=False))

    assert await find_bulk_ignore_candidates(session, company, world.ignore) == {
      "ids": [oldest, newest],
      "total": 2,
      "first_date": "2024-03-02",
      "last_date": "2025-12-30",
      "split_before": None,
    }

  async def test_a_restore_reads_the_ignored_rows_of_the_account_before_the_date(self, session: AsyncSession, company: UUID, world: World) -> None:
    row = await world.tx(date(2025, 1, 5), is_ignored=True)
    await world.tx(date(2025, 1, 5))
    await world.tx(date(2026, 1, 1), is_ignored=True)
    await world.tx(is_ignored=True, cash_account_id=world.other_cash)

    assert (await find_bulk_ignore_candidates(session, company, world.restore))["ids"] == [row]

  async def test_past_the_cap_keeps_the_oldest_rows_and_names_the_date_of_the_first_row_past_it(
    self, session: AsyncSession, company: UUID, world: World
  ) -> None:
    await world.many([date(2024, 6, 1)] * BULK_IGNORE_MAX_ROWS + [date(2024, 9, 15)] * 12)

    found = await find_bulk_ignore_candidates(session, company, world.ignore)

    assert len(found["ids"]) == BULK_IGNORE_MAX_ROWS
    assert found["total"] == BULK_IGNORE_MAX_ROWS + 12
    assert found["last_date"] == "2024-06-01"
    assert found["split_before"] == "2024-09-15"

  async def test_past_the_cap_within_one_day_no_split_date_to_offer(self, session: AsyncSession, company: UUID, world: World) -> None:
    await world.many([date(2024, 6, 1)] * (BULK_IGNORE_MAX_ROWS + 1))

    found = await find_bulk_ignore_candidates(session, company, world.ignore)

    assert found["total"] == BULK_IGNORE_MAX_ROWS + 1
    assert found["split_before"] is None

  async def test_nothing_matches_an_empty_set(self, session: AsyncSession, company: UUID, world: World) -> None:
    assert await find_bulk_ignore_candidates(session, company, world.ignore) == {
      "ids": [],
      "total": 0,
      "first_date": None,
      "last_date": None,
      "split_before": None,
    }

  async def test_raises_with_the_sqlstate_when_the_read_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    async with failing_statement(session, "open_bank_rows", "db down", "57P01"):
      with pytest.raises(DatabaseError, match="^db down$") as refused:
        await find_bulk_ignore_candidates(session, company, world.ignore)
    assert refused.value.code == "57P01"


class TestApplyBulkIgnore:
  async def test_ignores_only_the_pinned_rows_that_are_still_open_with_the_guards_repeated_on_the_write(
    self, session: AsyncSession, company: UUID, user: User, world: World
  ) -> None:
    first, third, unpinned = await world.tx(), await world.tx(), await world.tx()
    booked = await world.tx(journal_entry_id=await posted_entry(session, company, user))
    moved_past_the_date = await world.tx(date(2026, 1, 1))

    async with statements(session) as sent:
      outcome = await apply_bulk_ignore(session, company, world.ignore, [first, booked, third, moved_past_the_date])

    assert outcome == {"changed": 2, "skipped": 2}
    assert await world.ignored(first, booked, third, moved_past_the_date, unpinned) == [True, False, True, False, False]
    [write] = [s for s in sent if s.startswith("UPDATE transactions")]
    assert "company_id = " in write and "is_ignored = (NOT " in write and "journal_entry_id IS NULL" in write

  async def test_writes_nothing_when_no_pinned_row_still_matches(self, session: AsyncSession, company: UUID, world: World) -> None:
    row = await world.tx(is_ignored=True)
    async with statements(session) as sent:
      assert await apply_bulk_ignore(session, company, world.ignore, [row]) == {"changed": 0, "skipped": 1}
    assert not any(s.startswith("UPDATE") for s in sent)

  async def test_restores_ignored_rows_without_the_pointer_guard(self, session: AsyncSession, company: UUID, world: World) -> None:
    row = await world.tx(is_ignored=True)
    async with statements(session) as sent:
      assert await apply_bulk_ignore(session, company, world.restore, [row]) == {"changed": 1, "skipped": 0}
    assert await world.ignored(row) == [False]
    [write] = [s for s in sent if s.startswith("UPDATE transactions")]
    assert "journal_entry_id" not in write
    assert not any("open_bank_rows" in s for s in sent)

  async def test_works_in_chunks_of_100_ids_and_drops_duplicates(self, session: AsyncSession, company: UUID, world: World) -> None:
    ids = await world.many([date(2025, 6, 1)] * 250)
    async with statements(session) as sent:
      assert await apply_bulk_ignore(session, company, world.ignore, [*ids, ids[0]]) == {"changed": 250, "skipped": 0}
    assert len([s for s in sent if "FROM open_bank_rows" in s]) == 3
    assert len([s for s in sent if s.startswith("UPDATE transactions")]) == 3
    assert all(await world.ignored(*ids))

  async def test_raises_with_the_sqlstate_when_the_write_fails(self, session: AsyncSession, company: UUID, world: World) -> None:
    row = await world.tx()
    async with refuse(session, "transactions", message="locked", errcode="55P03"):
      with pytest.raises(DatabaseError, match="^locked$") as refused:
        await apply_bulk_ignore(session, company, world.ignore, [row])
    assert refused.value.code == "55P03"
    assert await world.ignored(row) == [False]
