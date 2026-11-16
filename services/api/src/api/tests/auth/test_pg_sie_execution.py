"""api.auth.sie_execution.authorize_sie_execution, the port of the authorize_sie_execution helper, on the real
database: a non-viewer member passes as the API's worker (no user in the context, the service role's case) or as
itself; a viewer, a non-member, another signed-in user and a missing actor or company are refused with the RPC's
message and SQLSTATE."""

from uuid import uuid4

import pytest
import pytest_asyncio
from api.auth.sie_execution import SIE_WRITE_ACCESS_REQUIRED, SieExecutionDenied, authorize_sie_execution
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def denied(session: AsyncSession, company: object, actor: object) -> None:
  with pytest.raises(SieExecutionDenied) as raised:
    await authorize_sie_execution(session, company, actor)  # type: ignore[arg-type]
  assert (str(raised.value), raised.value.sqlstate) == (SIE_WRITE_ACCESS_REQUIRED, "42501")


@pytest.mark.parametrize("role", ["owner", "admin", "member"])
async def test_a_writer_passes_as_the_worker_and_as_itself(session: AsyncSession, owner: Seeded, role: str) -> None:
  actor = await insert_user(session)
  await insert_company_member(session, owner.company_id, actor, role)
  await authorize_sie_execution(session, owner.company_id, actor)
  async with as_user(session, actor, owner.company_id):
    await authorize_sie_execution(session, owner.company_id, actor)


async def test_a_viewer_or_a_non_member_is_refused(session: AsyncSession, owner: Seeded) -> None:
  viewer = await insert_user(session)
  await insert_company_member(session, owner.company_id, viewer, "viewer")
  await denied(session, owner.company_id, viewer)
  await denied(session, owner.company_id, await insert_user(session))


async def test_another_signed_in_user_cannot_run_the_actors_job(session: AsyncSession, owner: Seeded) -> None:
  other = await insert_user(session)
  await insert_company_member(session, owner.company_id, other, "admin")
  async with as_user(session, other, owner.company_id):
    await denied(session, owner.company_id, owner.user_id)


async def test_a_missing_actor_or_company_is_refused(session: AsyncSession, owner: Seeded) -> None:
  await denied(session, owner.company_id, None)
  await denied(session, None, owner.user_id)
  await denied(session, uuid4(), owner.user_id)
