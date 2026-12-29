"""Port of tests/pg/sie-job-stall-cap.pg.test.ts (accounted#115): sweep_stalled_sie_import_jobs. record_sie_job_failure counts
a step that throws; a run that yields or loses its lease without moving the job on is counted here, once, with the same
backoff. A run that moved the job on, or ended in a user's Fortsätt, is no stall. At the cap, and at once for an actor who can
no longer write, a job that booked nothing fails and gives its year back, while one with booked verifikat is paused and keeps
it, for Ångra or an administrator's Fortsätt.

Dropped (PLAN 4.1 step 4, no database roles): the EXECUTE grants of the sweep and its progress helper."""

from typing import Any

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie import service as sie
from api.sie.job_rpc import sweep_stalled_sie_import_jobs, yield_sie_import_job
from api.tests.bookkeeping.sie_jobs import SieJob, seed_sie_job
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.import_export.sie_job_kit import admit, lease, manifest_of, request_undo, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CAP = 32
RETRYING = "Importen kom inte vidare vid senaste försöket och försöker igen automatiskt."


async def admitted(session: AsyncSession) -> SieJob:
  job = await seed_sie_job(session)
  await admit(job)
  return job


async def read_job(job: SieJob) -> dict[str, Any]:
  return await row(
    job.session,
    """SELECT i.job_state, i.job_phase, i.status, i.job_attempt, i.consecutive_failures, i.error_message, i.worker_id, i.execution_actor_id, i.claim_mark,
              i.next_attempt_at = 'infinity'::timestamptz AS next_is_infinite,
              CASE WHEN isfinite(i.next_attempt_at) THEN extract(epoch FROM i.next_attempt_at - clock_timestamp())::float END AS seconds_until_next,
              p.import_hold
         FROM sie_imports i JOIN fiscal_periods p ON p.id = i.fiscal_period_id WHERE i.id = :i""",
    i=job.id,
  )


def subset(found: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
  return {key: found[key] for key in expected}


async def expect_job(job: SieJob, **expected: Any) -> None:
  assert subset(await read_job(job), expected) == expected


async def swept(job: SieJob) -> list[dict[str, Any]]:
  return [found for found in await sweep_stalled_sie_import_jobs(job.session) if found["companyId"] == str(job.s.company_id)]


async def expect_swept(job: SieJob, **expected: Any) -> None:
  [found] = await swept(job)
  expected = {"importId": str(job.id), **expected}
  assert subset(found, expected) == expected


async def yielded(job: SieJob) -> None:
  await yield_sie_import_job(*lease(job))


async def stalled_run(job: SieJob) -> None:
  """A claim that ends without moving the job on."""
  await job.claimed()
  await yielded(job)


async def write(job: SieJob, assignment: str, **params: Any) -> None:
  await job.session.execute(text(f"UPDATE sie_imports SET {assignment} WHERE id = :i"), {"i": job.id, **params})


async def make_due(job: SieJob) -> None:
  await job.session.execute(
    text("UPDATE sie_imports SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :i AND isfinite(next_attempt_at)"), {"i": job.id}
  )


async def prepare_one_chunk(job: SieJob) -> None:
  """One voucher chunk prepared and sealed: the job is in its vouchers phase with nothing booked."""
  await job.prepare([[job.voucher(0, "A", 1)]], await manifest_of(job))


async def book_one_voucher(job: SieJob) -> None:
  """The voucher booked: the job is in finalize with a posted verifikat of its batch."""
  await job.claimed()
  await prepare_one_chunk(job)
  await job.commit_chunk(0)
  await yielded(job)
  await expect_job(job, job_phase="finalize", consecutive_failures=0)


class TestStalls:
  async def test_counts_a_yield_without_progress_once_with_the_failure_backoff(self, session: AsyncSession) -> None:
    job = await admitted(session)
    # A job never claimed has no mark: nothing to judge.
    assert await swept(job) == []

    attempt = await job.claimed()
    assert (await read_job(job))["claim_mark"].endswith(f"@{attempt}")
    await yielded(job)

    await expect_swept(job, outcome="retrying", reason="yielded_without_progress", consecutiveFailures=1, holdReleased=False)
    await expect_job(
      job,
      consecutive_failures=1,
      job_state="reconciling",
      job_attempt=attempt + 1,
      worker_id=None,
      error_message=RETRYING,
      next_is_infinite=False,
      import_hold=job.id,
    )
    assert 10 < (await read_job(job))["seconds_until_next"] <= 15

    # Counted once: neither the backoff nor, once due, the old mark brings it back.
    assert await swept(job) == []
    await make_due(job)
    assert await swept(job) == []

    # The next stalled claim spends the next failure, as a thrown step would.
    await stalled_run(job)
    await expect_swept(job, consecutiveFailures=2)
    assert 15 < (await read_job(job))["seconds_until_next"] <= 30

  async def test_is_not_a_stall_when_the_run_moved_the_job_on(self, session: AsyncSession) -> None:
    job = await admitted(session)
    await job.claimed()
    await sie.save_sie_import_chunk(*lease(job), "vouchers", 0, [job.voucher(0, "A", 1)])
    await yielded(job)
    assert await swept(job) == []
    await expect_job(job, consecutive_failures=0)

  async def test_is_not_a_stall_when_the_user_pressed_fortsatt_after_the_run(self, session: AsyncSession) -> None:
    job = await admitted(session)
    await stalled_run(job)
    await sie.resume_sie_import_job(session, job.s.company_id, job.id, job.s.user_id)
    assert await swept(job) == []
    await expect_job(job, consecutive_failures=0)

  async def test_leaves_a_live_lease_alone_and_counts_and_fences_out_a_run_whose_lease_lapsed(self, session: AsyncSession) -> None:
    job = await admitted(session)
    attempt = await job.claimed()
    assert await swept(job) == []

    await write(job, "lease_until = clock_timestamp() - interval '1 second'")
    await expect_swept(job, outcome="retrying", reason="lease_lapsed")
    await expect_job(job, consecutive_failures=1, worker_id=None, job_attempt=attempt + 1)

    # The worker that lost the lease can write nothing more for this run.
    with pytest.raises(RpcError) as stale:
      await yielded(job)
    assert stale.value.code == "55000"

  async def test_at_the_cap_fails_a_job_that_booked_nothing_and_gives_its_year_back(self, session: AsyncSession) -> None:
    # Prepared and sealed, its first voucher chunk not yet committed.
    job = await admitted(session)
    await job.claimed()
    await prepare_one_chunk(job)
    await yielded(job)
    assert await swept(job) == []
    await write(job, "consecutive_failures = :n", n=CAP - 1)

    await stalled_run(job)
    await expect_swept(job, outcome="failed", reason="yielded_without_progress", state="failed", phase="vouchers", consecutiveFailures=CAP, holdReleased=True)
    await expect_job(
      job,
      job_state="failed",
      status="failed",
      consecutive_failures=CAP,
      worker_id=None,
      import_hold=None,
      error_message="Importen kom inte vidare efter upprepade försök och har avbrutits. Inga verifikationer bokfördes. Starta en ny import.",
    )
    assert await job.claim() is None

  async def test_at_the_cap_pauses_a_job_with_booked_verifikat_and_keeps_its_year_until_angra(self, session: AsyncSession) -> None:
    job = await admitted(session)
    await book_one_voucher(job)
    await write(job, "consecutive_failures = :n", n=CAP - 1)

    await stalled_run(job)
    await expect_swept(job, outcome="paused", reason="yielded_without_progress", phase="finalize", holdReleased=False)
    await expect_job(
      job,
      job_state="paused",
      consecutive_failures=CAP,
      next_is_infinite=True,
      import_hold=job.id,
      error_message="Importen kom inte vidare efter upprepade försök och har pausats. Tryck Fortsätt för ett nytt försök eller Ångra import.",
    )
    await make_due(job)
    assert await job.claim() is None
    assert await swept(job) == []

    await request_undo(job)
    claimed = await job.claim()
    assert claimed is not None
    assert (claimed["job_phase"], claimed["job_state"]) == ("undo", "undoing")


class TestAnActorWhoCanNoLongerWrite:
  async def test_fails_a_job_that_booked_nothing_at_once_and_gives_its_year_back(self, session: AsyncSession) -> None:
    job = await admitted(session)
    who = {"c": job.s.company_id, "u": job.s.user_id}
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), who)
    # The claim skips it; the sweep does not let that go unseen.
    assert await job.claim() is None

    await expect_swept(job, outcome="failed", reason="actor_not_member", consecutiveFailures=1, holdReleased=True)
    await expect_job(
      job,
      job_state="failed",
      status="failed",
      import_hold=None,
      error_message="Personen som startade importen har inte längre skrivbehörighet i företaget. Inga verifikationer bokfördes. Starta en ny import.",
    )
    assert await swept(job) == []

  async def test_pauses_a_job_with_booked_verifikat_for_an_administrator_whose_fortsatt_takes_it_over(self, session: AsyncSession) -> None:
    job = await admitted(session)
    admin = await insert_user(session)
    await insert_company_member(session, job.s.company_id, admin, "admin")
    await book_one_voucher(job)
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": job.s.company_id, "u": job.s.user_id})

    await expect_swept(job, outcome="paused", reason="actor_not_member", holdReleased=False)
    await expect_job(
      job,
      job_state="paused",
      next_is_infinite=True,
      import_hold=job.id,
      error_message=(
        "Personen som startade importen har inte längre skrivbehörighet i företaget. En ägare eller administratör kan trycka Fortsätt eller Ångra import."
      ),
    )
    await make_due(job)
    assert await job.claim() is None

    await sie.resume_sie_import_job(session, job.s.company_id, job.id, admin)
    await expect_job(job, execution_actor_id=admin)
    claimed = await job.claim()
    assert claimed is not None
    assert claimed["job_phase"] == "finalize"
    assert await swept(job) == []
