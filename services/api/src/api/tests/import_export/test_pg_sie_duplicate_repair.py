"""Port of tests/pg/sie-duplicate-repair.pg.test.ts: the reviewed repair of a file imported twice before the import jobs
(api.sie.duplicate_repair, reversed by the engine as the worker does it).

Dropped halves (PLAN 4.1 step 4, no database roles): anon and authenticated denied the snapshot table, and the EXECUTE
grant of stage_sie_duplicate_repair, in whose place a member who is no administrator is refused."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import BookkeepingDatabaseError
from api.sie import service as sie
from api.sie.duplicate_repair import stop_sie_duplicate_repair
from api.sie.job_rpc import Job
from api.tests.bookkeeping.sie_jobs import job_manifest
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar
from api.tests.import_export.sie_duplicates import REVIEW, Duplicates, match, seed_duplicates, stage
from api.tests.import_export.sie_job_kit import row, rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HOLD = "SIE_IMPORT_HOLD"
REASON = "Stop for a new reviewed scope"


@pytest_asyncio.fixture
async def found(session: AsyncSession) -> Duplicates:
  return await seed_duplicates(session)


async def claim(session: AsyncSession, job: Job) -> Job:
  claimed = await sie.claim_sie_import_job(session, uuid4(), job["id"])
  assert claimed is not None
  return claimed


async def undo(session: AsyncSession, claimed: Job, **changed: Any) -> dict[str, Any]:
  return await engine.reverse_sie_import_chunk(session, {**claimed, **changed})


async def stop(session: AsyncSession, found: Duplicates, job: Job, review: str = REVIEW) -> Job:
  return await stop_sie_duplicate_repair(session, found.s.company_id, job["id"], found.s.user_id, review, REASON)


async def item(session: AsyncSession, job: Job) -> dict[str, Any]:
  return await row(session, "SELECT * FROM sie_duplicate_repair_items WHERE import_id = :i", i=job["id"])


async def held_by(session: AsyncSession, found: Duplicates) -> UUID | None:
  return await scalar(session, "SELECT import_hold FROM fiscal_periods WHERE id = :p", p=found.s.fiscal_period_id)


async def test_keeps_the_reviewed_snapshot_and_shows_the_hold_to_the_companys_members_only(session: AsyncSession, found: Duplicates) -> None:
  job = await stage(session, found)
  snapshot = await rows(
    session, "SELECT import_id, keep_entry_id, reverse_entry_id FROM sie_duplicate_repair_items WHERE company_id = :c", c=found.s.company_id
  )
  assert snapshot == [{"import_id": job["id"], "keep_entry_id": found.keep, "reverse_entry_id": found.reverse}]
  active = "SELECT sie_active_repair_for_entry(:e)"
  async with as_user(session, found.s.user_id):
    assert await scalar(session, active, e=found.keep) == job["id"]
  async with as_user(session, await insert_user(session)):
    assert await scalar(session, active, e=found.keep) is None


async def test_replays_the_exact_repair_without_changing_provenance_or_reversing_the_keeper(session: AsyncSession, found: Duplicates) -> None:
  job = await stage(session, found)
  assert (await stage(session, found))["id"] == job["id"]
  with pytest.raises(RpcError, match="changed the approved scope") as changed:
    await stage(session, found, found.pair(contentHash="f" * 64))
  assert changed.value.code == "23505"
  claimed = await claim(session, job)
  with pytest.raises(BookkeepingDatabaseError, match="not undoing"):
    await undo(session, claimed, job_kind="import")
  assert await undo(session, claimed) == {"reversed": 1, "done": False}
  assert await undo(session, claimed) == {"reversed": 0, "done": True}
  entries = {
    entry["id"]: entry
    for entry in await rows(
      session, "SELECT id, status, import_batch_id, reversed_by_id FROM journal_entries WHERE id = ANY(:ids)", ids=[found.keep, found.reverse]
    )
  }
  assert (entries[found.keep]["status"], entries[found.reverse]["status"]) == ("posted", "reversed")
  assert all(entry["import_batch_id"] is None for entry in entries.values())
  assert (await item(session, job))["reversal_id"] == entries[found.reverse]["reversed_by_id"] is not None
  assert await scalar(session, "SELECT last_number FROM voucher_sequences WHERE company_id = :c", c=found.s.company_id) == 3
  assert await held_by(session, found) is None


async def test_refuses_a_changed_content_review_before_creating_any_storno(session: AsyncSession, found: Duplicates) -> None:
  job = await stage(session, found, found.pair(contentHash="f" * 64))
  claimed = await claim(session, job)
  with pytest.raises(BookkeepingDatabaseError, match="review changed"):
    await undo(session, claimed)
  assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'storno'", c=found.s.company_id) == 0

  stopped = await stop(session, found, job)
  result = stopped["job_result"]
  assert (result["repairOutcome"], result["reversed"], result["cancelled"]) == ("stopped", 0, 1)
  assert (result["stoppedBy"], result["reason"], result["reviewHash"]) == (str(found.s.user_id), REASON, REVIEW)
  with pytest.raises(RpcError, match="reviewed stop action"):
    await sie.request_sie_import_undo(session, found.s.company_id, job["id"], found.s.user_id)
  with pytest.raises(RpcError, match="reviewed reconciliation"):
    await sie.replace_sie_import_job(
      session, found.s.company_id, found.s.user_id, found.s.fiscal_period_id, "cannot-replace-repair.se", "b" * 64, job_manifest(), job["id"]
    )
  assert await held_by(session, found) is None
  with pytest.raises(BookkeepingDatabaseError, match="stale"):
    await undo(session, claimed)

  replacement = await stage(session, found, review="e" * 64)
  assert replacement["id"] != job["id"]
  assert (await item(session, job))["cancelled_at"] is not None
  assert await undo(session, await claim(session, replacement)) == {"reversed": 1, "done": False}


async def test_stopping_preserves_completed_reversals_and_cannot_change_the_reviewed_digest(session: AsyncSession, found: Duplicates) -> None:
  job = await stage(session, found)
  await undo(session, await claim(session, job))
  with pytest.raises(RpcError, match="exact approved review"):
    await stop(session, found, job, "f" * 64)
  stopped = await stop(session, found, job)
  result = stopped["job_result"]
  assert (result["repairOutcome"], result["reversed"], result["cancelled"]) == ("stopped", 1, 0)
  assert (await stop(session, found, job))["job_result"] == result
  kept = await item(session, job)
  assert kept["reversal_id"] is not None and kept["cancelled_at"] is None


async def test_refuses_linked_record_changes_made_after_the_reviewed_snapshot(session: AsyncSession, found: Duplicates) -> None:
  await match(session, found, found.reverse)
  job = await stage(session, found)
  claimed = await claim(session, job)
  with pytest.raises(BookkeepingDatabaseError, match="review changed"):
    await undo(session, claimed)
  await stop(session, found, job)


async def test_holds_both_legacy_targets_against_inline_changes_and_new_bank_matches(session: AsyncSession, found: Duplicates) -> None:
  job = await stage(session, found)
  async with refused(session, f"{HOLD}|(?i:immutable)"):
    await session.execute(text("UPDATE journal_entries SET description = 'Changed' WHERE id = :e"), {"e": found.keep})
  async with refused(session, f"{HOLD}|(?i:posted journal)"):
    await session.execute(text("UPDATE journal_entry_lines SET sort_order = 1 WHERE journal_entry_id = :e"), {"e": found.reverse})
  line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '1930'", e=found.reverse)
  corrected = {"account_number": "1930", "debit_amount": 100, "credit_amount": 0, "line_description": "Reviewed correction"}
  with pytest.raises(RpcError, match=HOLD):
    await engine.correct_entry_lines_inline(session, found.s.company_id, str(found.reverse), [str(line)], [corrected], found.s.user_id)
  async with refused(session, HOLD):
    await match(session, found, found.keep)
  async with refused(session, "scope is immutable") as refusal:
    await session.execute(text("DELETE FROM sie_duplicate_repair_items WHERE import_id = :i"), {"i": job["id"]})
  assert refusal.sqlstate == "42501"


async def test_rejects_overlapping_targets_foreign_entries_and_a_plain_member(session: AsyncSession, found: Duplicates) -> None:
  with pytest.raises(RpcError, match="overlap"):
    await stage(session, found, found.pair(), found.pair())
  with pytest.raises(RpcError, match="exact legacy duplicate"):
    await stage(session, found, found.pair(keepId=str(uuid4())))
  member = await insert_user(session)
  await insert_company_member(session, found.s.company_id, member, "member")
  with pytest.raises(RpcError, match="owner or administrator") as denied:
    await stage(session, found, actor=member)
  assert denied.value.code == "42501"
  assert await held_by(session, found) is None
