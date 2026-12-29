"""Port of tests/pg/sie-undo-actor.pg.test.ts: the stornos of an SIE undo record who asked for it, and so do their COMMIT
and the originals' REVERSE audit rows. The undo carries its own actor, a replacement the one sealed in the new manifest
(commit_actor), and a reviewed duplicate repair is the platform's.

Dropped: the signature and EXECUTE grants of request_sie_import_undo, which is a Python function (PLAN 4.1 step 4)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import RpcError
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import SieJob, job_manifest
from api.tests.import_export.sie_duplicates import seed_duplicates, stage
from api.tests.import_export.sie_job_kit import imported_two, job_row, request_undo, rows, undo_step
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LABEL = "SIE undo: Byrånyckel"


async def stornos_of(session: AsyncSession, originals: list[UUID]) -> list[dict[str, Any]]:
  return await rows(
    session,
    """SELECT id, status, commit_method, committed_actor_type, committed_actor_label FROM journal_entries
        WHERE reverses_id = ANY(:ids) ORDER BY voucher_number""",
    ids=originals,
  )


async def audited(session: AsyncSession, action: str, entries: list[UUID]) -> list[tuple[str, str | None]]:
  """The actor of each audit row of that action on the entries."""
  found = await rows(
    session,
    "SELECT actor_type, actor_label FROM audit_log WHERE table_name = 'journal_entries' AND action = :a AND record_id = ANY(:ids)",
    a=action,
    ids=entries,
  )
  return [(row["actor_type"], row["actor_label"]) for row in found]


async def undo_stamps(job: SieJob) -> tuple[list[tuple[Any, ...]], list[tuple[str, str | None]], list[tuple[str, str | None]]]:
  """The stamps of the stornos, and the actors of the undo's COMMIT and REVERSE audit rows."""
  originals = [row["id"] for row in await rows(job.session, "SELECT id FROM journal_entries WHERE import_batch_id = :i", i=job.id)]
  stornos = await stornos_of(job.session, originals)
  return (
    [(s["status"], s["commit_method"], s["committed_actor_type"], s["committed_actor_label"]) for s in stornos],
    await audited(job.session, "COMMIT", [s["id"] for s in stornos]),
    await audited(job.session, "REVERSE", originals),
  )


async def undo_actor(job: SieJob) -> tuple[str, str | None, str | None]:
  found = await job_row(job)
  return found["job_state"], found["undo_actor_type"], found["undo_actor_label"]


async def replace(job: SieJob, **extra: Any) -> None:
  await sie.replace_sie_import_job(
    job.session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "corrected-2026.se", "e" * 64, job_manifest(**extra), job.id
  )


class TestTheStornosRecordWhoAskedForTheUndo:
  async def test_the_requesting_actor_is_on_every_storno_and_audit_row(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await request_undo(job, "api_key", LABEL)
    assert await undo_actor(job) == ("undoing", "api_key", LABEL)

    await job.claimed()
    assert await undo_step(job) == {"reversed": 2, "done": False}
    assert await undo_step(job) == {"reversed": 0, "done": True}
    stornos, commits, reversals = await undo_stamps(job)
    assert stornos == [("posted", "migration", "api_key", LABEL)] * 2
    assert commits == [("api_key", LABEL)] * 2
    assert reversals == [("api_key", LABEL)] * 2

  async def test_an_undo_without_an_actor_records_none_and_audits_the_user(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await request_undo(job)
    await job.claimed()
    assert await undo_step(job) == {"reversed": 2, "done": False}
    stornos, commits, reversals = await undo_stamps(job)
    assert stornos == [("posted", "migration", None, None)] * 2
    assert commits == [("user", None)] * 2
    assert reversals == [("user", None)] * 2

  async def test_an_actor_type_outside_the_list_is_refused_and_queues_nothing(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    with pytest.raises(RpcError, match="undo_actor_type_check"):
      await request_undo(job, "robot")
    assert (await job_row(job))["job_state"] == "completed"

  async def test_a_replacement_undoes_on_behalf_of_the_actor_in_the_new_manifest(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await replace(job, commit_actor={"type": "mcp_oauth", "label": "SIE import: Claude"})
    assert await undo_actor(job) == ("undoing", "mcp_oauth", "SIE import: Claude")

    await job.claimed()
    assert await undo_step(job) == {"reversed": 2, "done": False}
    stornos, _, _ = await undo_stamps(job)
    assert stornos == [("posted", "migration", "mcp_oauth", "SIE import: Claude")] * 2

  async def test_a_replacement_without_commit_actor_records_no_undo_actor(self, session: AsyncSession) -> None:
    job = await imported_two(session)
    await replace(job)
    assert await undo_actor(job) == ("undoing", None, None)


async def test_the_platform_posts_the_stornos_of_a_reviewed_duplicate_repair(session: AsyncSession) -> None:
  found = await seed_duplicates(session)
  staged = await stage(session, found)
  claimed = await sie.claim_sie_import_job(session, uuid4(), staged["id"])
  assert claimed is not None
  assert await engine.reverse_sie_import_chunk(session, claimed) == {"reversed": 1, "done": False}

  (storno,) = await stornos_of(session, [found.reverse])
  platform = ("system", "SIE duplicate repair")
  assert (storno["status"], storno["commit_method"], storno["committed_actor_type"], storno["committed_actor_label"]) == ("posted", "migration", *platform)
  assert await audited(session, "COMMIT", [storno["id"]]) == [platform]
  assert await audited(session, "REVERSE", [found.reverse]) == [platform]
