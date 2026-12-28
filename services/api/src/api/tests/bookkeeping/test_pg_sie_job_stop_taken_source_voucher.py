"""Port of tests/pg/sie-job-stop-taken-source-voucher.pg.test.ts (20261122224500_sie_job_stop_on_taken_source_voucher).

A voucher chunk with a voucher whose source series and number a posted imported verifikat of the same fiscal year
already holds is refused by journal_import_source_owned_idx, and refused again on every try: nothing a retry changes.
These tests pin that the refusal is the same on every try, and stop_sie_import_job: a job that booked nothing fails at
once and gives its year back; a job with booked verifikat is paused with no automatic attempt and keeps its year for
Ångra; only the worker holding the lease may stop it.

needs_stub: the job protocol is import_export's (python_service RPCs, PortStubs in api.sie.service); wave 7 runs it.

Dropped: "runs for the service role only" (a Python function has no EXECUTE grants, PLAN 4.1 step 4).
"""

import re
from collections.abc import Awaitable
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_detail
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import FISCAL_YEAR, SieJob, job_manifest, seed_sie_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.sie.service.start_sie_import_job")]

MANIFEST = job_manifest()
REASON = (
  "Verifikation A1 har samma serie och nummer som en annan verifikation i räkenskapsåret, i filen eller redan bokförd. "
  + "Två verifikationer kan inte ha samma serie och nummer i ett räkenskapsår, så importen har stoppats."
)
TAKEN = 'duplicate key value violates unique constraint "journal_import_source_owned_idx"'


@pytest_asyncio.fixture
async def job(session: AsyncSession) -> SieJob:
  job = await seed_sie_job(session)
  await job.start("f" * 64, MANIFEST)
  return job


async def read_job(job: SieJob) -> dict[str, Any]:
  row = await job.session.execute(
    text("""
      SELECT i.job_state, i.job_phase, i.status, i.job_attempt, i.consecutive_failures, i.error_message, i.worker_id,
             i.next_attempt_at IS NULL AS next_is_null,
             i.next_attempt_at = 'infinity'::timestamptz AS next_is_infinite,
             p.import_hold,
             (SELECT count(*) FROM journal_entries e WHERE e.import_batch_id = i.id) AS booked
        FROM sie_imports i JOIN fiscal_periods p ON p.id = i.fiscal_period_id WHERE i.id = :id
    """),
    {"id": job.id},
  )
  return dict(row.mappings().one())


def assert_contains(actual: dict[str, Any], expected: dict[str, Any]) -> None:
  assert {key: actual[key] for key in expected} == expected


async def refusal(session: AsyncSession, work: Awaitable[Any]) -> RpcError:
  """The rejection of one call, with the transaction left usable."""
  with pytest.raises(RpcError) as raised:
    async with session.begin_nested():
      await work
  return raised.value


async def make_due(job: SieJob) -> None:
  await job.session.execute(
    text("UPDATE sie_imports SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :id AND isfinite(next_attempt_at)"),
    {"id": job.id},
  )


async def stop(job: SieJob, *, attempt: int | None = None, worker: UUID | None = None, reason: str = REASON) -> str:
  return await sie.stop_sie_import_job(job.session, job.s.company_id, job.id, worker or job.worker, job.attempt if attempt is None else attempt, reason)


class TestAppendFromAnotherSourceProgramWithAVoucherTheYearAlreadyHolds:
  async def test_is_refused_by_the_index_on_every_try_and_the_stop_fails_the_append_and_leaves_the_years_import_as_it_was(
    self, session: AsyncSession, job: SieJob
  ) -> None:
    # The year's import, from one program, books A1 and A2 and completes.
    base = job.id
    await job.claimed()
    await job.prepare([[job.voucher(0, "A", 1), job.voucher(1, "A", 2)]], MANIFEST)
    await job.commit_chunk(0)
    await sie.complete_sie_import_job(
      session, job.s.company_id, base, job.worker, job.attempt, {"success": True, "warnings": []}, {"sourceSystem": "Program A"}
    )

    # An append from another program carries A2 as well: its own check only compares with batches of its program, so
    # the index refuses the insert.
    append = {
      "input": {"filename": "append.se", "options": {"onExistingPeriod": "append"}, "mappings": [], "fiscalYear": FISCAL_YEAR},
      "file_storage_path": "append.se",
      "source_program": "Program B",
    }
    started = await sie.start_sie_append_job(session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "append.se", "a" * 64, append, base)
    job.id = started["id"]
    await job.claimed()
    await job.prepare([[job.voucher(5, "A", 2)]], append)
    for _ in range(2):
      refused = await refusal(session, job.commit_chunk(0))
      assert (refused.code, refused.message) == ("23505", TAKEN)
      assert re.search(r", A, 2\) already exists\.$", pg_error_detail(refused) or "")

    assert await stop(job) == "failed"
    assert_contains(await read_job(job), {"job_state": "failed", "import_hold": None, "booked": 0})
    row = await session.execute(
      text("""
        SELECT job_state, (SELECT count(*) FROM journal_entries e WHERE e.import_batch_id = i.id AND e.status = 'posted') AS posted
          FROM sie_imports i WHERE id = :id
      """),
      {"id": base},
    )
    assert tuple(row.one()) == ("completed", 2)


class TestAVoucherWhoseSourceSeriesAndNumberTheYearAlreadyHolds:
  async def test_is_refused_by_journal_import_source_owned_idx_on_every_try_no_retry_can_pass_it(self, session: AsyncSession, job: SieJob) -> None:
    await job.claimed()
    # Two vouchers of the chunk share source series A and number 1.
    await job.prepare([[job.voucher(0, "A", 1), job.voucher(1, "A", 1)]], MANIFEST)

    for _ in range(3):
      refused = await refusal(session, job.commit_chunk(0))
      assert (refused.code, refused.message) == ("23505", TAKEN)
      # The key names the series and number; the worker's sentence names them to the user.
      assert re.search(r"=\([0-9a-f-]+, [0-9a-f-]+, A, 1\) already exists\.$", pg_error_detail(refused) or "")
    assert_contains(await read_job(job), {"job_phase": "vouchers", "booked": 0})


class TestStopSieImportJob:
  async def test_fails_a_job_that_booked_nothing_at_once_and_gives_its_year_back(self, session: AsyncSession, job: SieJob) -> None:
    attempt = await job.claimed()
    await job.prepare([[job.voucher(0, "A", 1), job.voucher(1, "A", 1)]], MANIFEST)
    await refusal(session, job.commit_chunk(0))

    assert await stop(job) == "failed"
    assert_contains(
      await read_job(job),
      {
        "job_state": "failed",
        "status": "failed",
        "consecutive_failures": 1,
        "job_attempt": attempt + 1,
        "worker_id": None,
        "next_is_null": True,
        "import_hold": None,
        "booked": 0,
        "error_message": f"{REASON} Inga verifikationer bokfördes.",
      },
    )
    # Nothing claims it again.
    assert await job.claim() is None

  async def test_pauses_a_job_with_booked_verifikat_with_no_automatic_attempt_and_keeps_its_year_for_angra(self, session: AsyncSession, job: SieJob) -> None:
    await job.claimed()
    # The first chunk books A1; the second repeats B5 inside itself.
    await job.prepare([[job.voucher(0, "A", 1)], [job.voucher(1, "B", 5), job.voucher(2, "B", 5)]], MANIFEST)
    await job.commit_chunk(0)
    assert (await refusal(session, job.commit_chunk(1))).code == "23505"

    assert await stop(job) == "paused"
    assert_contains(
      await read_job(job),
      {
        "job_state": "paused",
        "job_phase": "vouchers",
        "consecutive_failures": 1,
        "worker_id": None,
        "next_is_infinite": True,
        "import_hold": job.id,
        "booked": 1,
        "error_message": f"{REASON} Det som bokfördes tas bort med Ångra import.",
      },
    )
    await make_due(job)
    assert await job.claim() is None

    # Ångra re-arms it, as for any paused job.
    await sie.request_sie_import_undo(session, job.s.company_id, job.id, job.s.user_id)
    claimed = await job.claim()
    assert claimed is not None
    assert (claimed["id"], claimed["job_phase"], claimed["job_state"]) == (job.id, "undo", "undoing")

  async def test_stops_nothing_for_a_worker_whose_lease_or_attempt_is_stale_and_needs_a_reason(self, session: AsyncSession, job: SieJob) -> None:
    attempt = await job.claimed()
    assert (await refusal(session, stop(job, attempt=attempt - 1))).code == "55000"
    assert (await refusal(session, stop(job, worker=uuid4()))).code == "55000"
    assert (await refusal(session, stop(job, reason="  "))).code == "22023"
    assert_contains(await read_job(job), {"job_state": "preparing", "consecutive_failures": 0, "import_hold": job.id})
