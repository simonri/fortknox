"""Port of tests/pg/sie-import-commit-actor.pg.test.ts (20261015235000_sie_import_commit_actor): an SIE import's
verifikat record the actor that submitted the import (sealed into the job manifest as commit_actor by submitSIEJob),
with commit_method 'migration', and the audit rows name the same actor instead of defaulting to 'user'.

needs_stub: the job protocol is import_export's (python_service RPCs, PortStubs in api.sie.service); wave 7 runs it.
"""

from typing import Any

import pytest
import pytest_asyncio
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import SieJob, job_manifest, seed_sie_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.sie.service.start_sie_import_job")]

CLAUDE_ACTOR = {"type": "mcp_oauth", "label": "SIE import: Claude (Anthropic)"}


@pytest_asyncio.fixture
async def job(session: AsyncSession) -> SieJob:
  return await seed_sie_job(session)


async def start_job(job: SieJob, manifest: dict[str, Any]) -> dict[str, Any]:
  row = await job.start("a" * 64, manifest)
  await job.claimed()
  return row["manifest"]


async def import_one_chunk(job: SieJob) -> list[str]:
  """Save one voucher chunk, seal with the job's own manifest (as the worker does), import it."""
  manifest = (await job.session.execute(text("SELECT manifest FROM sie_imports WHERE id = :id"), {"id": job.id})).scalar_one()
  await job.prepare([[job.voucher(0, "A", 1), job.voucher(1, "A", 2)]], manifest)
  result = await job.commit_chunk(0)
  return [str(entry["id"]) for entry in result["inserted_entries"]]


async def entry_stamps(session: AsyncSession, ids: list[str]) -> list[tuple[Any, ...]]:
  rows = await session.execute(
    text("""
      SELECT status, commit_method, committed_actor_type, committed_actor_label
        FROM journal_entries WHERE id = ANY(CAST(:ids AS uuid[])) ORDER BY voucher_number
    """),
    {"ids": ids},
  )
  return [tuple(row) for row in rows]


async def audit_stamps(session: AsyncSession, ids: list[str]) -> list[tuple[Any, ...]]:
  rows = await session.execute(
    text("""
      SELECT actor_type, actor_label FROM audit_log
       WHERE record_id = ANY(CAST(:ids AS uuid[])) AND table_name = 'journal_entries' AND action = 'COMMIT'
    """),
    {"ids": ids},
  )
  return [tuple(row) for row in rows]


class TestSieImportCommitActor:
  async def test_start_keeps_commit_actor_beside_the_source_inputs_and_still_drops_anything_else(self, job: SieJob) -> None:
    manifest = await start_job(job, job_manifest(commit_actor=CLAUDE_ACTOR, checkpoint="forged"))
    assert manifest["commit_actor"] == CLAUDE_ACTOR
    assert "checkpoint" not in manifest

  async def test_stamps_every_verifikat_of_the_chunk_with_the_submitting_actor_and_commit_method_migration(self, session: AsyncSession, job: SieJob) -> None:
    await start_job(job, job_manifest(commit_actor=CLAUDE_ACTOR))
    ids = await import_one_chunk(job)
    assert len(ids) == 2
    assert await entry_stamps(session, ids) == [("posted", "migration", "mcp_oauth", "SIE import: Claude (Anthropic)")] * 2
    assert await audit_stamps(session, ids) == [("mcp_oauth", "SIE import: Claude (Anthropic)")] * 2

  async def test_a_job_submitted_without_commit_actor_posts_as_before_no_actor_audit_user(self, session: AsyncSession, job: SieJob) -> None:
    await start_job(job, job_manifest())
    ids = await import_one_chunk(job)
    assert await entry_stamps(session, ids) == [("posted", "migration", None, None)] * 2
    assert set(await audit_stamps(session, ids)) == {("user", None)}

  async def test_drops_a_commit_actor_type_outside_the_check_list_instead_of_failing_the_chunk(self, session: AsyncSession, job: SieJob) -> None:
    await start_job(job, job_manifest(commit_actor={"type": "robot", "label": "SIE import: forged"}))
    ids = await import_one_chunk(job)
    assert await entry_stamps(session, ids) == [("posted", "migration", None, None)] * 2

  async def test_names_the_actor_on_the_compact_chunk_audit_row_too(self, session: AsyncSession, job: SieJob) -> None:
    await start_job(job, job_manifest(commit_actor={"type": "api_key", "label": "SIE import: Byrånyckel"}))
    await sie.set_sie_import_audit_mode(session, job.s.company_id, job.id, job.worker, job.attempt, "chunk")
    await import_one_chunk(job)
    rows = await session.execute(
      text("SELECT actor_type, actor_label FROM audit_log WHERE company_id = :c AND table_name = 'sie_import_chunks' AND action = 'COMMIT'"),
      {"c": job.s.company_id},
    )
    assert [tuple(row) for row in rows] == [("api_key", "SIE import: Byrånyckel")]
