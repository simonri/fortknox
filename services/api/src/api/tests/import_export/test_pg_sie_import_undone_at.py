"""Port of tests/pg/sie-import-undone-at.pg.test.ts (#200): an undone SIE import reads as undone. Its undo, and the end of a
reviewed duplicate repair, stamp sie_imports.undone_at when the last chunk ends the job, and not before; a fiscal year that
holds a completed import (sie_import_in_place) is reset only after the import's own undo, and a year with batch entries is
left to retained_import_history.

No database roles (PLAN 4.1 step 4): stamp_sie_undone_at and guard_sie_execution_metadata refuse a client's write by role, so
that case is the strict xfail test_a_client_cannot_write_the_undone_stamp of integrity/test_pg_schema_05_functions.py. What
holds without roles is here: only the undo itself stamps, and a later write does not move the stamp."""

from datetime import datetime
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_reset_rpc import get_fiscal_year_reset_eligibility, reset_fiscal_year
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.import_export.sie_duplicates import seed_duplicates, stage
from api.tests.import_export.sie_job_kit import complete, finish_one, job_row, manifest_of, request_undo, row, started_job, undo, undo_step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def imported_year(session: AsyncSession, *, vouchers: bool = True) -> SieJob:
  """A completed import; with `vouchers` false, one that wrote no verifikat."""
  job = await started_job(session)
  if vouchers:
    await job.prepare([[job.voucher(0, "A", 1), job.voucher(1, "A", 2)]], await manifest_of(job))
    await job.commit_chunk(0)
  else:
    await job.prepare([], await manifest_of(job))
  await complete(job, {"journalEntriesCreated": 2 if vouchers else 0})
  return job


async def state(job: SieJob) -> tuple[str, str, bool]:
  """(job_state, status, whether the undo is stamped)"""
  found = await job_row(job)
  return found["job_state"], found["status"], found["undone_at"] is not None


class TestUndoneAt:
  async def test_is_stamped_when_the_last_undo_chunk_ends_the_job_and_not_before(self, session: AsyncSession) -> None:
    job = await imported_year(session)
    assert await state(job) == ("completed", "completed", False)

    await request_undo(job)
    assert await state(job) == ("undoing", "completed", False)

    await job.claimed()
    assert await undo_step(job) == {"reversed": 2, "done": False}
    assert (await state(job))[2] is False

    assert await undo_step(job) == {"reversed": 0, "done": True}
    found = await job_row(job)
    # status and replaced_at say nothing about the time; undone_at does.
    assert (found["job_state"], found["status"], found["replaced_at"]) == ("undone", "replaced", None)
    assert isinstance(found["undone_at"], datetime)
    assert found["undone_at"] >= found["imported_at"]

  async def test_is_not_moved_by_a_later_write_of_the_undone_job(self, session: AsyncSession) -> None:
    job = await imported_year(session)
    await undo(job)
    stamped = (await job_row(job))["undone_at"]
    assert stamped is not None
    await session.execute(text("UPDATE sie_imports SET job_state = 'undone', error_message = 'x' WHERE id = :i"), {"i": job.id})
    assert (await job_row(job))["undone_at"] == stamped

  async def test_stamps_the_end_of_a_reviewed_duplicate_repair(self, session: AsyncSession) -> None:
    staged = await stage(session, await seed_duplicates(session))
    claimed = await sie.claim_sie_import_job(session, uuid4(), staged["id"])
    assert claimed is not None

    async def repair() -> dict[str, Any]:
      return await row(session, "SELECT job_state, status, undone_at IS NOT NULL AS stamped FROM sie_imports WHERE id = :i", i=staged["id"])

    assert await engine.reverse_sie_import_chunk(session, claimed) == {"reversed": 1, "done": False}
    assert (await repair())["stamped"] is False
    assert await engine.reverse_sie_import_chunk(session, claimed) == {"reversed": 0, "done": True}
    assert await repair() == {"job_state": "undone", "status": "replaced", "stamped": True}


class TestResetOfAYearWhoseImportIsInPlace:
  async def _eligibility(self, job: SieJob) -> tuple[bool, list[str]]:
    found = await get_fiscal_year_reset_eligibility(job.session, job.s.company_id, job.s.fiscal_period_id, job.s.user_id)
    return found["eligible"], [blocker["code"] for blocker in found.get("blockers") or []]

  async def _reset(self, job: SieJob) -> dict[str, Any]:
    return await reset_fiscal_year(job.session, job.s.company_id, job.s.fiscal_period_id, "2026", job.s.user_id)

  async def test_is_refused_until_the_import_is_undone_then_resets_without_writing_the_job_row(self, session: AsyncSession) -> None:
    job = await imported_year(session, vouchers=False)
    eligible, blockers = await self._eligibility(job)
    assert eligible is False
    assert "sie_import_in_place" in blockers
    assert "retained_import_history" not in blockers
    refused = await self._reset(job)
    assert (refused["ok"], refused["code"]) == (False, "FISCAL_YEAR_RESET_INELIGIBLE")
    assert (await state(job))[:2] == ("completed", "completed")

    await undo(job)
    assert await self._eligibility(job) == (True, [])
    assert (await self._reset(job))["ok"] is True
    # The reset flips status on completed legacy rows only; the job keeps its own record.
    assert (await state(job))[:2] == ("undone", "replaced")

  async def test_leaves_a_year_that_holds_batch_entries_to_retained_import_history(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    eligible, blockers = await self._eligibility(job)
    assert eligible is False
    assert "retained_import_history" in blockers
    assert "sie_import_in_place" not in blockers
