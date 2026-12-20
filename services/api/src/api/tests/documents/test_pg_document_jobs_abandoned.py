"""Port of tests/pg/document-jobs-abandoned.pg.test.ts, against api.documents.repository.fail_abandoned_document_jobs.

A worker that died during a document job's last attempt left it 'running' where neither claim takes it over (#115).
fail_abandoned_document_jobs fails exactly those rows and returns them; every other job stays as it is.

Not ported, as an EXECUTE grant with no counterpart: "is closed to members".
"""

from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.documents.repository import fail_abandoned_document_jobs
from api.documents.service import enqueue_document_job
from api.tests.documents.test_pg_document_jobs import insert_document
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def job(session: AsyncSession, s: Seeded, status: str, attempts: int, locked_minutes_ago: int | None) -> UUID:
  """One job on its own document, locked `locked_minutes_ago` before now."""
  document_id = await insert_document(session, s)
  await session.execute(
    text("""
      INSERT INTO document_jobs (company_id, document_id, kind, status, attempts, locked_at, locked_by, last_error)
      VALUES (:c, :d, 'read', :status, :attempts, now() - CAST(:age AS interval),
              CASE WHEN CAST(:age AS interval) IS NULL THEN NULL ELSE 'cron:old' END, 'Bedrock 503')
    """),
    {
      "c": s.company_id,
      "d": document_id,
      "status": status,
      "attempts": attempts,
      "age": timedelta(minutes=locked_minutes_ago) if locked_minutes_ago is not None else None,
    },
  )
  return document_id


async def read(session: AsyncSession, document_id: UUID) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT status, attempts, locked_at, locked_by, last_error FROM document_jobs WHERE document_id = :d"), {"d": document_id}
  )
  return dict(row.mappings().one())


async def sweep(session: AsyncSession) -> list[str]:
  return [r["document_id"] for r in await fail_abandoned_document_jobs(session)]


class TestFailAbandonedDocumentJobs:
  async def test_fails_a_job_left_running_on_its_last_attempt_past_the_takeover_window_and_returns_it(self, session: AsyncSession, s: Seeded) -> None:
    abandoned = await job(session, s, "running", 5, 11)
    assert str(abandoned) in await sweep(session)
    assert await read(session, abandoned) == {
      "status": "failed",
      "attempts": 5,
      "locked_at": None,
      "locked_by": None,
      "last_error": "worker stopped during the last attempt",
    }
    # Settled once: a second sweep does not return it again.
    assert str(abandoned) not in await sweep(session)

  async def test_leaves_every_other_job_as_it_is(self, session: AsyncSession, s: Seeded) -> None:
    untouched = {
      # A live worker on its last attempt: inside the takeover window.
      "running recently": await job(session, s, "running", 5, 2),
      # A dead worker with attempts left: claim_document_jobs takes it over.
      "running with attempts left": await job(session, s, "running", 4, 30),
      "failed at max": await job(session, s, "failed", 5, None),
      "queued": await job(session, s, "queued", 0, None),
      "done": await job(session, s, "done", 5, None),
    }
    before = {name: await read(session, doc) for name, doc in untouched.items()}
    returned = await sweep(session)
    for name, doc in untouched.items():
      assert str(doc) not in returned, name
      assert await read(session, doc) == before[name], name

  async def test_judges_staleness_by_the_time_it_is_given(self, session: AsyncSession, s: Seeded) -> None:
    doc = await job(session, s, "running", 5, 2)
    later = await scalar(session, "SELECT now() + interval '9 minutes'")
    assert str(doc) in [r["document_id"] for r in await fail_abandoned_document_jobs(session, later)]
    assert (await read(session, doc))["status"] == "failed"

  async def test_lets_enqueue_document_job_queue_the_step_again_once_the_job_is_failed(self, session: AsyncSession, s: Seeded) -> None:
    doc = await job(session, s, "running", 5, 11)
    assert await enqueue_document_job(session, s.company_id, doc, "read") is False
    await sweep(session)
    assert await enqueue_document_job(session, s.company_id, doc, "read") is True
    row = await read(session, doc)
    assert (row["status"], row["attempts"]) == ("queued", 0)
