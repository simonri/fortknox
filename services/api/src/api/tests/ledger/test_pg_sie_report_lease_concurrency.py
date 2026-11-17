"""Port of tests/pg/sie-report-lease-concurrency.pg.test.ts: SIE report read leases coexist with ordinary bookkeeping
(native commits, year-end and storno posting, imported bank-anchor edits, unlinked bank sync), while an import
admission and a report lease exclude each other, and a bank pointer change on a held period is still checked both
ways.

Like the TS (a report client and a writer client, each in a transaction with a 500 ms lock_timeout) the cases run on a
scratch database of this module's own with the seed committed first (api.tests.fixtures.scratch).

needs_stub: acquire_sie_period_read, finish_sie_period_read and start_sie_import_job are import_export's
python_service RPCs (PortStubs in api.sie.service), and commit_journal_entry/next_voucher_number bookkeeping's (the
engine, PortStubs in api.bookkeeping.service), until their owners port them (PLAN 4.10). The TS's service_role switch
around the lease and import calls is gone (no database roles, PLAN 4.1 step 4); they are the trusted server path.
'continues checking both attachment and detachment of a bank pointer' needs none of them and runs now.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.service import commit_journal_entry, next_voucher_number
from api.common.db.postgres import create_async_engine
from api.sie.service import acquire_sie_period_read, finish_sie_period_read, start_sie_import_job
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry, insert_transaction, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "sie_report_lease_concurrency") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_sie_report_lease_concurrency", pool_size=3, pool_recycle=-1)
  try:
    yield eng
  finally:
    await eng.dispose()


async def seeded(engine: AsyncEngine, fn: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    result = await fn(seed)
    await seed.commit()
  return result


@asynccontextmanager
async def sessions(engine: AsyncEngine) -> AsyncIterator[tuple[AsyncSession, AsyncSession]]:
  """The report and the writer, each in a transaction with a 500 ms lock_timeout."""
  async with AsyncSession(engine, expire_on_commit=False) as report, AsyncSession(engine, expire_on_commit=False) as writer:
    try:
      for client in (report, writer):
        await client.execute(text("SET LOCAL lock_timeout = '500ms'"))
      yield report, writer
    finally:
      await report.rollback()
      await writer.rollback()


async def acquire_read(session: AsyncSession, company: Seeded) -> UUID:
  return await acquire_sie_period_read(session, company.company_id, "report_export")


async def start_import(session: AsyncSession, company: Seeded) -> dict[str, Any]:
  return await start_sie_import_job(
    session,
    company.company_id,
    company.user_id,
    company.fiscal_period_id,
    "synthetic.se",
    "d" * 64,
    {"input": {"fiscalYear": {"start": "2026-01-01", "end": "2026-12-31"}}, "file_storage_path": "synthetic.se"},
  )


async def draft(session: AsyncSession, company: Seeded, source_type: str) -> UUID:
  entry_id = await insert_draft_journal_entry(session, company, source_type=source_type, voucher_series="L")
  await session.execute(
    text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, '1930', 100, 0), (:e, '3001', 0, 100)"),
    {"e": entry_id},
  )
  if source_type == "storno":
    original = await insert_posted_journal_entry(session, company, voucher_series="A", voucher_number=1)
    await session.execute(text("UPDATE journal_entries SET reverses_id = :o WHERE id = :e"), {"o": original, "e": entry_id})
  return entry_id


async def sqlstate_of(work: Awaitable[Any]) -> str | None:
  with pytest.raises(DBAPIError) as raised:
    await work
  cause = raised.value.orig.__cause__ if raised.value.orig is not None else None
  return getattr(cause, "sqlstate", None)


class TestSieReportLeasesCoexistWithOrdinaryBookkeeping:
  @pytest.mark.needs_stub("api.sie.service.acquire_sie_period_read")
  @pytest.mark.needs_stub("api.bookkeeping.service.commit_journal_entry")
  async def test_does_not_block_a_native_commit_allocating_its_first_voucher_sequence(self, engine: AsyncEngine) -> None:
    async def seed(session: AsyncSession) -> tuple[Seeded, UUID]:
      company = await seed_company(session)
      return company, await draft(session, company, "manual")

    company, entry = await seeded(engine, seed)
    async with sessions(engine) as (report, writer):
      await acquire_read(report, company)
      assert await commit_journal_entry(writer, company.company_id, entry)

  @pytest.mark.needs_stub("api.sie.service.acquire_sie_period_read")
  @pytest.mark.needs_stub("api.bookkeeping.service.commit_journal_entry")
  @pytest.mark.needs_stub("api.bookkeeping.service.next_voucher_number")
  @pytest.mark.parametrize("report_first", [False, True], ids=lambda v: f"report-first={str(v).lower()}")
  @pytest.mark.parametrize("source_type", ["year_end", "storno"])
  async def test_allows_posting(self, engine: AsyncEngine, source_type: str, report_first: bool) -> None:
    """'allows $sourceType posting with report-first=$reportFirst'."""

    async def seed(session: AsyncSession) -> tuple[Seeded, UUID]:
      company = await seed_company(session)
      entry = await draft(session, company, source_type)
      # Isolate the observer lock from the new sequence's foreign-key lock.
      await next_voucher_number(session, company.company_id, company.fiscal_period_id, "L")
      return company, entry

    company, entry = await seeded(engine, seed)
    async with sessions(engine) as (report, writer):
      if report_first:
        await acquire_read(report, company)
        assert await commit_journal_entry(writer, company.company_id, entry)
      else:
        await commit_journal_entry(writer, company.company_id, entry)
        assert isinstance(await acquire_read(report, company), UUID)

  @pytest.mark.needs_stub("api.sie.service.acquire_sie_period_read")
  @pytest.mark.parametrize("report_first", [False, True], ids=lambda v: f"report-first={str(v).lower()}")
  async def test_allows_an_imported_bank_anchor_edit(self, engine: AsyncEngine, report_first: bool) -> None:
    async def seed(session: AsyncSession) -> tuple[Seeded, UUID]:
      company = await seed_company(session)
      entry = await insert_posted_journal_entry(session, company, source_type="import", voucher_number=1)
      return company, await insert_transaction(session, company.company_id, company.user_id, amount=1000, journal_entry_id=entry)

    company, transaction = await seeded(engine, seed)

    async def edit(client: AsyncSession) -> int:
      result = await client.execute(text("UPDATE transactions SET description = 'Synthetic bank metadata' WHERE id = :id"), {"id": transaction})
      return result.rowcount  # type: ignore[attr-defined]

    async with sessions(engine) as (report, writer):
      if report_first:
        await acquire_read(report, company)
        assert await edit(writer) == 1
      else:
        await edit(writer)
        assert isinstance(await acquire_read(report, company), UUID)

  @pytest.mark.needs_stub("api.sie.service.acquire_sie_period_read")
  @pytest.mark.needs_stub("api.sie.service.start_sie_import_job")
  @pytest.mark.needs_stub("api.sie.service.finish_sie_period_read")
  async def test_keeps_admission_excluded_for_the_entire_committed_report_lease(self, engine: AsyncEngine) -> None:
    company = await seeded(engine, seed_company)
    async with sessions(engine) as (report, writer):
      token = await acquire_read(report, company)
      await report.commit()
      try:
        assert await sqlstate_of(start_import(writer, company)) == "55000"
      finally:
        await finish_sie_period_read(report, company.company_id, token, True)
        await report.commit()

  @pytest.mark.needs_stub("api.sie.service.start_sie_import_job")
  @pytest.mark.needs_stub("api.sie.service.acquire_sie_period_read")
  async def test_keeps_an_uncommitted_import_hold_excluded_from_report_acquisition(self, engine: AsyncEngine) -> None:
    company = await seeded(engine, seed_company)
    async with sessions(engine) as (report, writer):
      await start_import(writer, company)
      assert await sqlstate_of(acquire_read(report, company)) == "55P03"

  @pytest.mark.needs_stub("api.sie.service.start_sie_import_job")
  async def test_allows_unlinked_bank_sync_writes_while_a_period_is_exclusively_held(self, engine: AsyncEngine) -> None:
    company = await seeded(engine, seed_company)
    async with sessions(engine) as (report, writer):
      await start_import(report, company)
      row_id = (
        await writer.execute(
          text(
            "INSERT INTO transactions (company_id, user_id, date, amount, description) VALUES (:c, :u, '2026-06-01', 100, 'Synthetic bank sync') RETURNING id"
          ),
          {"c": company.company_id, "u": company.user_id},
        )
      ).scalar_one()
      updated = await writer.execute(text("UPDATE transactions SET description = 'Updated bank metadata' WHERE id = :id"), {"id": row_id})
      assert updated.rowcount == 1  # type: ignore[attr-defined]
      deleted = await writer.execute(text("DELETE FROM transactions WHERE id = :id"), {"id": row_id})
      assert deleted.rowcount == 1  # type: ignore[attr-defined]

  async def test_continues_checking_both_attachment_and_detachment_of_a_bank_pointer(self, engine: AsyncEngine) -> None:
    async def seed(session: AsyncSession) -> tuple[Seeded, UUID, UUID, UUID]:
      company = await seed_company(session)
      entry = await insert_posted_journal_entry(session, company, source_type="import", voucher_number=1)
      linked = await insert_transaction(session, company.company_id, company.user_id, amount=1000, journal_entry_id=entry)
      unlinked = await insert_transaction(session, company.company_id, company.user_id, amount=1000)
      return company, entry, linked, unlinked

    company, entry, linked, unlinked = await seeded(engine, seed)
    async with sessions(engine) as (report, writer):
      await report.execute(text("SELECT id FROM fiscal_periods WHERE id = :id FOR UPDATE"), {"id": company.fiscal_period_id})
      for transaction, next_entry in ((linked, None), (unlinked, entry)):

        async def change(t: UUID = transaction, e: UUID | None = next_entry) -> None:
          async with writer.begin_nested():
            await writer.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :id"), {"e": e, "id": t})

        assert await sqlstate_of(change()) == "55P03"
