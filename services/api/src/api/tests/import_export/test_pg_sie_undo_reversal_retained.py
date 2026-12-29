"""Port of tests/pg/sie-undo-reversal-retained.pg.test.ts (PH 212): an undone SIE import stays undone. A storno the batch
undo posted is not deleted, and a reversed batch entry is not flipped back; the hand-made storno of one verifikat of a
completed import still is, restoring its original."""

from datetime import date
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import Line, as_user, insert_posted_journal_entry, refused, scalar
from api.tests.import_export.sie_job_kit import imported_two, job_row, request_undo, rows, undo_step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REFUSAL = "undone SIE import cannot be restored"


async def undone_import(session: AsyncSession) -> SieJob:
  job = await imported_two(session)
  await request_undo(job)
  await job.claimed()
  assert await undo_step(job) == {"reversed": 2, "done": False}
  assert await undo_step(job) == {"reversed": 0, "done": True}
  return job


async def ledger(job: SieJob) -> list[tuple[str, str, str, bool]]:
  """(voucher, source type, status, whether it carries the import batch), in series order."""
  found = await rows(
    job.session,
    """SELECT voucher_series || voucher_number AS voucher, source_type, status, import_batch_id IS NOT NULL AS batch
         FROM journal_entries WHERE company_id = :c ORDER BY voucher_series, voucher_number""",
    c=job.s.company_id,
  )
  return [(row["voucher"], row["source_type"], row["status"], row["batch"]) for row in found]


async def entry_id(job: SieJob, number: int) -> UUID:
  return await scalar(
    job.session, "SELECT id FROM journal_entries WHERE company_id = :c AND voucher_series = 'A' AND voucher_number = :n", c=job.s.company_id, n=number
  )


UNDONE = [
  ("A1", "import", "reversed", True),
  ("A2", "import", "reversed", True),
  ("A3", "storno", "posted", False),
  ("A4", "storno", "posted", False),
]


async def test_the_last_storno_of_the_batch_undo_is_not_deleted_and_nothing_changes(session: AsyncSession) -> None:
  job = await undone_import(session)
  assert await ledger(job) == UNDONE
  last = await entry_id(job, 4)
  async with as_user(session, job.s.user_id, job.s.company_id):
    with pytest.raises(RpcError, match=REFUSAL):
      await engine.delete_last_voucher(session, job.s.company_id, str(last))

  assert await ledger(job) == UNDONE
  number = await scalar(
    session,
    "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :p AND voucher_series = 'A'",
    c=job.s.company_id,
    p=job.s.fiscal_period_id,
  )
  assert number == 4
  assert (await job_row(job))["job_state"] == "undone"


async def test_a_direct_flip_of_an_undone_batch_entry_is_refused_whoever_writes_it(session: AsyncSession) -> None:
  job = await undone_import(session)
  original = await entry_id(job, 2)
  async with refused(session, REFUSAL):
    await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
    await session.execute(text("UPDATE journal_entries SET status = 'posted', reversed_by_id = NULL WHERE id = :id"), {"id": original})
  assert await ledger(job) == UNDONE


async def test_the_storno_of_one_verifikat_of_a_completed_import_is_deleted_and_the_original_restored(session: AsyncSession) -> None:
  job = await imported_two(session)
  original = await entry_id(job, 2)
  storno = await insert_posted_journal_entry(
    session,
    job.s,
    voucher_number=3,
    entry_date=date(2026, 6, 30),
    description="Makulering: Synthetic voucher",
    source_type="storno",
    reverses_id=original,
    lines=(Line("1930", credit_amount=100), Line("3001", debit_amount=100)),
  )
  await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": original})

  async with as_user(session, job.s.user_id, job.s.company_id):
    deleted = await engine.delete_last_voucher(session, job.s.company_id, str(storno))
  assert (deleted["deleted"], deleted["voucher_series"], deleted["voucher_number"]) == (True, "A", 3)
  assert await ledger(job) == [("A1", "import", "posted", True), ("A2", "import", "posted", True)]


async def test_the_imported_verifikat_themselves_are_never_deleted(session: AsyncSession) -> None:
  job = await imported_two(session)
  last = await entry_id(job, 2)
  async with as_user(session, job.s.user_id, job.s.company_id):
    with pytest.raises(RpcError, match="SIE batch entries cannot be deleted"):
      await engine.delete_last_voucher(session, job.s.company_id, str(last))
  assert len(await ledger(job)) == 2
