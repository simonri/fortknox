"""Port of src/lib/bookkeeping/__tests__/sie-import-in-place.test.ts. The TS asserted the PostgREST filter text; the
condition is SQL here, so every lifecycle state is a row and the condition picks."""

from typing import Any

import pytest
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def in_place(session: AsyncSession, *states: tuple[str, str | None, str | None]) -> list[str]:
  """The (status, job_state, job_kind) rows the condition calls in place, by file name."""
  s = await seed_company(session)
  # States a job reaches only through its own steps, whose triggers are not under test.
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  for status, job_state, job_kind in states:
    phase = None if job_state is None else "undo" if job_state in ("undoing", "undone") else "finalize"
    params: dict[str, Any] = {"c": s.company_id, "u": s.user_id, "status": status, "state": job_state, "kind": job_kind, "phase": phase}
    params["name"] = f"{status}/{job_state}/{job_kind}"
    await session.execute(
      text("""
        INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, job_state, job_kind, job_phase)
        VALUES (:c, :u, :name, md5(gen_random_uuid()::text), 4, :status, :state, COALESCE(:kind, 'import'), :phase)
      """),
      params,
    )
  query = f"SELECT filename FROM sie_imports WHERE company_id = :c AND {SIE_IMPORT_IN_PLACE_SQL}"
  rows = await session.execute(text(query), {"c": s.company_id})
  return sorted(rows.scalars())


async def test_is_status_completed_with_no_job_or_a_completed_import_job(session: AsyncSession) -> None:
  rows = [("completed", None, None), ("completed", "completed", "import"), ("pending", "queued", "import"), ("failed", None, None), ("undone", None, None)]
  assert await in_place(session, *rows) == ["completed/None/None", "completed/completed/import"]


async def test_leaves_out_an_undoing_import_a_failed_or_undone_job_and_a_duplicate_repair(session: AsyncSession) -> None:
  jobs = [("completed", state, "import") for state in ("undoing", "undone", "failed", "queued", "paused", "finalizing")]
  repair = ("completed", "completed", "duplicate_repair")
  # A fiscal-year reset marked the row undone while its job stayed completed.
  reset = ("undone", "completed", "import")
  assert await in_place(session, *jobs, repair, reset) == []


async def test_composes_with_the_callers_own_conditions(session: AsyncSession) -> None:
  # In parentheses, so an OR inside it does not leak into `company_id = :c AND ...`.
  await in_place(session, ("completed", None, None))
  assert await in_place(session, ("completed", "completed", "import")) == ["completed/completed/import"]
