"""api.reconciliation.sie_import_reconcile.reconcile_sie_import, the port of the reconcile_sie_import RPC, on the real
database: the write-access check, the not-found refusal, terminal and held jobs returned unchanged, and each
job_phase's re-queue (attempt + 1, lease cleared, state from phase, a finished vouchers job moved to finalize)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.sie_execution import SieExecutionDenied
from api.reconciliation.sie_import_reconcile import SIE_EXECUTION_NOT_FOUND, SieExecutionNotFound, reconcile_sie_import
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def insert_job(
  session: AsyncSession,
  seeded: Seeded,
  *,
  job_state: str | None,
  job_phase: str | None,
  chunks_total: int = 0,
  chunks_done: int = 0,
  supersedes: UUID | None = None,
  status: str = "completed",
) -> UUID:
  job_id: UUID = await scalar(
    session,
    """
    INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_period_id,
      job_state, job_phase, chunks_total, chunks_done, job_attempt, worker_id, lease_until, next_attempt_at,
      supersedes_import_id)
    VALUES (:c, :u, 'job.se', md5(gen_random_uuid()::text), 4, :status, :fp, :state, :phase, :total, :done, 2,
      gen_random_uuid(), now() + interval '1 minute', now(), :sup)
    RETURNING id
    """,
    c=seeded.company_id,
    u=seeded.user_id,
    fp=seeded.fiscal_period_id,
    state=job_state,
    phase=job_phase,
    total=chunks_total,
    done=chunks_done,
    sup=supersedes,
    status=status,
  )
  return job_id


async def read_job(session: AsyncSession, job_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text("SELECT * FROM sie_imports WHERE id = :id"), {"id": job_id})).one()
  return dict(row._mapping)


@pytest.mark.parametrize(
  ("phase", "total", "done", "state_after", "phase_after"),
  [
    ("prepare", 0, 0, "preparing", "prepare"),
    ("undo", 3, 1, "undoing", "undo"),
    ("finalize", 3, 3, "finalizing", "finalize"),
    ("vouchers", 3, 1, "running", "vouchers"),
    ("vouchers", 3, 3, "finalizing", "finalize"),
  ],
)
async def test_a_live_job_is_requeued_from_its_committed_progress(
  session: AsyncSession, owner: Seeded, phase: str, total: int, done: int, state_after: str, phase_after: str
) -> None:
  job_id = await insert_job(session, owner, job_state="running", job_phase=phase, chunks_total=total, chunks_done=done)
  result = await reconcile_sie_import(session, owner.company_id, job_id, owner.user_id)
  assert (result["job_state"], result["job_phase"], result["job_attempt"]) == (state_after, phase_after, 3)
  assert (result["worker_id"], result["lease_until"], result["next_attempt_at"]) == (None, None, None)
  stored = await read_job(session, job_id)
  assert (stored["job_state"], stored["job_phase"], stored["job_attempt"]) == (state_after, phase_after, 3)
  timeout = await scalar(session, "SELECT current_setting('statement_timeout')")
  assert timeout == "30s"


@pytest.mark.parametrize("terminal", ["completed", "undone", "failed"])
async def test_a_terminal_job_is_returned_unchanged(session: AsyncSession, owner: Seeded, terminal: str) -> None:
  job_id = await insert_job(session, owner, job_state=terminal, job_phase="finalize", chunks_total=2, chunks_done=2)
  before = await read_job(session, job_id)
  result = await reconcile_sie_import(session, owner.company_id, job_id, owner.user_id)
  assert (result["job_state"], result["job_attempt"], result["worker_id"]) == (terminal, 2, before["worker_id"])
  assert (await read_job(session, job_id))["job_attempt"] == 2


async def test_a_queued_replacement_held_by_its_predecessor_is_returned_unchanged(session: AsyncSession, owner: Seeded) -> None:
  predecessor = await insert_job(session, owner, job_state="completed", job_phase="finalize")
  successor = await insert_job(session, owner, job_state="queued", job_phase="prepare", supersedes=predecessor)
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text("UPDATE fiscal_periods SET import_hold = :h WHERE id = :fp"), {"h": predecessor, "fp": owner.fiscal_period_id})
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  result = await reconcile_sie_import(session, owner.company_id, successor, owner.user_id)
  assert (result["job_state"], result["job_attempt"]) == ("queued", 2)


async def test_a_queued_replacement_without_the_hold_is_requeued(session: AsyncSession, owner: Seeded) -> None:
  predecessor = await insert_job(session, owner, job_state="completed", job_phase="finalize")
  successor = await insert_job(session, owner, job_state="queued", job_phase="prepare", supersedes=predecessor)
  result = await reconcile_sie_import(session, owner.company_id, successor, owner.user_id)
  assert (result["job_state"], result["job_attempt"]) == ("preparing", 3)


async def test_a_missing_or_legacy_or_foreign_job_is_not_found(session: AsyncSession, owner: Seeded) -> None:
  legacy = await insert_job(session, owner, job_state=None, job_phase=None)
  other = await seed_company(session)
  foreign = await insert_job(session, other, job_state="running", job_phase="vouchers", chunks_total=1)
  for job_id in (uuid4(), legacy, foreign):
    async with session.begin_nested():
      with pytest.raises(SieExecutionNotFound) as raised:
        await reconcile_sie_import(session, owner.company_id, job_id, owner.user_id)
    assert (str(raised.value), raised.value.sqlstate) == (SIE_EXECUTION_NOT_FOUND, "P0002")
  assert (await read_job(session, foreign))["job_attempt"] == 2


async def test_a_viewer_is_refused_before_the_job_is_touched(session: AsyncSession, owner: Seeded) -> None:
  job_id = await insert_job(session, owner, job_state="running", job_phase="vouchers", chunks_total=2, chunks_done=1)
  viewer = await insert_user(session)
  await insert_company_member(session, owner.company_id, viewer, "viewer")
  with pytest.raises(SieExecutionDenied):
    await reconcile_sie_import(session, owner.company_id, job_id, viewer)
  assert (await read_job(session, job_id))["job_attempt"] == 2
