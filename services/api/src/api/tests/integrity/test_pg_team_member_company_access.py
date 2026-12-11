"""Port of tests/pg/team-member-company-access.pg.test.ts (migration 20261028110000_team_member_company_access): a byrå
team member can be limited to chosen client companies.

- run (15 cases): the all_companies default and the team sync (sync_team_member_to_companies and
  team_member_managers_all_companies, kept triggers; sync_team_to_company, api.companies.create_company), the
  team_members and team_invitations CHECKs as SQL, and set_team_member_companies (python_service,
  api.companies.member_company_access): its 22023 refusals are TeamMemberCompaniesRefusedError and its P0002 is
  TeamMemberNotFoundError. "RLS follows the chosen companies" reads the user's companies the way Fortknox scopes them,
  through their memberships (list_user_companies_for_picker), since there is no RLS (PLAN 4.2).
- dropped (1 case): "is not callable from a user session" asserted the function's EXECUTE grant (42501); Fortknox has no
  client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01), and the team routes check owner or admin before
  calling it (tests/tenancy/test_team_routes.py).
"""

from uuid import UUID, uuid4

import pytest
from api.companies.company_picker import list_user_companies_for_picker
from api.companies.create_company import sync_team_to_company
from api.companies.member_company_access import TeamMemberCompaniesRefusedError, TeamMemberNotFoundError, set_team_member_companies
from api.tests.fixtures.pg import insert_user, refused, scalar, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_byra_team(session: AsyncSession, owner_id: UUID) -> UUID:
  team_id = uuid4()
  await step(session, text("INSERT INTO teams (id, name, created_by, kind) VALUES (:t, 'Byrå', :u, 'byra')"), {"t": team_id, "u": owner_id})
  await step(session, text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": owner_id})
  return team_id


async def insert_team_member(session: AsyncSession, team_id: UUID, user_id: UUID, *, role: str = "member", all_companies: bool = True) -> UUID:
  return await scalar(
    session,
    "INSERT INTO team_members (team_id, user_id, role, all_companies) VALUES (:t, :u, :r, :a) RETURNING id",
    t=team_id,
    u=user_id,
    r=role,
    a=all_companies,
  )


async def insert_client_company(session: AsyncSession, team_id: UUID, owner_id: UUID) -> str:
  """A client company the way the creation flows make one: owner row, then the team sync."""
  company_id = uuid4()
  await step(
    session,
    text("INSERT INTO companies (id, name, entity_type, created_by, team_id) VALUES (:id, 'Klient AB', 'aktiebolag', :u, :t)"),
    {"id": company_id, "u": owner_id, "t": team_id},
  )
  await step(
    session,
    text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, 'owner', 'direct')"),
    {"c": company_id, "u": owner_id},
  )
  await sync_team_to_company(session, company_id, team_id)
  return str(company_id)


async def memberships(session: AsyncSession, user_id: UUID) -> dict[str, tuple[str, str]]:
  rows = await session.execute(text("SELECT company_id::text, role, source FROM company_members WHERE user_id = :u"), {"u": user_id})
  return {r[0]: (r[1], r[2]) for r in rows}


async def all_companies_flag(session: AsyncSession, member_id: UUID) -> bool:
  return await scalar(session, "SELECT all_companies FROM team_members WHERE id = :id", id=member_id)


async def set_companies(session: AsyncSession, member_id: UUID, company_ids: list[str] | None) -> None:
  await set_team_member_companies(session, member_id, company_ids)


async def seed_byra(session: AsyncSession, client_count: int) -> tuple[UUID, UUID, list[str]]:
  owner_id = await insert_user(session)
  team_id = await insert_byra_team(session, owner_id)
  companies = [await insert_client_company(session, team_id, owner_id) for _ in range(client_count)]
  return owner_id, team_id, companies


class TestAllCompanyMembers:
  async def test_joining_adds_every_client_company_and_new_clients_reach_the_member(self, session: AsyncSession) -> None:
    owner_id, team_id, companies = await seed_byra(session, 2)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id)

    assert await all_companies_flag(session, member_id) is True
    assert sorted(await memberships(session, user_id)) == sorted(companies)

    new_client = await insert_client_company(session, team_id, owner_id)
    assert (await memberships(session, user_id))[new_client] == ("member", "team")


class TestMembersLimitedToChosenCompanies:
  async def test_get_nothing_from_the_team_sync_now_or_for_new_clients(self, session: AsyncSession) -> None:
    owner_id, team_id, _ = await seed_byra(session, 2)
    limited_id = await insert_user(session)
    all_id = await insert_user(session)
    await insert_team_member(session, team_id, limited_id, all_companies=False)
    await insert_team_member(session, team_id, all_id)

    assert await memberships(session, limited_id) == {}

    new_client = await insert_client_company(session, team_id, owner_id)
    assert new_client not in await memberships(session, limited_id)
    assert new_client in await memberships(session, all_id)


class TestSetTeamMemberCompanies:
  async def test_limits_a_member_to_exactly_the_chosen_companies(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 3)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id)

    await set_companies(session, member_id, [companies[0], companies[2]])

    assert await all_companies_flag(session, member_id) is False
    rows = await memberships(session, user_id)
    assert sorted(rows) == sorted([companies[0], companies[2]])
    assert rows[companies[0]] == ("member", "team")

  async def test_replaces_an_earlier_choice(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 3)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id, all_companies=False)

    await set_companies(session, member_id, [companies[0]])
    await set_companies(session, member_id, [companies[1]])

    assert list(await memberships(session, user_id)) == [companies[1]]

  async def test_keeps_memberships_added_directly_on_a_company(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 2)
    user_id = await insert_user(session)
    await step(
      session,
      text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, 'admin', 'direct')"),
      {"c": companies[0], "u": user_id},
    )
    member_id = await insert_team_member(session, team_id, user_id)

    await set_companies(session, member_id, [companies[1]])

    rows = await memberships(session, user_id)
    assert rows[companies[0]] == ("admin", "direct")
    assert rows[companies[1]] == ("member", "team")

  async def test_never_touches_companies_outside_the_team(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 1)
    _, other_team_id, other_companies = await seed_byra(session, 1)
    user_id = await insert_user(session)
    await insert_team_member(session, other_team_id, user_id)
    member_id = await insert_team_member(session, team_id, user_id)

    await set_companies(session, member_id, [companies[0]])

    assert other_companies[0] in await memberships(session, user_id)

  async def test_none_restores_every_company_including_ones_added_meanwhile(self, session: AsyncSession) -> None:
    owner_id, team_id, companies = await seed_byra(session, 2)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id)
    await set_companies(session, member_id, [companies[0]])
    new_client = await insert_client_company(session, team_id, owner_id)

    await set_companies(session, member_id, None)

    assert await all_companies_flag(session, member_id) is True
    assert sorted(await memberships(session, user_id)) == sorted([*companies, new_client])

  async def test_refuses_a_company_that_is_not_a_client_of_the_team_22023(self, session: AsyncSession) -> None:
    _, team_id, _ = await seed_byra(session, 1)
    _, _, other_companies = await seed_byra(session, 1)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id)

    with pytest.raises(TeamMemberCompaniesRefusedError):
      await set_companies(session, member_id, [other_companies[0]])
    assert await all_companies_flag(session, member_id) is True

  async def test_refuses_to_limit_an_admin_22023(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 1)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id, role="admin")

    with pytest.raises(TeamMemberCompaniesRefusedError):
      await set_companies(session, member_id, [companies[0]])

  async def test_raises_p0002_for_an_unknown_member(self, session: AsyncSession) -> None:
    with pytest.raises(TeamMemberNotFoundError):
      await set_companies(session, uuid4(), None)


class TestOwnersAndAdminsAlwaysHaveEveryCompany:
  async def test_promotion_turns_the_flag_on_and_adds_the_missing_companies_as_admin(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 2)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id)
    await set_companies(session, member_id, [companies[0]])

    await step(session, text("UPDATE team_members SET role = 'admin' WHERE id = :id"), {"id": member_id})

    assert await all_companies_flag(session, member_id) is True
    rows = await memberships(session, user_id)
    assert rows[companies[0]] == ("admin", "team")
    assert rows[companies[1]] == ("admin", "team")

  async def test_a_limited_admin_is_refused_by_the_check_23514(self, session: AsyncSession) -> None:
    _, team_id, _ = await seed_byra(session, 0)
    user_id = await insert_user(session)

    async with refused(session) as refusal:
      await insert_team_member(session, team_id, user_id, role="admin", all_companies=False)
    assert refusal.sqlstate == "23514"


async def insert_invitation(session: AsyncSession, role: str, company_ids: list[str] | None) -> None:
  owner_id, team_id, _ = await seed_byra(session, 0)
  await session.execute(
    text("""
      INSERT INTO team_invitations (team_id, email, role, token_hash, invited_by, expires_at, company_ids)
      VALUES (:t, :e, :r, :h, :u, now() + interval '7 days', CAST(:ids AS uuid[]))
    """),
    {"t": team_id, "e": f"{uuid4()}@example.com", "r": role, "h": str(uuid4()), "u": owner_id, "ids": company_ids},
  )


class TestTeamInvitationCompanyIds:
  async def test_accepts_a_member_invitation_with_chosen_companies_or_null(self, session: AsyncSession) -> None:
    await insert_invitation(session, "member", [str(uuid4())])
    await insert_invitation(session, "member", None)

  async def test_refuses_chosen_companies_on_an_admin_invitation_and_an_empty_list_23514(self, session: AsyncSession) -> None:
    async with refused(session) as admin_choice:
      await insert_invitation(session, "admin", [str(uuid4())])
    assert admin_choice.sqlstate == "23514"
    async with refused(session) as empty:
      await insert_invitation(session, "member", [])
    assert empty.sqlstate == "23514"


class TestReadsFollowTheChosenCompanies:
  async def test_a_limited_member_reads_only_the_chosen_companies(self, session: AsyncSession) -> None:
    _, team_id, companies = await seed_byra(session, 3)
    user_id = await insert_user(session)
    member_id = await insert_team_member(session, team_id, user_id)
    await set_companies(session, member_id, [companies[1]])

    visible = [c.company_id for c in await list_user_companies_for_picker(session, user_id) if c.company_id in companies]
    assert visible == [companies[1]]
