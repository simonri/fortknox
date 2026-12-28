"""One live import per company and file, and no way around the SIE jobs (port of src/lib/import/__tests__/
sie-import.undone-slot.pg.test.ts and sie-import.replace.pg.test.ts)."""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.sie.service import replace_sie_import_job
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_import(session: AsyncSession, seeded: Seeded, file_hash: str, status: str = "completed") -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO sie_imports (user_id, company_id, filename, file_hash, sie_type, fiscal_year_start, fiscal_year_end,
                             accounts_count, transactions_count, status, fiscal_period_id, imported_at)
    VALUES (:u, :c, 'undone-test.se', :hash, 4, :start, :end, 0, 0, :status, :p, CASE WHEN :status = 'completed' THEN now() END)
    RETURNING id
    """,
    u=seeded.user_id,
    c=seeded.company_id,
    p=seeded.fiscal_period_id,
    hash=file_hash,
    status=status,
    start=date(2026, 1, 1),
    end=date(2026, 12, 31),
  )


class TestFileSlot:
  """sie_imports_company_id_file_hash_active_idx leaves out undone, failed and replaced imports, so their file can be
  imported again."""

  async def test_a_second_live_import_of_the_file_is_refused(self, session: AsyncSession) -> None:
    seeded, file_hash = await seed_company(session), str(uuid4())
    await _insert_import(session, seeded, file_hash)
    async with refused(session) as refusal:
      await _insert_import(session, seeded, file_hash)
    assert refusal.constraint == "sie_imports_company_id_file_hash_active_idx"

  @pytest.mark.parametrize("ended", ["undone", "failed"])
  async def test_an_import_that_ended_leaves_its_slot(self, session: AsyncSession, ended: str) -> None:
    seeded, file_hash = await seed_company(session), str(uuid4())
    prior = await _insert_import(session, seeded, file_hash)
    await session.execute(
      text("UPDATE sie_imports SET status = :s, replaced_at = CASE WHEN :s = 'undone' THEN now() END WHERE id = :id"), {"s": ended, "id": prior}
    )
    assert await _insert_import(session, seeded, file_hash) != prior


class TestRetiredRpcs:
  @pytest.mark.parametrize("name", ["import_sie_journal_entries", "replace_sie_import", "undo_sie_import"])
  async def test_is_no_sql_function(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :name", name=name) == 0

  @pytest.mark.needs_stub("api.sie.service.replace_sie_import_job")
  async def test_an_import_from_before_the_jobs_waits_for_reviewed_reconciliation(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    legacy = await _insert_import(session, seeded, str(uuid4()), "failed")
    with pytest.raises(Exception, match="reviewed reconciliation"):
      await replace_sie_import_job(session, seeded.company_id, seeded.user_id, seeded.fiscal_period_id, "replacement.se", "a" * 64, {}, legacy)
