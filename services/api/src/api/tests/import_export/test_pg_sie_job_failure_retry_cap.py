"""Port of tests/pg/sie-job-failure-retry-cap.pg.test.ts: a job that can never succeed is tried 32 times, with a doubling
wait, then waits for Fortsätt or Ångra (api.sie.job_rpc.record_sie_job_failure)."""

from uuid import uuid4

import pytest
from api.sie import service as sie
from api.sie.job_rpc import record_sie_job_failure
from api.tests.bookkeeping.sie_jobs import SieJob, seed_sie_job
from api.tests.import_export.sie_job_kit import admit, job_row, manifest_of, request_undo, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CAP = 32
REASON = "SIE journal entry IB is unbalanced"


async def admitted(session: AsyncSession) -> SieJob:
  job = await seed_sie_job(session)
  await admit(job)
  return job


async def make_due(job: SieJob) -> None:
  await job.session.execute(
    text("UPDATE sie_imports SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :i AND isfinite(next_attempt_at)"), {"i": job.id}
  )


async def fail(job: SieJob, reason: str = REASON) -> None:
  await record_sie_job_failure(job.session, job.s.company_id, job.id, job.worker, job.attempt, reason)


async def fail_once(job: SieJob, reason: str = REASON) -> None:
  """One automatic retry of the worker: claimed when due, then failed."""
  await make_due(job)
  await job.claimed()
  await fail(job, reason)


async def fail_to_the_cap(job: SieJob) -> None:
  for _ in range(CAP):
    await fail_once(job)
  await make_due(job)
  assert await job.claim() is None


async def state(job: SieJob) -> tuple[int, str, bool]:
  """(failures in a row, state, whether no automatic attempt is left)"""
  found = await row(
    job.session, "SELECT consecutive_failures, job_state, coalesce(next_attempt_at = 'infinity', false) AS stopped FROM sie_imports WHERE id = :i", i=job.id
  )
  return found["consecutive_failures"], found["job_state"], found["stopped"]


async def wait(job: SieJob) -> float:
  return (
    await row(job.session, "SELECT CAST(extract(epoch FROM next_attempt_at - clock_timestamp()) AS float) AS s FROM sie_imports WHERE id = :i", i=job.id)
  )["s"]


async def test_keeps_backing_off_below_the_cap_and_stops_at_the_32nd_failure_in_a_row(session: AsyncSession) -> None:
  job = await admitted(session)
  for failure in range(1, CAP):
    await fail_once(job)
    assert await state(job) == (failure, "paused" if failure >= 3 else "reconciling", False)
    # 15 s doubling per failure, one hour from the ninth.
    expected = min(3600, 15 * 2 ** min(failure - 1, 8))
    assert expected - 5 < await wait(job) <= expected

  last = "SIE journal entry IB is unbalanced (debit 1092065.44, credit 1092065.43)"
  await fail_once(job, last)
  assert await state(job) == (CAP, "paused", True)
  assert (await job_row(job))["error_message"] == last

  # No automatic claim reaches it, neither its own nor the cron's.
  await make_due(job)
  assert await job.claim() is None
  swept = await sie.claim_sie_import_job(session, uuid4())
  assert swept is None or swept["id"] != job.id
  assert await state(job) == (CAP, "paused", True)


async def test_fortsatt_makes_a_stopped_job_claimable_for_one_attempt_when_it_fails_the_same_way(session: AsyncSession) -> None:
  job = await admitted(session)
  await fail_to_the_cap(job)
  resumed = await sie.resume_sie_import_job(session, job.s.company_id, job.id, job.s.user_id)
  assert resumed["next_attempt_at"] is None
  await job.claimed()
  await fail(job)
  assert await state(job) == (CAP + 1, "paused", True)
  await make_due(job)
  assert await job.claim() is None


async def test_angra_also_makes_a_stopped_job_claimable(session: AsyncSession) -> None:
  job = await admitted(session)
  await fail_to_the_cap(job)
  await request_undo(job)
  claimed = await job.claim()
  assert claimed is not None
  assert (claimed["id"], claimed["job_phase"], claimed["job_state"]) == (job.id, "undo", "undoing")


async def test_a_committed_chunk_restores_the_full_retry_budget(session: AsyncSession) -> None:
  job = await admitted(session)
  await job.claimed()
  await job.prepare([[job.voucher(0, "A", 1)]], await manifest_of(job))
  await fail(job)
  for _ in range(2, CAP):
    await fail_once(job)
  assert (await state(job))[0] == CAP - 1

  await make_due(job)
  await job.claimed()
  await job.commit_chunk(0)
  assert (await state(job))[0] == 0
  await fail(job)
  assert await state(job) == (1, "reconciling", False)
  assert await wait(job) <= 15
