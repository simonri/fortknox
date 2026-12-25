"""Port of tests/pg/tax-account-source-type.pg.test.ts (migration 20261109170200, #172): skattekonto bookings carry
source_type 'tax_account'; entries booked before keep 'system'. The CHECK accepts the new type, and
journal_entries_system_source_live_unique spans both: one live (draft or posted) verifikat per skattekonto row, whichever
of the two types it was booked as. The single-type cases are in test_pg_skattekonto_booking_invariants.py.

The race runs on two raw connections to a scratch database of this module's own.
"""

import asyncio
from collections.abc import Iterator
from datetime import date
from typing import Literal
from uuid import UUID, uuid4

import asyncpg
import pytest
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, refused, seed_company
from api.tests.fixtures.scratch import asyncpg_dsn, scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

INDEX = "journal_entries_system_source_live_unique"
SKATTEKONTO_LINES = (Line("2510", debit_amount=1000), Line("1630", credit_amount=1000))

type SourceType = Literal["system", "tax_account"]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "tax_account_source") as url:
    yield url


async def draft(session: AsyncSession, seeded: Seeded, source_type: SourceType, source_id: UUID | None) -> UUID:
  return await insert_draft_journal_entry(
    session,
    seeded,
    entry_date=date(2026, 6, 15),
    description="Skattekonto: Debiterad preliminärskatt",
    source_type=source_type,
    source_id=source_id,
  )


async def posted(session: AsyncSession, seeded: Seeded, source_type: SourceType, source_id: UUID, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=voucher_number,
    lines=SKATTEKONTO_LINES,
    entry_date=date(2026, 6, 15),
    description="Skattekonto: Debiterad preliminärskatt",
    source_type=source_type,
    source_id=source_id,
  )


class TestTaxAccountJournalSource:
  async def test_accepts_tax_account_and_keeps_one_live_verifikat_per_skattekonto_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id = uuid4()
    assert await draft(session, seeded, "tax_account", row_id)
    async with refused(session, INDEX):
      await draft(session, seeded, "tax_account", row_id)

  async def test_refuses_a_tax_account_verifikat_for_a_row_whose_live_system_verifikat_was_booked_before_the_move(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id = uuid4()
    await posted(session, seeded, "system", row_id, 41)
    async with refused(session, INDEX):
      await draft(session, seeded, "tax_account", row_id)

  async def test_refuses_a_system_verifikat_for_a_row_that_already_has_a_live_tax_account_one(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id = uuid4()
    await posted(session, seeded, "tax_account", row_id, 42)
    async with refused(session, INDEX):
      await draft(session, seeded, "system", row_id)

  async def test_lets_exactly_one_of_two_concurrent_drafts_of_different_types_win_for_the_same_row(self, scratch_url: str) -> None:
    engine = create_async_engine(scratch_url)
    try:
      async with AsyncSession(engine) as seeding, seeding.begin():
        seeded = await seed_company(seeding)
    finally:
      await engine.dispose()

    insert = """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                             description, source_type, source_id, status)
                VALUES ($1, $2, $3, 0, 'A', '2026-06-15', 'Skattekonto: Debiterad preliminärskatt', $4, $5, 'draft')"""
    args = (seeded.user_id, seeded.company_id, seeded.fiscal_period_id)
    row_id = uuid4()
    first, second = await asyncpg.connect(asyncpg_dsn(scratch_url)), await asyncpg.connect(asyncpg_dsn(scratch_url))
    try:
      winner = first.transaction()
      await winner.start()
      await first.execute(insert, *args, "system", row_id)
      racing = asyncio.create_task(second.execute(insert, *args, "tax_account", row_id))
      done, _ = await asyncio.wait({racing}, timeout=0.5)
      assert not done, "the second draft must wait for the first transaction"
      await winner.commit()
      with pytest.raises(asyncpg.UniqueViolationError) as raised:
        await asyncio.wait_for(racing, timeout=10)
      assert raised.value.constraint_name == INDEX
      assert await first.fetchval("SELECT count(*) FROM journal_entries WHERE source_id = $1", row_id) == 1
    finally:
      await first.close()
      await second.close()

  async def test_books_the_row_again_as_tax_account_after_a_storno_of_its_system_verifikat(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id = uuid4()
    original = await posted(session, seeded, "system", row_id, 43)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": original})
    assert await draft(session, seeded, "tax_account", row_id)

  async def test_leaves_null_source_id_and_other_companies_outside_the_predicate(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    shared = uuid4()
    await draft(session, a, "tax_account", shared)
    assert await draft(session, b, "tax_account", shared)

    await draft(session, a, "tax_account", None)
    assert await draft(session, a, "system", None)
