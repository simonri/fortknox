"""Port of tests/pg/sie-undo-lock-preflight.pg.test.ts (crm#1022): an SIE undo dates each storno like the voucher it
reverses, so the undo, its resume and the replacement refuse a locked range before anything is queued, naming the range and
the way out. The lock date can always be moved back while a year is held (locking more waits), and an undo a lock date
stopped continues from where it stopped once the user unlocks."""

from datetime import date
from typing import Any

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie import service as sie
from api.sie.job_rpc import record_sie_job_failure
from api.tests.bookkeeping.sie_jobs import SieJob, job_manifest
from api.tests.fixtures.pg import refused, seed_company
from api.tests.import_export.sie_job_kit import imported_two, job_row, period_row, request_undo, rows, undo_step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOCK_REFUSAL = "SIE_IMPORT_PERIOD_LOCKED: "
HOLD_REFUSAL = "SIE_IMPORT_HOLD: importen måste slutföras innan bokföringen låses"
BEHIND = date(2027, 12, 31)
DAY_BEFORE = date(2026, 3, 3)


async def set_lock_date(job: SieJob, day: date | None) -> None:
  await job.session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = :d WHERE company_id = :c"), {"d": day, "c": job.s.company_id})


async def hold_year(job: SieJob) -> None:
  await job.session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": job.id, "p": job.s.fiscal_period_id})


async def state(job: SieJob) -> tuple[str, Any]:
  """(job_state, import_hold)"""
  return (await job_row(job))["job_state"], (await period_row(job.session, job.s.fiscal_period_id))["import_hold"]


async def entries(job: SieJob, source_type: str) -> list[tuple[str, str]]:
  """(status, date) of the company's verifikat of that source."""
  found = await rows(
    job.session,
    "SELECT status, CAST(entry_date AS text) AS day FROM journal_entries WHERE company_id = :c AND source_type = :t ORDER BY entry_date",
    c=job.s.company_id,
    t=source_type,
  )
  return [(row["status"], row["day"]) for row in found]


async def finish_undo(job: SieJob) -> None:
  await job.claimed()
  assert await undo_step(job) == {"reversed": 2, "done": False}
  assert await undo_step(job) == {"reversed": 0, "done": True}


IMPORTED = [("posted", "2026-03-04"), ("posted", "2026-06-30")]


class TestALockedRangeIsRefusedBeforeTheUndoStarts:
  async def test_names_the_range_and_the_way_out_when_the_lock_date_covers_the_stornos(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await set_lock_date(job, BEHIND)
    with pytest.raises(RpcError) as raised:
      await request_undo(job)
    assert raised.value.code == "55000"
    assert str(raised.value) == (
      LOCK_REFUSAL
      + "Bokföringen är låst t.o.m. 2027-12-31, och ångringen bokför storno med de importerade verifikationernas "
      + "datum, 2026-03-04 till 2026-06-30. Lås upp till och med 2026-03-04 först: sätt Bokföring låst t.o.m. till "
      + "2026-03-03 eller tidigare, eller töm fältet, under Inställningar > Bokföring och försök igen. "
      + "Lås bokföringen igen när ångringen är klar."
    )
    # Nothing was queued: the import is still complete and holds nothing.
    assert await state(job) == ("completed", None)
    assert await entries(job, "import") == IMPORTED

  async def test_admits_the_undo_when_the_lock_date_ends_before_the_first_voucher(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await set_lock_date(job, DAY_BEFORE)
    await request_undo(job)
    assert await state(job) == ("undoing", job.id)
    assert (await job_row(job))["job_phase"] == "undo"
    await finish_undo(job)
    assert await state(job) == ("undone", None)

  async def test_names_a_locked_year_and_how_to_unlock_it(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": job.s.fiscal_period_id})
    with pytest.raises(RpcError) as raised:
      await request_undo(job)
    assert raised.value.code == "55000"
    assert str(raised.value) == (
      LOCK_REFUSAL
      + "Räkenskapsåret 2026 (2026-01-01 till 2026-12-31) är låst. "
      + "Lås upp det under Inställningar > Bokföring > Räkenskapsår först och försök igen."
    )
    assert await state(job) == ("completed", None)

  async def test_a_replacement_in_a_partly_locked_year_is_refused_before_anything_is_reversed(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await set_lock_date(job, date(2026, 1, 31))
    with pytest.raises(RpcError) as raised:
      await sie.replace_sie_import_job(session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "corrected-2026.se", "e" * 64, job_manifest(), job.id)
    assert raised.value.code == "55000"
    assert str(raised.value) == (
      LOCK_REFUSAL
      + "Bokföringen är låst t.o.m. 2026-01-31, och ersättningen bokför storno och de nya verifikationerna i "
      + "räkenskapsåret, 2026-01-01 till 2026-12-31. Lås upp till och med 2026-01-01 först: sätt Bokföring låst "
      + "t.o.m. till 2025-12-31 eller tidigare, eller töm fältet, under Inställningar > Bokföring och försök igen. "
      + "Lås bokföringen igen när den nya importen är klar."
    )
    assert await state(job) == ("completed", None)
    assert await rows(session, "SELECT id FROM sie_imports WHERE supersedes_import_id = :i", i=job.id) == []

  async def test_the_same_refusal_is_read_in_the_company_and_nothing_from_another(self, session: AsyncSession) -> None:
    """Accounted's RPC checked the membership; here RequestContext resolves the company and the read is scoped to it."""
    job = await imported_two(session)
    await set_lock_date(job, BEHIND)
    other = await seed_company(session)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, :d)"),
      {"c": other.company_id, "u": other.user_id, "d": BEHIND},
    )
    read = await sie.read_sie_undo_lock_refusal(session, job.s.company_id, job.id)
    assert read is not None
    assert read.startswith("Bokföringen är låst t.o.m. 2027-12-31, och ångringen bokför storno")
    assert await sie.read_sie_undo_lock_refusal(session, other.company_id, job.id) is None
    await set_lock_date(job, None)
    assert await sie.read_sie_undo_lock_refusal(session, job.s.company_id, job.id) is None


class TestAnUndoALockDateStoppedIsNeverADeadEnd:
  async def _admitted_behind_the_lock_date(self, session: AsyncSession) -> SieJob:
    """The state production reached before the preflight: the undo admitted without reading the lock date."""
    job = await imported_two(session)
    await set_lock_date(job, BEHIND)
    await hold_year(job)
    await session.execute(
      text("""UPDATE sie_imports SET job_state = 'undoing', job_phase = 'undo', job_attempt = job_attempt + 1, execution_actor_id = :u,
                worker_id = NULL, lease_until = NULL, next_attempt_at = NULL, error_message = NULL WHERE id = :i"""),
      {"u": job.s.user_id, "i": job.id},
    )
    return job

  async def _failed_worker_cycle(self, job: SieJob) -> None:
    """Claimed when due, one undo chunk run, its failure recorded."""
    await job.session.execute(
      text("UPDATE sie_imports SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :i AND next_attempt_at IS NOT NULL"), {"i": job.id}
    )
    await job.claimed()
    sentence = r"^Bokföringen är låst t\.o\.m\. 2027-12-31\. Kan inte skapa verifikation med datum 2026-(03-04|06-30)\.$"
    with pytest.raises(RpcError, match=sentence) as refusal:
      await sie.undo_sie_import_chunk(job.session, job.s.company_id, str(job.id), str(job.worker), job.attempt)
    await record_sie_job_failure(job.session, job.s.company_id, job.id, job.worker, job.attempt, str(refusal.value))

  async def test_the_user_unlocks_and_the_undo_resumes_from_where_it_stopped(self, session: AsyncSession) -> None:
    job = await self._admitted_behind_the_lock_date(session)
    for _ in range(3):
      await self._failed_worker_cycle(job)
    assert await state(job) == ("paused", job.id)
    assert (await job_row(job))["job_phase"] == "undo"

    # Fortsätt while still locked says what to do instead of re-queuing a chunk that must fail again.
    with pytest.raises(RpcError) as raised:
      await sie.resume_sie_import_job(session, job.s.company_id, job.id, job.s.user_id)
    assert raised.value.code == "55000"
    assert LOCK_REFUSAL + "Bokföringen är låst t.o.m. 2027-12-31" in str(raised.value)
    assert "Lås upp till och med 2026-03-04 först" in str(raised.value)
    assert (await job_row(job))["job_state"] == "paused"

    # Locking more still waits for the held year, but moving the lock date back is allowed.
    async with refused(session) as tighten:
      await set_lock_date(job, date(2028, 6, 30))
    assert tighten.message == HOLD_REFUSAL
    await set_lock_date(job, DAY_BEFORE)

    resumed = await sie.resume_sie_import_job(session, job.s.company_id, job.id, job.s.user_id)
    assert (resumed["job_state"], resumed["job_phase"]) == ("undoing", "undo")
    await finish_undo(job)
    assert await state(job) == ("undone", None)
    assert (await job_row(job))["status"] == "replaced"
    assert [status for status, _ in await entries(job, "import")] == ["reversed", "reversed"]
    # Each storno is dated like the voucher it reverses.
    assert await entries(job, "storno") == IMPORTED

    # With nothing held, the user can lock the books again.
    await set_lock_date(job, BEHIND)

  async def test_the_user_removes_the_lock_date_while_the_year_is_held(self, session: AsyncSession) -> None:
    job = await self._admitted_behind_the_lock_date(session)
    await self._failed_worker_cycle(job)
    await set_lock_date(job, None)
    assert await rows(session, "SELECT bookkeeping_locked_through AS day FROM company_settings WHERE company_id = :c", c=job.s.company_id) == [{"day": None}]

  async def test_a_first_lock_date_is_refused_while_the_year_is_held(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await hold_year(job)
    async with refused(session) as first:
      await set_lock_date(job, date(2025, 12, 31))
    assert first.message == HOLD_REFUSAL
