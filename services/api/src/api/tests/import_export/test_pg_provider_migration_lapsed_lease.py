"""Port of tests/pg/provider-migration-lapsed-lease.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-lapsed-lease.sql: a running job whose lease lapsed was never released, so its worker was
ended. Still at its claim mark, that run counts as a failure and the fifth in a row parks the job; a run that moved the job
before it was ended is a deferral.

The script's parts run as four tests. Dropped: its two has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.migration_providers import service as migration
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def registers(session: AsyncSession) -> ProviderRegisters:
  """A job of customers, claimed once."""
  registers = await ProviderRegisters.open(session, "visma", "556000-0000")
  await registers.start("customers")
  return registers


async def another_claim(registers: ProviderRegisters) -> dict[str, Any] | None:
  return await migration.claim_provider_migration_job(registers.session, uuid4(), registers.job["id"])


async def lapse(registers: ProviderRegisters, **also: Any) -> dict[str, Any]:
  """The worker is ended: its lease lapses, and another worker claims the job."""
  changed = ", ".join(["lease_until = clock_timestamp() - interval '1 second'", *(f"{column} = :{column}" for column in also)])
  await registers.session.execute(text(f"UPDATE migration_jobs SET {changed} WHERE id = :j"), {"j": registers.job["id"], **also})
  claimed = await another_claim(registers)
  assert claimed is not None
  registers.job, registers.worker_id = claimed, claimed["worker_id"]
  return claimed


def standing(job: dict[str, Any]) -> tuple[str, int, str | None]:
  return job["state"], job["failures"], job["error_code"]


async def test_a_first_claim_counts_nothing_and_a_live_lease_is_not_taken_over(registers: ProviderRegisters) -> None:
  assert standing(registers.job) == ("running", 0, None)
  assert registers.job["claim_mark"] is not None
  assert await another_claim(registers) is None


async def test_a_job_claimed_before_there_were_marks_starts_its_count_over(registers: ProviderRegisters) -> None:
  claimed = await lapse(registers, claim_mark=None, failures=3, error_code="MIGRATION_RETRY")
  assert standing(claimed) == ("running", 0, None)
  assert claimed["claim_mark"] is not None, "the next lapse has nothing to be judged against"


async def test_the_fifth_lapse_that_moved_nothing_parks_the_job_until_it_is_retried(registers: ProviderRegisters) -> None:
  for failures in range(1, 5):
    assert standing(await lapse(registers)) == ("running", failures, "MIGRATION_LEASE_LAPSED")
  # It is handed out parked, so that the worker can report it.
  parked = await lapse(registers)
  assert standing(parked) == ("needs_attention", 5, "MIGRATION_LEASE_LAPSED")
  assert (parked["worker_id"], parked["lease_until"]) == (None, None)
  assert await another_claim(registers) is None

  await registers.retry()
  retried = await another_claim(registers)
  assert retried is not None
  assert standing(retried) == ("running", 0, None)


async def test_a_run_that_moved_the_job_is_no_failure_and_a_released_job_is_not_counted_again(registers: ProviderRegisters) -> None:
  assert standing(await lapse(registers)) == ("running", 1, "MIGRATION_LEASE_LAPSED")
  await registers.page("customers", ["c1"], next_page=0)
  assert standing(await lapse(registers)) == ("running", 0, None)

  # A released job has no lease: claiming it counts nothing, however little the run before it moved.
  await migration.release_provider_migration_job(registers.session, *registers.lease, error_code="MIGRATION_RETRY", retry_seconds=0)
  await registers.claim()
  assert standing(registers.job) == ("running", 1, "MIGRATION_RETRY")
