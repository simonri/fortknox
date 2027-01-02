"""Port of tests/pg/notice-dismissals.pg.test.ts (7): a dismissal is personal. A colleague in the same company keeps seeing a
notice another member dismissed, and neither one can write or reap the other's.

The policies bound company membership and the caller; here the route takes both from the signed-in user, and the repository
filters by both."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from api.agent import repository
from api.tests.agent.conftest import colleague, second_company
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOTICE = "bank_connection_broken:11111111-1111-1111-1111-111111111111=error"


async def dismiss(client: httpx.AsyncClient, **extra: str) -> int:
  return (await client.post("/notices/dismiss", json={"notice_id": NOTICE, **extra})).status_code


async def insert(session: AsyncSession, company_id: UUID, user_id: UUID, dismissed_at: datetime | None = None) -> None:
  await session.execute(
    text("INSERT INTO notice_dismissals (company_id, user_id, notice_id, dismissed_at) VALUES (:c, :u, :n, COALESCE(:at, now()))"),
    {"c": company_id, "u": user_id, "n": NOTICE, "at": dismissed_at},
  )


async def test_a_member_dismisses_a_notice_for_themselves_and_reads_it_back(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  assert await dismiss(client) == 200
  assert await repository.dismissed_notice_ids(session, tenant.company_id, tenant.user_id) == {NOTICE}


async def test_a_repeat_dismissal_stamps_it_again(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  await insert(session, tenant.company_id, tenant.user_id, datetime.now(UTC) - timedelta(days=3))
  assert await dismiss(client) == 200
  at = await scalar(session, "SELECT dismissed_at FROM notice_dismissals WHERE company_id = :c", c=tenant.company_id)
  assert datetime.now(UTC) - at < timedelta(minutes=1)


async def test_a_colleague_does_not_see_it(session: AsyncSession, tenant: Seeded) -> None:
  other = await colleague(session, tenant)
  await insert(session, tenant.company_id, tenant.user_id)
  assert await repository.dismissed_notice_ids(session, tenant.company_id, other) == set()
  assert await repository.dismissed_notice_ids(session, tenant.company_id, tenant.user_id) == {NOTICE}


async def test_nobody_dismisses_on_behalf_of_another(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  other = await colleague(session, tenant)
  await dismiss(client, user_id=str(other))
  assert await repository.dismissed_notice_ids(session, tenant.company_id, other) == set()


async def test_a_non_member_neither_dismisses_nor_reads_another_companys(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  foreign = await seed_company(session)
  await insert(session, foreign.company_id, foreign.user_id)
  # Even with the foreign company stored as the active one: the membership decides.
  await set_active_company(session, tenant.user_id, foreign.company_id)
  await dismiss(client, company_id=str(foreign.company_id))
  assert await scalar(session, "SELECT count(*) FROM notice_dismissals WHERE company_id = :c", c=foreign.company_id) == 1
  assert await repository.dismissed_notice_ids(session, foreign.company_id, tenant.user_id) == set()


async def test_the_reap_deletes_only_the_callers_own(session: AsyncSession, tenant: Seeded) -> None:
  other = await colleague(session, tenant)
  await insert(session, tenant.company_id, tenant.user_id)
  await insert(session, tenant.company_id, other)
  await repository.delete_notice_dismissals(session, tenant.company_id, other, [NOTICE])
  assert await repository.dismissed_notice_ids(session, tenant.company_id, other) == set()
  assert await repository.dismissed_notice_ids(session, tenant.company_id, tenant.user_id) == {NOTICE}


async def test_the_key_is_company_user_and_notice(session: AsyncSession, tenant: Seeded) -> None:
  await insert(session, tenant.company_id, tenant.user_id)
  await insert(session, tenant.company_id, await colleague(session, tenant))
  await insert(session, await second_company(session, tenant), tenant.user_id)
  async with refused(session) as refusal:
    await insert(session, tenant.company_id, tenant.user_id)
  assert (refusal.sqlstate, refusal.constraint) == ("23505", "notice_dismissals_pkey")
