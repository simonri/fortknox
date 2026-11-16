"""Port of tests/pg/byra-client-company-creation.pg.test.ts (migrations 20260826130400 and 20260826130600, WL-15).

- creating a company under a BYRÅ team requires team role owner/admin (a plain member gets 42501);
- byrå owner/admin creation binds companies.team_id to the byrå team;
- personal-team creation keeps the pre-existing behavior (any member);
- the non-member rejection is preserved.

The RPCs are Python in api.companies.create_company (tenancy.api.03, DECISIONS); a refusal raises
CompanyCreationRefused carrying the plpgsql SQLSTATE. create_company_with_owner runs as the signed-in user (as_user,
Accounted's withUserContext); create_company_for_user is the service-path variant, called with no user, as the TS
called it straight through the pool. Accounted's withUserContext rolled back, so it gathered the persisted state
inside the callback; here the reads simply follow the call in the test's own transaction.
"""

from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from api.companies.create_company import CompanyCreationRefused, create_company_for_user, create_company_with_owner
from api.tests.fixtures.pg import as_user, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_team(session: AsyncSession, created_by: UUID, kind: str = "personal") -> UUID:
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, 'Test Team', :u, :k)"), {"id": team_id, "u": created_by, "k": kind})
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": created_by})
  return team_id


async def _insert_team_member(session: AsyncSession, team_id: UUID, user_id: UUID, role: str) -> None:
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": team_id, "u": user_id, "r": role})


@dataclass
class Created:
  company_id: UUID | None = None
  company_team_id: UUID | None = None
  member_roles: dict[UUID, dict[str, str]] = field(default_factory=dict)
  sqlstate: str | None = None
  message: str | None = None


async def _persisted(session: AsyncSession, company_id: UUID) -> Created:
  team_id = (await session.execute(text("SELECT team_id FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
  members = (await session.execute(text("SELECT user_id, role, source FROM company_members WHERE company_id = :c"), {"c": company_id})).all()
  return Created(company_id, team_id, {m.user_id: {"role": m.role, "source": m.source} for m in members})


async def _create_company_as(session: AsyncSession, user_id: UUID, team_id: UUID) -> Created:
  try:
    async with as_user(session, user_id):
      company_id = await create_company_with_owner(session, user_id, "Klient AB", "aktiebolag", False, team_id)
  except CompanyCreationRefused as e:
    return Created(sqlstate=e.sqlstate, message=str(e))
  return await _persisted(session, company_id)


async def _create_company_for_user(session: AsyncSession, user_id: UUID, team_id: UUID | None) -> Created:
  try:
    company_id = await create_company_for_user(session, user_id, "Klient AB", "aktiebolag", team_id)
  except CompanyCreationRefused as e:
    return Created(sqlstate=e.sqlstate, message=str(e))
  return await _persisted(session, company_id)


class TestCreateCompanyWithOwnerByraAdminGate:
  async def test_rejects_a_plain_byra_member_with_42501(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")
    consultant = await insert_user(session)
    await _insert_team_member(session, byra_team, consultant, "member")

    result = await _create_company_as(session, consultant, byra_team)

    assert result.sqlstate == "42501"
    assert result.message is not None and "owners and admins" in result.message

  async def test_lets_a_byra_admin_create_a_client_company_bound_to_the_byra_team(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")
    admin = await insert_user(session)
    await _insert_team_member(session, byra_team, admin, "admin")

    result = await _create_company_as(session, admin, byra_team)
    assert result.company_id is not None
    assert result.company_team_id == byra_team
    # The creating consultant holds the reserved company owner role.
    assert result.member_roles[admin]["role"] == "owner"
    # Team sync granted the byrå owner access too (source='team').
    assert result.member_roles[byra_owner] == {"role": "admin", "source": "team"}

  async def test_lets_the_byra_owner_create_a_client_company(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")

    result = await _create_company_as(session, byra_owner, byra_team)
    assert result.company_id is not None

  async def test_keeps_personal_team_creation_working_for_its_member(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    personal_team = await _insert_team(session, user, "personal")

    result = await _create_company_as(session, user, personal_team)
    assert result.company_id is not None
    assert result.company_team_id == personal_team

  async def test_still_rejects_a_complete_non_member_with_42501(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")
    outsider = await insert_user(session)

    result = await _create_company_as(session, outsider, byra_team)

    assert result.sqlstate == "42501"
    assert result.message is not None and "Not a member of team" in result.message


class TestCreateCompanyForUserByraAdminGate:
  async def test_rejects_a_plain_byra_member_with_42501(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")
    consultant = await insert_user(session)
    await _insert_team_member(session, byra_team, consultant, "member")

    result = await _create_company_for_user(session, consultant, byra_team)

    assert result.sqlstate == "42501"
    assert result.message is not None and "owners and admins" in result.message

  async def test_lets_a_byra_admin_create_a_client_company_bound_to_the_byra_team(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")
    admin = await insert_user(session)
    await _insert_team_member(session, byra_team, admin, "admin")

    result = await _create_company_for_user(session, admin, byra_team)
    assert result.company_id is not None
    assert result.company_team_id == byra_team
    # The creating consultant holds the reserved company owner role.
    assert result.member_roles[admin]["role"] == "owner"

  async def test_lets_the_byra_owner_create_a_client_company(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")

    result = await _create_company_for_user(session, byra_owner, byra_team)
    assert result.company_id is not None

  async def test_keeps_personal_team_creation_working_for_its_member(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    personal_team = await _insert_team(session, user, "personal")

    result = await _create_company_for_user(session, user, personal_team)
    assert result.company_id is not None
    assert result.company_team_id == personal_team

  async def test_still_rejects_a_complete_non_member_with_42501(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await _insert_team(session, byra_owner, "byra")
    outsider = await insert_user(session)

    result = await _create_company_for_user(session, outsider, byra_team)

    assert result.sqlstate == "42501"
    assert result.message is not None and "Not a member of team" in result.message
