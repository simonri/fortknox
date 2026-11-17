"""Port of tests/pg/sie-observer-concurrency.pg.test.ts: the SIE hold observers (the kept guard_sie_* triggers) and
ordinary bookkeeping running concurrently. Unrelated writes in an unheld period never wait for one another, while an
SIE admission and an ordinary year-end write exclude each other in either lock order.

The point is what a SECOND transaction sees, so like the TS (two pool clients, each in a transaction with a 500 ms
lock_timeout so an unexpected wait fails deterministically) the cases run on a scratch database of this module's own,
with the seed committed first (api.tests.fixtures.scratch).

needs_stub: 'excludes admission and ordinary year-end writes in either lock order' admits an import through
start_sie_import_job, import_export's python_service RPC (a PortStub in api.sie.service until import_export ports it).
The TS's service_role switch around it is gone (no database roles, PLAN 4.1 step 4); the RPC is the trusted server
path.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.sie.service import start_sie_import_job
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "sie_observer_concurrency") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_sie_observer_concurrency", pool_size=3, pool_recycle=-1)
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
async def concurrent_transactions(engine: AsyncEngine) -> AsyncIterator[tuple[AsyncSession, AsyncSession]]:
  async with AsyncSession(engine, expire_on_commit=False) as a, AsyncSession(engine, expire_on_commit=False) as b:
    try:
      # Fail deterministically if an observer unexpectedly waits for another one.
      await a.execute(text("SET LOCAL lock_timeout = '500ms'"))
      await b.execute(text("SET LOCAL lock_timeout = '500ms'"))
      yield a, b
    finally:
      await a.rollback()
      await b.rollback()


async def post_year_end(session: AsyncSession, company: Seeded, number: int) -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_series, voucher_number, source_type, entry_date, description, status)
      VALUES (:id, :c, :u, :p, 'A', :n, 'year_end', '2026-12-31', 'Synthetic year-end entry', 'draft')
    """),
    {"id": entry_id, "c": company.company_id, "u": company.user_id, "p": company.fiscal_period_id, "n": number},
  )
  await session.execute(
    text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, '1930', 100, 0), (:e, '3001', 0, 100)"),
    {"e": entry_id},
  )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return entry_id


async def start_import(session: AsyncSession, company: Seeded) -> dict[str, Any]:
  return await start_sie_import_job(
    session,
    company.company_id,
    company.user_id,
    company.fiscal_period_id,
    "synthetic.se",
    "c" * 64,
    {"input": {"fiscalYear": {"start": "2026-01-01", "end": "2026-12-31"}}, "file_storage_path": "synthetic.se"},
  )


async def sqlstate_of(work: Awaitable[Any]) -> str | None:
  with pytest.raises(DBAPIError) as raised:
    await work
  cause = raised.value.orig.__cause__ if raised.value.orig is not None else None
  return getattr(cause, "sqlstate", None)


async def status(session: AsyncSession, entry_id: UUID) -> str:
  return (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one()


class TestSieHoldObserversAndConcurrentOrdinaryBookkeeping:
  async def test_posts_unrelated_year_end_vouchers_concurrently_in_the_same_unheld_period(self, engine: AsyncEngine) -> None:
    company = await seeded(engine, seed_company)
    async with concurrent_transactions(engine) as (a, b):
      first = await post_year_end(a, company, 11)
      second = await post_year_end(b, company, 12)
      assert await status(a, first) == "posted"
      assert await status(b, second) == "posted"

  async def test_allows_concurrent_line_work_on_separate_imported_drafts_without_an_execution_hold(self, engine: AsyncEngine) -> None:
    async def seed(session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
      company = await seed_company(session)
      first = await insert_draft_journal_entry(session, company, source_type="import", voucher_number=11)
      second = await insert_draft_journal_entry(session, company, source_type="import", voucher_number=12)
      return company, first, second

    _, first, second = await seeded(engine, seed)
    async with concurrent_transactions(engine) as (a, b):
      for client, entry in ((a, first), (b, second)):
        await client.execute(
          text(
            "INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, '1930', 100, 0), (:e, '3001', 0, 100)"
          ),
          {"e": entry},
        )

  async def test_matches_different_imported_vouchers_concurrently_in_the_same_unheld_period(self, engine: AsyncEngine) -> None:
    async def seed(session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
      company = await seed_company(session)
      first = await insert_posted_journal_entry(session, company, source_type="import", voucher_number=11)
      second = await insert_posted_journal_entry(session, company, source_type="import", voucher_number=12)
      return company, first, second

    company, first, second = await seeded(engine, seed)
    async with concurrent_transactions(engine) as (a, b):
      for client, entry in ((a, first), (b, second)):
        await client.execute(
          text("""
            INSERT INTO transactions (company_id, user_id, date, amount, description, journal_entry_id)
            VALUES (:c, :u, :d, 1000, 'Synthetic bank match', :e)
          """),
          {"c": company.company_id, "u": company.user_id, "d": date(2026, 6, 1), "e": entry},
        )

  @pytest.mark.needs_stub("api.sie.service.start_sie_import_job")
  async def test_excludes_admission_and_ordinary_year_end_writes_in_either_lock_order(self, engine: AsyncEngine) -> None:
    company = await seeded(engine, seed_company)
    async with concurrent_transactions(engine) as (a, b):
      await start_import(a, company)
      # The hold is not committed or visible to B; its row lock must protect it.
      assert await sqlstate_of(post_year_end(b, company, 11)) == "55P03"
      held_write = await a.begin_nested()
      assert await sqlstate_of(post_year_end(a, company, 12)) == "55000"
      await held_write.rollback()

    async with concurrent_transactions(engine) as (a, b):
      await post_year_end(b, company, 13)
      assert await sqlstate_of(start_import(a, company)) == "55P03"
      # Own-transaction period updates can upgrade the observation lock.
      await b.execute(text("UPDATE fiscal_periods SET name = 'Reviewed 2026' WHERE id = :id"), {"id": company.fiscal_period_id})
