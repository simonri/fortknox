"""Port of tests/pg/sie-rpc-statement-timeout.pg.test.ts: every statement that writes or undoes an import has 30 s, and
the PostgREST hook's list, whose raising half is tests/platform/test_statement_timeout.py.

The functions' own `SET statement_timeout` is read inside the ported call. 'stays callable by every request role' is
dropped (PLAN 4.1 step 4: no roles, no grants)."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import pytest
from api.common.db.statement_timeout import apply_rpc_statement_timeout
from api.sie import job_writer
from api.sie.job_rpc import claim_sie_import_job
from api.tests.bookkeeping.sie_jobs import seed_sie_job
from api.tests.fixtures.pg import scalar
from api.tests.fixtures.sie_writer import sie_writer_entries
from api.tests.import_export.sie_duplicates import seed_duplicates, stage
from api.tests.import_export.sie_job_kit import lease, manifest_of, request_undo, started_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_DEFAULT = "8s"


async def timeout(session: AsyncSession) -> str:
  return await scalar(session, "SELECT current_setting('statement_timeout')")


async def write_entries(session: AsyncSession) -> None:
  job = await seed_sie_job(session)
  entries = await sie_writer_entries(session, job.s.company_id, job.s.user_id, [{**job.voucher(0, "A", 1), "sieImportId": None}])
  await job_writer.write_sie_job_entries(session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, entries)


async def import_chunk(session: AsyncSession) -> None:
  job = await started_job(session)
  await job.prepare([[job.voucher(0, "A", 1)]], await manifest_of(job))
  await job.commit_chunk(0)


async def undo_chunk(session: AsyncSession) -> None:
  job = await started_job(session)
  await request_undo(job)
  await job.claimed()
  await job_writer.undo_sie_import_chunk(*lease(job))


async def undo_repair_chunk(session: AsyncSession) -> None:
  job = await stage(session, await seed_duplicates(session))
  claimed = await claim_sie_import_job(session, uuid4(), job["id"])
  assert claimed is not None
  await job_writer.undo_sie_duplicate_repair_chunk(session, claimed["company_id"], claimed["id"], claimed["worker_id"], claimed["job_attempt"])


class TestWriters:
  @pytest.mark.parametrize(
    ("call", "inside"),
    [
      pytest.param(write_entries, "_write_entries", id="write_sie_job_entries"),
      pytest.param(import_chunk, "_write_entries", id="import_sie_chunk"),
      pytest.param(undo_chunk, "_take_writer_slot", id="undo_sie_import_chunk"),
      pytest.param(undo_repair_chunk, "_take_writer_slot", id="undo_sie_duplicate_repair_chunk"),
    ],
  )
  async def test_keeps_a_30s_cancellation_budget(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, call: Callable[[AsyncSession], Awaitable[None]], inside: str
  ) -> None:
    await session.execute(text(f"SET LOCAL statement_timeout = '{ROLE_DEFAULT}'"))
    seen: list[str] = []
    real = getattr(job_writer, inside)

    async def observed(*args: Any) -> Any:
      seen.append(await timeout(session))
      return await real(*args)

    monkeypatch.setattr(job_writer, inside, observed)
    await call(session)
    assert seen == ["30s"]
    # The hook raised import_sie_chunk's for the whole request; the others end with their function.
    assert await timeout(session) == ("30s" if call is import_chunk else ROLE_DEFAULT)


class TestHook:
  @pytest.mark.parametrize("rpc", ["import_sie_journal_entries", "replace_sie_import", "undo_sie_import", "undo_sie_import_chunk", "journal_entries", ""])
  async def test_leaves_the_role_default_for_any_other_path(self, session: AsyncSession, rpc: str) -> None:
    await session.execute(text(f"SET LOCAL statement_timeout = '{ROLE_DEFAULT}'"))
    await apply_rpc_statement_timeout(session, rpc)
    assert await timeout(session) == ROLE_DEFAULT
