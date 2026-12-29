"""Port of tests/pg/sie-legacy-import-dead-end.pg.test.ts (issue #2566): an import from before the import jobs that never
finished stayed 'pending', and refused both a new import into its year and the archive of the whole company.

sie_imports_in_progress_needs_job, in the baseline, makes that state impossible. The data half of migration
20260920190300 has no revision of its own (a Fortknox database never held such a row), so CLOSE_LEGACY is its statement,
run on rows seeded without the constraint."""

import re
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fiscal_year_reset_rpc import reset_fiscal_year
from api.bookkeeping.journal_rpc import RpcError
from api.migration_providers.company_reset import company_migration_reset_snapshot
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import job_manifest
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, refused, scalar, seed_company
from api.tests.import_export.sie_job_kit import row, rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ADMISSION_REFUSAL = re.compile("requires reviewed replacement or reconciliation")
CONSTRAINT = "sie_imports_in_progress_needs_job"
CLOSE_LEGACY = """
  UPDATE sie_imports AS s SET status = 'failed',
         error_message = COALESCE(NULLIF(btrim(s.error_message), ''),
           'Importen avslutades aldrig i det äldre importflödet. Posten har stängts utan att någon bokföring ändrades.')
   WHERE s.job_state IS NULL AND s.status IN ('pending', 'mapped')
     AND NOT EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = s.company_id)
"""


async def legacy_import(session: AsyncSession, s: Seeded, status: str, *, fiscal_period_id: UUID | None = None, error_message: str | None = None) -> UUID:
  import_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO sie_imports (id, user_id, company_id, filename, file_hash, sie_type, accounts_count, transactions_count, status, fiscal_period_id,
                               fiscal_year_start, fiscal_year_end, error_message)
      VALUES (:id, :u, :c, 'legacy.se', :hash, 4, 0, 0, :status, :p, :start, :end, :message)
    """),
    {
      "id": import_id,
      "u": s.user_id,
      "c": s.company_id,
      "hash": f"legacy-{import_id}",
      "status": status,
      "p": fiscal_period_id,
      "start": date(2026, 1, 1),
      "end": date(2026, 12, 31),
      "message": error_message,
    },
  )
  return import_id


async def imported_entry(session: AsyncSession, s: Seeded) -> UUID:
  """A posted verifikat as the old writer left it, without a batch."""
  return await insert_posted_journal_entry(session, s, voucher_number=1, source_type="import", legacy_import=True)


async def start(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  return await sie.start_sie_import_job(session, s.company_id, s.user_id, s.fiscal_period_id, "retry.se", uuid4().hex * 2, job_manifest())


async def reset_year(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  return await reset_fiscal_year(session, s.company_id, s.fiscal_period_id, "2026", s.user_id)


async def archive_blockers(session: AsyncSession, s: Seeded) -> list[str]:
  return [blocker["code"] for blocker in (await company_migration_reset_snapshot(session, s.company_id))["blockers"]]


async def status_of(session: AsyncSession, import_id: UUID) -> tuple[str, str | None, str | None]:
  found = await row(session, "SELECT status, error_message, job_state FROM sie_imports WHERE id = :i", i=import_id)
  return found["status"], found["error_message"], found["job_state"]


@dataclass(slots=True)
class Stuck:
  s: Seeded
  import_id: UUID
  entry_id: UUID


async def stuck_company(session: AsyncSession) -> Stuck:
  """The state before the constraint: an import still 'pending' that wrote one verifikat."""
  s = await seed_company(session)
  entry_id = await imported_entry(session, s)
  await session.execute(text(f"ALTER TABLE sie_imports DROP CONSTRAINT IF EXISTS {CONSTRAINT}"))
  return Stuck(s, await legacy_import(session, s, "pending", fiscal_period_id=s.fiscal_period_id), entry_id)


async def close_legacy(session: AsyncSession) -> None:
  await session.execute(text(CLOSE_LEGACY))


class TestRowsOlderThanTheConstraint:
  async def test_before_the_pending_row_cannot_be_undone_and_refuses_a_new_import(self, session: AsyncSession) -> None:
    stuck = await stuck_company(session)
    with pytest.raises(RpcError, match="SIE execution not found"):
      await sie.request_sie_import_undo(session, stuck.s.company_id, stuck.import_id, stuck.s.user_id)
    with pytest.raises(RpcError, match=ADMISSION_REFUSAL):
      await start(session, stuck.s)

  async def test_before_it_reads_as_an_import_in_progress_and_blocks_the_archive(self, session: AsyncSession) -> None:
    assert "imports_in_progress" in await archive_blockers(session, (await stuck_company(session)).s)

  async def test_closes_pending_and_mapped_rows_as_failed_and_says_why(self, session: AsyncSession) -> None:
    stuck = await stuck_company(session)
    mapped = await legacy_import(session, await seed_company(session), "mapped")
    await close_legacy(session)
    status, message, job_state = await status_of(session, stuck.import_id)
    assert (status, job_state) == ("failed", None)
    assert message is not None and "äldre importflödet" in message
    assert (await status_of(session, mapped))[0] == "failed"

  async def test_keeps_an_error_message_the_old_writer_recorded(self, session: AsyncSession) -> None:
    stuck = await stuck_company(session)
    told = await legacy_import(session, stuck.s, "pending", error_message="statement timeout")
    await close_legacy(session)
    assert await status_of(session, told) == ("failed", "statement timeout", None)

  async def test_does_not_trip_the_archive_guard_and_leaves_every_other_import_alone(self, session: AsyncSession) -> None:
    await stuck_company(session)
    completed = await legacy_import(session, await seed_company(session), "completed")
    durable = (await start(session, await seed_company(session)))["id"]
    archived, replacement = await seed_company(session), await seed_company(session)
    retained = await legacy_import(session, archived, "pending")
    await session.execute(
      text("""
        INSERT INTO company_migration_resets (source_company_id, replacement_company_id, actor_id, reason, confirmation_snapshot, source_counts)
        VALUES (:source, :replacement, :actor, 'pg test: archived migration reset source', '{}', '{}')
      """),
      {"source": archived.company_id, "replacement": replacement.company_id, "actor": archived.user_id},
    )
    async with refused(session):
      await session.execute(text("UPDATE sie_imports SET status = 'failed' WHERE id = :i"), {"i": retained})
    await close_legacy(session)
    assert (await status_of(session, completed))[0] == "completed"
    # The jobs use 'pending' themselves while they run.
    assert await status_of(session, durable) == ("pending", None, "queued")
    assert (await status_of(session, retained))[0] == "pending"

  async def test_touches_no_verifikat_and_records_the_change_in_behandlingshistoriken(self, session: AsyncSession) -> None:
    stuck = await stuck_company(session)
    await close_legacy(session)
    entry = await row(
      session,
      "SELECT status, (SELECT count(*) FROM journal_entry_lines l WHERE l.journal_entry_id = j.id) AS lines FROM journal_entries j WHERE id = :e",
      e=stuck.entry_id,
    )
    assert entry == {"status": "posted", "lines": 2}
    audit = await rows(
      session,
      """SELECT old_state->>'status' AS before, new_state->>'status' AS after FROM audit_log
          WHERE table_name = 'sie_imports' AND record_id = :i AND action = 'UPDATE'""",
      i=stuck.import_id,
    )
    assert audit == [{"before": "pending", "after": "failed"}]

  async def test_after_the_archive_sees_no_import_in_progress(self, session: AsyncSession) -> None:
    stuck = await stuck_company(session)
    await close_legacy(session)
    assert "imports_in_progress" not in await archive_blockers(session, stuck.s)

  async def test_after_a_new_import_waits_for_the_old_verifikat_and_is_admitted_once_the_year_is_reset(self, session: AsyncSession) -> None:
    stuck = await stuck_company(session)
    await close_legacy(session)
    with pytest.raises(RpcError, match=ADMISSION_REFUSAL):
      await start(session, stuck.s)
    reset = await reset_year(session, stuck.s)
    assert (reset["ok"], reset["deleted"]) == (True, 1)
    assert (await start(session, stuck.s))["id"]


class TestConstraint:
  @pytest.mark.parametrize("status", ["pending", "mapped"])
  async def test_refuses_a_new_legacy_row_in_progress(self, session: AsyncSession, status: str) -> None:
    s = await seed_company(session)
    async with refused(session) as refusal:
      await legacy_import(session, s, status, fiscal_period_id=s.fiscal_period_id)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", CONSTRAINT)

  async def test_refuses_moving_a_legacy_row_back_to_pending(self, session: AsyncSession) -> None:
    import_id = await legacy_import(session, await seed_company(session), "failed")
    async with refused(session) as refusal:
      await session.execute(text("UPDATE sie_imports SET status = 'pending' WHERE id = :i"), {"i": import_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23514", CONSTRAINT)

  async def test_still_admits_a_job_whose_own_status_is_pending_while_it_runs(self, session: AsyncSession) -> None:
    started = await start(session, await seed_company(session))
    assert (started["status"], started["job_state"]) == ("pending", "queued")

  @pytest.mark.parametrize("status", ["completed", "failed", "replaced", "undone"])
  async def test_still_admits_a_legacy_row_that_ended(self, session: AsyncSession, status: str) -> None:
    s = await seed_company(session)
    import_id = await legacy_import(session, s, status, fiscal_period_id=s.fiscal_period_id)
    assert (await status_of(session, import_id))[0] == status


class TestALegacyImportThatFailedWithDataWritten:
  async def failed(self, session: AsyncSession) -> tuple[Seeded, UUID]:
    s = await seed_company(session)
    import_id = await legacy_import(session, s, "failed", fiscal_period_id=s.fiscal_period_id)
    await imported_entry(session, s)
    return s, import_id

  async def test_cannot_be_undone(self, session: AsyncSession) -> None:
    s, import_id = await self.failed(session)
    with pytest.raises(RpcError) as unknown:
      await sie.request_sie_import_undo(session, s.company_id, import_id, s.user_id)
    assert unknown.value.code == "P0002"

  async def test_cannot_be_run_again_while_its_verifikat_sit_in_the_year(self, session: AsyncSession) -> None:
    s, _ = await self.failed(session)
    with pytest.raises(RpcError, match=ADMISSION_REFUSAL):
      await start(session, s)

  async def test_resetting_the_year_clears_the_way(self, session: AsyncSession) -> None:
    s, _ = await self.failed(session)
    reset = await reset_year(session, s)
    assert (reset["ok"], reset["deleted"]) == (True, 1)
    # Read before the new job exists: that one is an import in progress.
    assert "imports_in_progress" not in await archive_blockers(session, s)
    assert (await start(session, s))["id"]
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0
