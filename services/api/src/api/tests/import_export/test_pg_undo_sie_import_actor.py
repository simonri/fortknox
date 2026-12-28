"""Port of src/lib/import/__tests__/undo-sie-import-actor.pg.test.ts: who may ask for a completed SIE import to be undone.

needs_stub: request_sie_import_undo is a PortStub in api.sie.service until the SIE job chunk ports it; wave 7 runs these."""

from uuid import UUID, uuid4

import pytest
from api.sie import service as sie
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.sie.service.request_sie_import_undo")]


async def _completed_import(session: AsyncSession, role: str) -> tuple[Seeded, UUID, UUID]:
  """The company, the member of that role who ran the import, and the import."""
  s = await seed_company(session)
  actor = s.user_id
  if role != "owner":
    actor = await insert_user(session)
    await insert_company_member(session, s.company_id, actor, role)
  import_id = (
    await session.execute(
      text("""
        INSERT INTO sie_imports (company_id, user_id, execution_actor_id, filename, file_hash, sie_type, status, fiscal_period_id, job_state, job_phase)
        VALUES (:c, :u, :actor, 'actor.se', :hash, 4, 'completed', :period, 'completed', 'finalize') RETURNING id
      """),
      {"c": s.company_id, "u": s.user_id, "actor": actor, "hash": str(uuid4()), "period": s.fiscal_period_id},
    )
  ).scalar_one()
  return s, actor, import_id


async def _denied(session: AsyncSession, s: Seeded, import_id: UUID, actor: UUID | None) -> None:
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      await sie.request_sie_import_undo(session, s.company_id, import_id, actor)  # type: ignore[arg-type]
  assert getattr(raised.value, "sqlstate", None) == "42501"
  state = await session.execute(text("SELECT job_state FROM sie_imports WHERE id = :i"), {"i": import_id})
  assert state.scalar_one() == "completed"


@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_accepts_an_owner_or_admin(session: AsyncSession, role: str) -> None:
  s, actor, import_id = await _completed_import(session, role)
  job = await sie.request_sie_import_undo(session, s.company_id, import_id, actor)
  assert (job["job_state"], job["execution_actor_id"]) == ("undoing", actor)


@pytest.mark.parametrize("role", ["member", "viewer"])
async def test_refuses_others_even_for_an_import_they_ran(session: AsyncSession, role: str) -> None:
  s, actor, import_id = await _completed_import(session, role)
  await _denied(session, s, import_id, actor)


async def test_refuses_a_missing_or_foreign_actor(session: AsyncSession) -> None:
  s, _, import_id = await _completed_import(session, "owner")
  for actor in (None, (await seed_company(session)).user_id):
    await _denied(session, s, import_id, actor)


async def test_a_signed_in_viewer_cannot_name_the_owner(session: AsyncSession) -> None:
  s, viewer, import_id = await _completed_import(session, "viewer")
  async with as_user(session, viewer, s.company_id):
    await _denied(session, s, import_id, s.user_id)
