"""Port of tests/pg/company-formations.pg.test.ts: `company_formations` (migration 20261120090809).

A formation draft belongs to one user before any company exists, so its RLS policy is the user filter of
api.corporate.formation.repository. Accounted gave an authenticated client no write at all (payment and company columns
included); here the client's one door to the row is the autosave, which writes the answers and nothing else (the refused
INSERT and UPDATE were grants, PLAN 4.1 step 4)."""

import json
from uuid import UUID

import httpx
import pytest
from api.corporate.formation.store import current_formation, get_formation
from api.models.user import User
from api.tests.fixtures.pg import insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_formation(session: AsyncSession, user_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO company_formations (user_id, answers) VALUES (:u, CAST(:a AS jsonb)) RETURNING id",
    u=user_id,
    a=json.dumps({"names": ["Test AB"]}),
  )


class TestCompanyFormationsAccess:
  async def test_lets_the_owner_read_their_own_formation(self, session: AsyncSession) -> None:
    user_a = await insert_user(session)
    formation_id = await seed_formation(session, user_a)
    read, current = await get_formation(session, user_a, str(formation_id)), await current_formation(session, user_a)
    assert read is not None and current is not None
    assert (read.id, current.id) == (formation_id, formation_id)

  async def test_hides_another_users_formation(self, session: AsyncSession) -> None:
    user_a, user_b = await insert_user(session), await insert_user(session)
    of_b = await seed_formation(session, user_b)
    assert await get_formation(session, user_a, str(of_b)) is None
    assert await current_formation(session, user_a) is None

  async def test_takes_nothing_but_the_answers_from_a_client(self, session: AsyncSession, client: httpx.AsyncClient, user: User) -> None:
    formation_id = await seed_formation(session, user.id)
    body = {"answers": {"names": ["Nytt AB"]}, "status": "paid", "paid_at": "2026-12-01T00:00:00Z", "user_id": str(await insert_user(session))}
    assert (await client.put(f"/formation/{formation_id}", json=body)).status_code == 200
    row = (
      await session.execute(text("SELECT user_id, status, paid_at, company_id, answers->'names' FROM company_formations WHERE id = :id"), {"id": formation_id})
    ).one()
    assert tuple(row) == (user.id, "draft", None, None, ["Nytt AB"])

  async def test_keeps_a_paid_formation_stamped_with_its_payment_time(self, session: AsyncSession) -> None:
    user_a = await insert_user(session)
    async with refused(session, "company_formations_paid_has_time"):
      await session.execute(text("INSERT INTO company_formations (user_id, status) VALUES (:u, 'paid')"), {"u": user_a})

  async def test_lets_a_formation_be_sent_in_without_a_payment_the_package_is_free(self, session: AsyncSession) -> None:
    user_a = await insert_user(session)
    status = await scalar(
      session,
      """INSERT INTO company_formations (user_id, status, submitted_at, deed_date)
         VALUES (:u, 'submitted', now(), current_date) RETURNING status""",
      u=user_a,
    )
    assert status == "submitted"
