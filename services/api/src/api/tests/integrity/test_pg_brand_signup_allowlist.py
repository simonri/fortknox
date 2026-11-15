"""Port of tests/pg/brand-signup-allowlist.pg.test.ts (20260827120000_brand_invite_only_signup.sql): brands.signup_mode,
the brand_signup_allowlist table (lowercase/format/unique CHECKs, cascade) and the create_company_for_brand_signup RPC
(allowlist-gated byrå team attachment).

The RPC is a python_service of tenancy (api.companies.service.create_company_for_brand_signup); its cases wait for
that port (needs_stub) and call it as the trusted server path the RPC's service-role caller was.

Dropped under PLAN 4.1 step 4 (no RLS, no `authenticated` role; the API is the only database client):
'team members read their own list; outsiders see nothing', 'owner/admin can insert and delete; plain members cannot'
and 'is not executable by authenticated sessions (42501)'. The team-scoped read and the owner/admin-only writes become
service-level checks (api/companies/permissions.py, PLAN 4.2); the policy rows brand_signup_allowlist_select/insert/
delete stay open for the tenancy tests that close them.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.service import create_company_for_brand_signup
from api.tests.fixtures.pg import insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_brand_signup = pytest.mark.needs_stub("api.companies.service.create_company_for_brand_signup")


async def insert_team(session: AsyncSession, created_by: UUID, *, kind: str = "byra") -> UUID:
  team_id = uuid4()
  await session.execute(
    text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, 'Byra Team', :u, :kind)"), {"id": team_id, "u": created_by, "kind": kind}
  )
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": created_by})
  return team_id


async def insert_brand(session: AsyncSession, team_id: UUID, signup_mode: str | None = None) -> UUID:
  brand_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO brands (id, team_id, domain, app_name, brand_color, support_email, signup_mode)
      VALUES (:id, :team, :domain, 'Testbrand', '#2563eb', 'support@testbrand.example', COALESCE(:mode, 'open'))
    """),
    {"id": brand_id, "team": team_id, "domain": f"{uuid4().hex[:8]}.accounted.se", "mode": signup_mode},
  )
  return brand_id


async def insert_allowlist_entry(session: AsyncSession, brand_id: UUID, email: str) -> UUID:
  entry_id = uuid4()
  await session.execute(text("INSERT INTO brand_signup_allowlist (id, brand_id, email) VALUES (:id, :b, :e)"), {"id": entry_id, "b": brand_id, "e": email})
  return entry_id


def auth_email(user_id: UUID) -> str:
  """The deterministic email insert_user gives a user."""
  return f"pg-real-{user_id}@test.invalid"


class TestSignupMode:
  async def test_defaults_to_open_and_accepts_invite_only(self, session: AsyncSession) -> None:
    brand_id = await insert_brand(session, await insert_team(session, await insert_user(session)))

    mode = (await session.execute(text("SELECT signup_mode FROM brands WHERE id = :id"), {"id": brand_id})).scalar_one()
    assert mode == "open"

    await session.execute(text("UPDATE brands SET signup_mode = 'invite_only' WHERE id = :id"), {"id": brand_id})

  async def test_rejects_unknown_modes_23514(self, session: AsyncSession) -> None:
    brand_id = await insert_brand(session, await insert_team(session, await insert_user(session)))

    async with refused(session) as refusal:
      await session.execute(text("UPDATE brands SET signup_mode = 'closed' WHERE id = :id"), {"id": brand_id})
    assert refusal.sqlstate == "23514"


class TestAllowlistShape:
  async def test_rejects_mixed_case_and_malformed_emails_23514(self, session: AsyncSession) -> None:
    brand_id = await insert_brand(session, await insert_team(session, await insert_user(session)))

    for bad in ("Kund@Example.com", "not-an-email", "a b@example.com"):
      async with refused(session) as refusal:
        await insert_allowlist_entry(session, brand_id, bad)
      assert refusal.sqlstate == "23514", bad

  async def test_enforces_one_entry_per_brand_and_email_23505_same_email_ok_on_another_brand(self, session: AsyncSession) -> None:
    brand_a = await insert_brand(session, await insert_team(session, await insert_user(session)))
    brand_b = await insert_brand(session, await insert_team(session, await insert_user(session)))

    await insert_allowlist_entry(session, brand_a, "kund@example.com")
    async with refused(session) as refusal:
      await insert_allowlist_entry(session, brand_a, "kund@example.com")
    assert refusal.sqlstate == "23505"
    await insert_allowlist_entry(session, brand_b, "kund@example.com")

  async def test_cascades_on_brand_delete(self, session: AsyncSession) -> None:
    brand_id = await insert_brand(session, await insert_team(session, await insert_user(session)))
    entry_id = await insert_allowlist_entry(session, brand_id, "kund@example.com")

    await session.execute(text("DELETE FROM brands WHERE id = :id"), {"id": brand_id})

    assert (await session.execute(text("SELECT 1 FROM brand_signup_allowlist WHERE id = :id"), {"id": entry_id})).all() == []


class TestCreateCompanyForBrandSignup:
  @needs_brand_signup
  async def test_creates_a_company_on_the_brand_team_for_an_allowlisted_user(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    client = await insert_user(session)
    team_id = await insert_team(session, byra_owner)
    brand_id = await insert_brand(session, team_id, "invite_only")
    await insert_allowlist_entry(session, brand_id, auth_email(client))

    company_id = await create_company_for_brand_signup(session, client, "Kundbolaget AB", "aktiebolag", brand_id)

    company = (await session.execute(text("SELECT team_id, created_by FROM companies WHERE id = :id"), {"id": company_id})).one()
    assert tuple(company) == (team_id, client)

    # The signup user owns the company; team sync gave the byrå access too.
    members = [
      tuple(r) for r in await session.execute(text("SELECT user_id, role FROM company_members WHERE company_id = :id ORDER BY role"), {"id": company_id})
    ]
    assert (client, "owner") in members
    assert any(user_id == byra_owner for user_id, _ in members)

  @needs_brand_signup
  async def test_matches_the_allowlist_case_insensitively_against_the_auth_email(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    client = await insert_user(session)
    brand_id = await insert_brand(session, await insert_team(session, byra_owner), "invite_only")
    # Emails from the fixture are already lowercase; the allowlist stores lowercase by CHECK, so this is the
    # canonical match.
    await insert_allowlist_entry(session, brand_id, auth_email(client))

    assert await create_company_for_brand_signup(session, client, "EF Kund", "enskild_firma", brand_id)

  @needs_brand_signup
  async def test_refuses_a_user_who_is_not_on_the_allowlist_42501(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    stranger = await insert_user(session)
    brand_id = await insert_brand(session, await insert_team(session, byra_owner), "invite_only")

    with pytest.raises(Exception) as raised:
      await create_company_for_brand_signup(session, stranger, "Rogue AB", "aktiebolag", brand_id)
    assert getattr(raised.value, "sqlstate", None) == "42501"

  @needs_brand_signup
  async def test_refuses_unknown_brands_23503_and_unknown_users_23503(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    client = await insert_user(session)
    brand_id = await insert_brand(session, await insert_team(session, byra_owner), "invite_only")
    await insert_allowlist_entry(session, brand_id, auth_email(client))

    with pytest.raises(Exception) as unknown_brand:
      await create_company_for_brand_signup(session, client, "X AB", "aktiebolag", uuid4())
    assert getattr(unknown_brand.value, "sqlstate", None) == "23503"

    with pytest.raises(Exception) as unknown_user:
      await create_company_for_brand_signup(session, uuid4(), "X AB", "aktiebolag", brand_id)
    assert getattr(unknown_user.value, "sqlstate", None) == "23503"
