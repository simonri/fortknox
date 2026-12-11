"""Port of tests/pg/oauth-client-registrations-per-user.pg.test.ts: one active registration per user and redirect URI
(migration 20261104002931, crm#1654; the partial unique index oauth_client_registrations_user_uri_active).

- run (3 cases): two users share a URI, one user cannot hold two active registrations of it, and may register it again
  after revoking the first, as plain SQL.
- not ported (1 case): "still shows a user only their own registrations of a shared URI" asserted the RLS boundary on
  a table that is user-owned, not CompanyScoped. Fortknox has no client database role (PLAN 4.1 step 4, DECISIONS
  platform.tests.01); the one reader, GET /settings/oauth-clients (mcp.api.01), filters `user_id` itself as the TS route
  did (`.eq("user_id", user.id)`); FOLLOWUPS hands mcp.api.01 the case.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URI = "https://tool.example/oauth/callback"


async def register(session: AsyncSession, user_id: UUID, client_name: str, *, revoked: bool = False) -> None:
  await session.execute(
    text("""
      INSERT INTO oauth_client_registrations (user_id, client_name, redirect_uri, revoked_at)
      VALUES (:u, :n, :uri, CASE WHEN :revoked THEN now() END)
    """),
    {"u": user_id, "n": client_name, "uri": URI, "revoked": revoked},
  )


class TestOauthClientRegistrationsPerUserRedirectUri:
  async def test_lets_two_unrelated_users_register_the_same_uri(self, session: AsyncSession) -> None:
    a = await insert_user(session)
    b = await insert_user(session)
    await register(session, a, "A")
    await register(session, b, "B")
    rows = await session.execute(
      text("SELECT user_id FROM oauth_client_registrations WHERE redirect_uri = :uri AND user_id = ANY(:users) AND revoked_at IS NULL"),
      {"uri": URI, "users": [a, b]},
    )
    assert sorted(str(r[0]) for r in rows) == sorted([str(a), str(b)])

  async def test_refuses_a_second_active_registration_of_the_same_uri_by_one_user(self, session: AsyncSession) -> None:
    a = await insert_user(session)
    await register(session, a, "A")
    async with refused(session) as refusal:
      await register(session, a, "A igen")
    assert refusal.sqlstate == "23505"

  async def test_allows_the_same_user_to_register_the_uri_again_after_revoking_it(self, session: AsyncSession) -> None:
    a = await insert_user(session)
    await register(session, a, "Gammal", revoked=True)
    await register(session, a, "Ny")
    assert await scalar(session, "SELECT count(*) FROM oauth_client_registrations WHERE user_id = :u AND redirect_uri = :uri", u=a, uri=URI) == 2
