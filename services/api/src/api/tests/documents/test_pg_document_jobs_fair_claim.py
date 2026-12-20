"""Port of tests/pg/document-jobs-fair-claim.pg.test.ts, against api.documents.repository.claim_document_jobs.

The claim serves companies, not the oldest job across all of them (crm#2166). It took the job with the oldest
run_after, so one company that queued thousands of jobs at once (a migration import queues a read job per document) held
every other company's documents behind all of them: 35 hours at the worst in production (2026-11-22). Now each claim
draws a company among those with a due job and takes that company's longest-due job.

Every job here is due in 1999 and every claim is made as of the end of 1999. The case with another worker's open claim
needs rows two connections see, so it commits them in a database of its own.
"""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.documents.repository import claim_document_jobs
from api.tests.documents.test_pg_document_jobs import insert_document
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

AS_OF = datetime(1999, 12, 31, tzinfo=UTC)


@pytest_asyncio.fixture(autouse=True)
async def _no_leftovers(session: AsyncSession) -> None:
  """The claim spans every company by design: each test sees only its own jobs."""
  await session.execute(text("DELETE FROM document_jobs WHERE run_after < '2000-01-01'"))


async def company_with_jobs(session: AsyncSession, run_afters: list[datetime]) -> list[str]:
  """A company with one queued read job per run_after, each on its own document; the documents in that order."""
  s = await seed_company(session)
  documents: list[str] = []
  for run_after in run_afters:
    document_id = await insert_document(session, s)
    await session.execute(
      text("INSERT INTO document_jobs (company_id, document_id, kind, run_after) VALUES (:c, :d, 'read', :at)"),
      {"c": s.company_id, "d": document_id, "at": run_after},
    )
    documents.append(str(document_id))
  return documents


def hourly(start: datetime, count: int) -> list[datetime]:
  """`count` run_after times an hour apart, from `start`."""
  return [start + timedelta(hours=i) for i in range(count)]


async def claim(session: AsyncSession, batch_size: int) -> list[dict[str, Any]]:
  return await claim_document_jobs(session, batch_size, "worker", AS_OF)


async def claimed_documents(session: AsyncSession, batch_size: int) -> list[str]:
  return [job["document_id"] for job in await claim(session, batch_size)]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "fair_claim") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(scratch_url, pool_size=2)
  try:
    yield engine
  finally:
    await engine.dispose()


class TestClaimDocumentJobsACompanyDrawnPerJob:
  async def test_takes_one_job_from_each_company_before_a_second_from_any_however_many_one_company_has_queued(self, session: AsyncSession) -> None:
    bulk = await company_with_jobs(session, hourly(datetime(1999, 1, 1, tzinfo=UTC), 40))
    [other] = await company_with_jobs(session, [datetime(1999, 6, 1, tzinfo=UTC)])

    # The old claim took the bulk company's two oldest; the other company's document waited behind all 40.
    first = await claim(session, 2)
    assert sorted(job["document_id"] for job in first) == sorted([bulk[0], other])
    assert [job["attempts"] for job in first] == [1, 1]

    # The other company has nothing left: the bulk company's next jobs, in its own order.
    assert await claimed_documents(session, 2) == bulk[1:3]

  async def test_reaches_a_company_with_one_job_within_a_few_single_claims_while_another_has_30_older_ones_queued(self, session: AsyncSession) -> None:
    bulk = await company_with_jobs(session, hourly(datetime(1999, 2, 1, tzinfo=UTC), 30))
    [other] = await company_with_jobs(session, [datetime(1999, 7, 1, tzinfo=UTC)])

    # One job a claim, as the worker claims. Each claim draws one of the two companies at even odds, so the chance
    # that 20 claims all go to the bulk company is 2^-20, about one in a million. The old claim gave the other
    # company's job the 31st claim.
    claimed: list[str] = []
    while len(claimed) < 20 and other not in claimed:
      claimed += await claimed_documents(session, 1)
    assert other in claimed
    # The bulk company's jobs came longest-due first all the same.
    bulk_claimed = [doc for doc in claimed if doc != other]
    assert bulk_claimed == bulk[: len(bulk_claimed)]

  async def test_passes_over_a_job_another_worker_is_claiming_for_the_same_companys_next_one_instead_of_coming_back_empty(
    self, scratch_engine: AsyncEngine
  ) -> None:
    async with AsyncSession(scratch_engine) as seed:
      only = await company_with_jobs(seed, hourly(datetime(1999, 3, 1, tzinfo=UTC), 4))
      await seed.commit()
    async with AsyncSession(scratch_engine) as other, AsyncSession(scratch_engine) as worker:
      # Another worker's claim holds the two oldest rows until it commits.
      await other.execute(text("SELECT id FROM document_jobs WHERE document_id = ANY(:ids) FOR UPDATE"), {"ids": [UUID(d) for d in only[:2]]})
      # An empty answer ends the worker's run (api.documents.job_queue), as if nothing were due.
      assert await claimed_documents(worker, 1) == [only[2]]
      await worker.rollback()
      await other.rollback()

  async def test_claims_nothing_that_is_not_due_a_wait_still_ahead_a_job_that_gave_up_a_job_a_live_worker_holds(self, session: AsyncSession) -> None:
    s: Seeded = await seed_company(session)

    async def job(status: str, attempts: int, run_after: datetime, locked_at: datetime | None) -> str:
      document_id = await insert_document(session, s)
      await session.execute(
        text("""
          INSERT INTO document_jobs (company_id, document_id, kind, status, attempts, run_after, locked_at)
          VALUES (:c, :d, 'read', :status, :attempts, :at, :locked)
        """),
        {"c": s.company_id, "d": document_id, "status": status, "attempts": attempts, "at": run_after, "locked": locked_at},
      )
      return str(document_id)

    april = datetime(1999, 4, 1, tzinfo=UTC)
    await job("failed", 1, datetime(1999, 12, 31, 1, tzinfo=UTC), None)
    await job("failed", 5, april, None)
    await job("running", 1, april, datetime(1999, 12, 30, 23, 55, tzinfo=UTC))
    await job("done", 1, april, None)
    assert await claim(session, 500) == []

    # A worker that died mid-job, locked more than ten minutes before the claim: taken over, its attempt counted.
    abandoned = await job("running", 2, april, datetime(1999, 12, 30, 23, 45, tzinfo=UTC))
    assert [(j["document_id"], j["attempts"]) for j in await claim(session, 500)] == [(abandoned, 3)]
