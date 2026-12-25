"""Port of tests/pg/skattekonto-booking-invariants.pg.test.ts (#1302): journal_entries_system_source_live_unique, one
live (draft or posted) source_type 'system' or 'tax_account' entry per (company_id, source_id).

The skattekonto Bokför path writes source_id = the skattekonto row id, so the index is what stops two concurrent Bokför
clicks from producing two verifikat for one Skatteverket event. The skattekonto side carries no unique index on
purpose: Koppla links several rows to one existing summary verifikat (N:1).

The race needs two transactions that really overlap and commit, so it runs on two raw connections to a scratch database
of this module's own; the other cases run in the test's session.
"""

import asyncio
from collections.abc import Iterator
from datetime import date
from uuid import UUID, uuid4

import asyncpg
import pytest
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, refused, scalar, seed_company
from api.tests.fixtures.scratch import asyncpg_dsn, scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

INDEX = "journal_entries_system_source_live_unique"
SKATTEKONTO_LINES = (Line("2510", debit_amount=1000), Line("1630", credit_amount=1000))


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "skattekonto_booking") as url:
    yield url


async def insert_skattekonto_row(session: AsyncSession, company_id: UUID, journal_entry_id: UUID | None = None) -> UUID:
  """A settled Skatteverket event as the sync writes it. journal_entry_id is the single link pointer both Bokför and
  Koppla write."""
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions
        (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
      VALUES (:id, :c, :key, '2026-06-15', 'Debiterad preliminärskatt', -1000, 'booked', :je)
    """),
    {"id": row_id, "c": company_id, "key": f"pg-real-{row_id}", "je": journal_entry_id},
  )
  return row_id


async def system_draft(session: AsyncSession, seeded: Seeded, source_id: UUID | None, source_type: str = "system") -> UUID:
  """The header the booking path creates for a skattekonto row."""
  return await insert_draft_journal_entry(
    session,
    seeded,
    entry_date=date(2026, 6, 15),
    description="Skattekonto: Debiterad preliminärskatt",
    source_type=source_type,
    source_id=source_id,
  )


async def system_posted(session: AsyncSession, seeded: Seeded, source_id: UUID, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=voucher_number,
    lines=SKATTEKONTO_LINES,
    entry_date=date(2026, 6, 15),
    description="Skattekonto: Debiterad preliminärskatt",
    source_type="system",
    source_id=source_id,
  )


async def set_status(session: AsyncSession, entry_id: UUID, status: str) -> None:
  await session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": entry_id})


class TestSkattekontoBookingInvariants:
  async def test_refuses_the_second_of_two_concurrent_bokfor_drafts_for_the_same_skattekonto_row(self, scratch_url: str) -> None:
    engine = create_async_engine(scratch_url)
    try:
      async with AsyncSession(engine) as seeding, seeding.begin():
        seeded = await seed_company(seeding)
        row_id = await insert_skattekonto_row(seeding, seeded.company_id)
    finally:
      await engine.dispose()

    insert = """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date,
                                             description, source_type, source_id, status)
                VALUES ($1, $2, $3, 0, 'A', '2026-06-15', 'Skattekonto: Debiterad preliminärskatt', 'system', $4, 'draft')"""
    args = (seeded.user_id, seeded.company_id, seeded.fiscal_period_id, row_id)
    first, second = await asyncpg.connect(asyncpg_dsn(scratch_url)), await asyncpg.connect(asyncpg_dsn(scratch_url))
    try:
      winner = first.transaction()
      await winner.start()
      await first.execute(insert, *args)
      racing = asyncio.create_task(second.execute(insert, *args))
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

  async def test_refuses_a_new_draft_while_a_posted_verifikat_for_the_row_is_live(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    row_id = await insert_skattekonto_row(session, seeded.company_id)
    await system_posted(session, seeded, row_id, 11)
    async with refused(session, INDEX):
      await system_draft(session, seeded, row_id)

  async def test_lets_a_row_be_booked_again_after_a_storno_of_its_verifikat_or_a_cancelled_draft(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)

    reversed_row = await insert_skattekonto_row(session, seeded.company_id)
    original = await system_posted(session, seeded, reversed_row, 21)
    await set_status(session, original, "reversed")
    assert await system_draft(session, seeded, reversed_row)

    cancelled_row = await insert_skattekonto_row(session, seeded.company_id)
    draft = await system_draft(session, seeded, cancelled_row)
    await set_status(session, draft, "cancelled")
    assert await system_draft(session, seeded, cancelled_row)

  async def test_does_not_collide_across_companies(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    shared = uuid4()
    assert await system_draft(session, a, shared)
    assert await system_draft(session, b, shared)

  async def test_lets_several_skattekonto_rows_link_to_one_existing_imported_or_manual_verifikat(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for source_type, voucher_number in (("import", 31), ("manual", 32)):
      # One monthly 1630 summary voucher covering two Skatteverket events.
      summary = await insert_posted_journal_entry(
        session,
        seeded,
        voucher_number=voucher_number,
        lines=(Line("2510", debit_amount=2000), Line("1630", credit_amount=2000)),
        entry_date=date(2026, 6, 30),
        description="Skattekonto juni",
        source_type=source_type,
      )
      await insert_skattekonto_row(session, seeded.company_id, summary)
      await insert_skattekonto_row(session, seeded.company_id, summary)
      assert await scalar(session, "SELECT count(*) FROM skattekonto_transactions WHERE journal_entry_id = :je", je=summary) == 2

  async def test_leaves_other_source_types_and_null_source_id_outside_the_predicate(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    shared = uuid4()
    await system_draft(session, seeded, shared)
    assert await system_draft(session, seeded, shared, source_type="manual")

    # Asset disposal writes source_type 'system' with no source_id: several live ones coexist.
    await system_draft(session, seeded, None)
    assert await system_draft(session, seeded, None)

  async def test_is_the_named_partial_unique_index(self, session: AsyncSession) -> None:
    definitions = (
      (
        await session.execute(
          text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'journal_entries' AND indexname = :name"), {"name": INDEX}
        )
      )
      .scalars()
      .all()
    )
    assert len(definitions) == 1
    assert "UNIQUE INDEX" in definitions[0]
    assert "(company_id, source_id)" in definitions[0]
    # source_type IN ('system', 'tax_account') since 20261109170200.
    assert "source_type = ANY (ARRAY['system'::text, 'tax_account'::text])" in definitions[0]
    assert "status = ANY" in definitions[0]
