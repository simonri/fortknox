"""Port of tests/pg/allowlist-team-role-auto-join.pg.test.ts (20261103231023_allowlist_team_role_auto_join.sql): an
allowlist row with a team_role makes the person a member of the brand's byrå team as soon as an account with that
address is confirmed, from either side (the account confirms, or the row gets its role after the account exists). Rows
without a team_role (the cockpit's client signups) never join anyone, an existing membership is never changed, and the
cockpit cannot set the role.

- the account side: Accounted's triggers on auth.users are api.notifications.service.join_byra_teams_on_confirmed_email,
  called by the login sync (api.users.service.get_or_create_by_sub), which these cases run, and by the completed address
  change (tests/auth/test_auth_callback.py). users.email_verified stands in for auth.users.email_confirmed_at.
- run (the allowlist side, 3 cases): the brand_signup_allowlist_join_team trigger and the team_role CHECK are kept SQL.
- run (tenancy gate, the cockpit side): the brand_signup_allowlist_insert policy (team_role must be NULL) and the
  missing UPDATE policy were RLS; Fortknox has no RLS (PLAN 4.1 step 4). The cockpit writes the allowlist only through
  /clients/signup-access (api.teams.endpoints), whose insert never names team_role and which has no update: a
  team_role in the body is dropped, and no route changes an existing row.
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import refuse
from api.tests.fixtures.pg import insert_company, insert_user, refused, scalar
from api.users.service import user_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_byra_team(session: AsyncSession, owner_id: UUID | None = None) -> tuple[UUID, UUID]:
  owner_id = owner_id or await insert_user(session)
  team_id = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=owner_id)
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": owner_id})
  return team_id, owner_id


async def insert_brand(session: AsyncSession, team_id: UUID) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO brands (team_id, domain, app_name, brand_color, support_email, signup_mode)
    VALUES (:t, :d, 'Byrå', '#111111', 'support@byra.example', 'invite_only') RETURNING id
    """,
    t=team_id,
    d=f"{uuid4().hex[:8]}.accounted.se",
  )


async def allowlist(session: AsyncSession, brand_id: UUID, email: str, team_role: str | None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO brand_signup_allowlist (brand_id, email, team_role) VALUES (:b, :e, :r) RETURNING id",
    b=brand_id,
    e=email,
    r=team_role,
  )


async def insert_account(session: AsyncSession, email: str, confirmed: bool) -> UUID:
  """An account with a chosen address, confirmed (Google, a clicked link) or not yet, as its first login creates it."""
  return await login(session, f"auth0|{uuid4()}", email, confirmed)


async def login(session: AsyncSession, sub: str, email: str, confirmed: bool | None) -> UUID:
  return (await user_service.get_or_create_by_sub(session, sub, email, email_verified=confirmed)).id


async def login_again(session: AsyncSession, user_id: UUID, *, email: str | None = None, confirmed: bool | None = True) -> None:
  account = (await session.execute(text("SELECT auth0_sub, email FROM users WHERE id = :u"), {"u": user_id})).one()
  assert await login(session, account.auth0_sub, email or account.email, confirmed) == user_id


async def confirm(session: AsyncSession, user_id: UUID) -> None:
  await login_again(session, user_id)


async def team_role(session: AsyncSession, team_id: UUID, user_id: UUID) -> str | None:
  return await scalar(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user_id)


def new_address() -> str:
  return f"person-{uuid4().hex[:8]}@byra.example"


class TestAccountSide:
  async def test_an_unconfirmed_signup_joins_nothing_confirming_the_address_makes_the_owner(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    await allowlist(session, brand_id, address, "owner")

    user_id = await insert_account(session, address, False)
    assert await team_role(session, team_id, user_id) is None

    await confirm(session, user_id)
    assert await team_role(session, team_id, user_id) == "owner"

  async def test_an_address_confirmed_at_creation_joins_at_once_with_the_allowlisted_role(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    await allowlist(session, brand_id, address, "admin")

    user_id = await insert_account(session, address, True)
    assert await team_role(session, team_id, user_id) == "admin"

  async def test_reaches_the_client_companies_already_in_the_team_as_company_admin(self, session: AsyncSession) -> None:
    team_id, owner_id = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    company_id = await insert_company(session, owner_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": company_id})
    address = new_address()
    await allowlist(session, brand_id, address, "owner")

    user_id = await insert_account(session, address, True)

    roles = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})).all()
    assert [r.role for r in roles] == ["admin"]

  async def test_matches_the_address_case_insensitively(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    await allowlist(session, brand_id, address, "owner")

    user_id = await insert_account(session, address.upper(), True)
    assert await team_role(session, team_id, user_id) == "owner"

  async def test_a_client_row_and_an_address_with_no_row_join_nothing(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    client_address = new_address()
    await allowlist(session, brand_id, client_address, None)

    client = await insert_account(session, client_address, True)
    stranger = await insert_account(session, new_address(), True)

    assert await team_role(session, team_id, client) is None
    assert await team_role(session, team_id, stranger) is None

  async def test_leaves_an_existing_membership_as_it_is_no_promotion_no_error(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    user_id = await insert_account(session, address, False)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team_id, "u": user_id})
    await allowlist(session, brand_id, address, "owner")

    await confirm(session, user_id)
    assert await team_role(session, team_id, user_id) == "member"

  async def test_a_confirmed_account_that_changes_to_an_allowlisted_address_joins(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    await allowlist(session, brand_id, address, "owner")
    user_id = await insert_account(session, new_address(), True)
    assert await team_role(session, team_id, user_id) is None

    await login_again(session, user_id, email=address)
    assert await team_role(session, team_id, user_id) == "owner"

  async def test_a_changed_address_the_token_does_not_vouch_for_joins_nothing(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    await allowlist(session, brand_id, address, "owner")
    user_id = await insert_account(session, new_address(), True)

    await login_again(session, user_id, email=address, confirmed=None)
    assert await team_role(session, team_id, user_id) is None

  async def test_a_failing_join_never_blocks_the_signup(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    await allowlist(session, brand_id, address, "owner")

    async with refuse(session, "team_members", "INSERT", "no more members", "23514"):
      user_id = await insert_account(session, address, True)
    assert await scalar(session, "SELECT email FROM users WHERE id = :u", u=user_id) == address
    assert await team_role(session, team_id, user_id) is None


async def insert_account_row(session: AsyncSession, email: str, confirmed: bool) -> UUID:
  """The account alone, for the allowlist side: what joins it there is the allowlist trigger."""
  user_id = uuid4()
  await session.execute(
    text("INSERT INTO users (id, auth0_sub, email, email_verified) VALUES (:id, :sub, :e, :v)"),
    {"id": user_id, "sub": f"auth0|{user_id}", "e": email, "v": confirmed},
  )
  return user_id


class TestAllowlistSide:
  async def test_a_role_added_for_an_account_that_already_exists_and_is_confirmed_joins_it(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    user_id = await insert_account_row(session, address, True)
    row_id = await allowlist(session, brand_id, address, None)
    assert await team_role(session, team_id, user_id) is None

    await session.execute(text("UPDATE brand_signup_allowlist SET team_role = 'owner' WHERE id = :id"), {"id": row_id})
    assert await team_role(session, team_id, user_id) == "owner"

  async def test_an_inserted_row_with_a_role_joins_an_existing_confirmed_account_not_an_unconfirmed_one(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    confirmed_address, pending_address = new_address(), new_address()
    confirmed = await insert_account_row(session, confirmed_address, True)
    pending = await insert_account_row(session, pending_address, False)

    await allowlist(session, brand_id, confirmed_address, "admin")
    await allowlist(session, brand_id, pending_address, "admin")

    assert await team_role(session, team_id, confirmed) == "admin"
    assert await team_role(session, team_id, pending) is None

  async def test_rejects_an_unknown_role_23514(self, session: AsyncSession) -> None:
    team_id, _ = await insert_byra_team(session)
    brand_id = await insert_brand(session, team_id)
    async with refused(session) as refusal:
      await allowlist(session, brand_id, new_address(), "viewer")
    assert refusal.sqlstate == "23514"


class TestTheCockpitCannotSetIt:
  async def test_a_byra_owner_session_inserts_client_rows_but_not_rows_with_a_team_role(
    self, session: AsyncSession, client: httpx.AsyncClient, user: User
  ) -> None:
    team_id, _ = await insert_byra_team(session, user.id)
    brand_id = await insert_brand(session, team_id)

    plain = await client.post("/clients/signup-access", json={"email": new_address()})
    assert plain.status_code == 200

    # The policy refused the insert (42501); the route has no team_role to write, so the role never lands.
    address = new_address()
    with_role = await client.post("/clients/signup-access", json={"email": address, "team_role": "owner"})
    assert with_role.status_code == 200
    stored = await scalar(session, "SELECT team_role FROM brand_signup_allowlist WHERE brand_id = :b AND email = :e", b=brand_id, e=address)
    assert stored is None
    assert await team_role(session, team_id, user.id) == "owner"

  async def test_a_byra_owner_session_cannot_give_an_existing_row_a_team_role(self, session: AsyncSession, client: httpx.AsyncClient, user: User) -> None:
    team_id, _ = await insert_byra_team(session, user.id)
    brand_id = await insert_brand(session, team_id)
    address = new_address()
    row_id = await allowlist(session, brand_id, address, None)

    # No UPDATE policy: none of the cockpit's writes reaches the role of an existing row. The PATCH changes the brand's
    # signup mode only, and adding the address again is a conflict.
    patched = await client.patch("/clients/signup-access", json={"signup_mode": "invite_only", "id": str(row_id), "team_role": "owner"})
    assert patched.status_code == 200
    again = await client.post("/clients/signup-access", json={"email": address, "team_role": "owner"})
    assert again.status_code == 409

    assert await scalar(session, "SELECT team_role FROM brand_signup_allowlist WHERE id = :id", id=row_id) is None
