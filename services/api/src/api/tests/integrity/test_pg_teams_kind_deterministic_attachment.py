"""Port of tests/pg/teams-kind-deterministic-attachment.pg.test.ts.

1. teams.kind: default 'personal', CHECK ('personal' | 'byra').
2. ensure_user_team picks the user's PERSONAL team deterministically (api.teams.service.ensure_user_team, the port of
   the RPC; the caller is passed explicitly where the RPC read auth.uid()).
3. AFTER UPDATE OF role on team_members re-syncs team-sourced company_members roles; source='direct' rows are
   never touched; the company_members owner-only guard lets the cascade through (pg_trigger_depth() > 1).
4. teams.kind is ops-only on UPDATE; rename stays allowed.

Not here: "a plain team member cannot rename", which is an RLS policy (PLAN 4.1 step 4: a service-level check, and
Fortknox has no team rename service yet).
"""

from uuid import UUID, uuid4

import pytest
from api.teams.service import ensure_user_team
from api.tests.fixtures.pg import as_user, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_team(session: AsyncSession, created_by: UUID, *, kind: str = "personal", name: str = "Test Team") -> UUID:
  team_id = uuid4()
  await session.execute(
    text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, :name, :u, :kind)"), {"id": team_id, "name": name, "u": created_by, "kind": kind}
  )
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": created_by})
  return team_id


async def insert_team_member(session: AsyncSession, team_id: UUID, user_id: UUID, role: str = "member") -> None:
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": team_id, "u": user_id, "r": role})


async def insert_team_company(session: AsyncSession, created_by: UUID, team_id: UUID, name: str = "Client AB") -> UUID:
  company_id = uuid4()
  await session.execute(
    text("INSERT INTO companies (id, name, entity_type, created_by, team_id) VALUES (:id, :name, 'aktiebolag', :u, :t)"),
    {"id": company_id, "name": name, "u": created_by, "t": team_id},
  )
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')"), {"c": company_id, "u": created_by})
  return company_id


async def company_role(session: AsyncSession, company_id: UUID, user_id: UUID) -> tuple[str, str] | None:
  row = (
    await session.execute(text("SELECT role, source FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  ).one_or_none()
  return None if row is None else (row[0], row[1])


SET_ROLE = text("UPDATE team_members SET role = :r WHERE team_id = :t AND user_id = :u")


class TestTeamsKindColumn:
  async def test_defaults_to_personal_when_not_provided(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    team_id = uuid4()
    await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:id, 'Defaulted', :u)"), {"id": team_id, "u": user_id})
    assert await scalar(session, "SELECT kind FROM teams WHERE id = :id", id=team_id) == "personal"

  async def test_accepts_byra(self, session: AsyncSession) -> None:
    team_id = await insert_team(session, await insert_user(session), kind="byra")
    assert await scalar(session, "SELECT kind FROM teams WHERE id = :id", id=team_id) == "byra"

  async def test_rejects_unknown_kinds_via_check(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with refused(session) as refusal:
      await session.execute(text("INSERT INTO teams (id, name, created_by, kind) VALUES (:id, 'Bad Kind', :u, 'corporate')"), {"id": uuid4(), "u": user_id})
    assert refusal.sqlstate == "23514"


class TestEnsureUserTeamDeterminism:
  async def test_returns_the_personal_team_even_when_a_byra_membership_was_created_first(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await insert_team(session, byra_owner, kind="byra", name="Siffra")
    consultant = await insert_user(session)
    # The byrå membership row is inserted BEFORE the personal team exists, so a bare LIMIT 1 with no ORDER BY would
    # typically surface it first.
    await insert_team_member(session, byra_team, consultant, "member")
    personal_team = await insert_team(session, consultant, kind="personal")

    async with as_user(session, consultant):
      resolved = await ensure_user_team(session, consultant)
    assert resolved == personal_team
    assert resolved != byra_team

  async def test_a_byra_only_member_gets_a_fresh_personal_team_never_the_byra_team(self, session: AsyncSession) -> None:
    byra_owner = await insert_user(session)
    byra_team = await insert_team(session, byra_owner, kind="byra")
    consultant = await insert_user(session)
    await insert_team_member(session, byra_team, consultant, "member")

    async with as_user(session, consultant):
      team_id = await ensure_user_team(session, consultant)
      assert team_id != byra_team
      team = (await session.execute(text("SELECT name, kind FROM teams WHERE id = :id"), {"id": team_id})).one()
      assert (team.name, team.kind) == ("Personal", "personal")

  async def test_creates_a_personal_team_with_an_owner_membership_for_a_teamless_user(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)

    async with as_user(session, user_id):
      team_id = await ensure_user_team(session, user_id)
      role = await scalar(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user_id)
      assert role == "owner"
      # Idempotent: a second call returns the same team.
      assert await ensure_user_team(session, user_id) == team_id


class TestTeamRoleUpdateResync:
  async def _byra_with_client_company(self, session: AsyncSession) -> tuple[UUID, UUID, UUID]:
    byra_owner = await insert_user(session)
    byra_team = await insert_team(session, byra_owner, kind="byra")
    client = await insert_user(session)
    return byra_team, client, await insert_team_company(session, client, byra_team)

  async def test_promoting_member_to_admin_re_syncs_team_sourced_company_roles(self, session: AsyncSession) -> None:
    byra_team, _, company_id = await self._byra_with_client_company(session)
    consultant = await insert_user(session)
    await insert_team_member(session, byra_team, consultant, "member")
    assert await company_role(session, company_id, consultant) == ("member", "team")
    await session.execute(SET_ROLE, {"r": "admin", "t": byra_team, "u": consultant})
    assert await company_role(session, company_id, consultant) == ("admin", "team")

  async def test_demoting_admin_to_member_re_syncs_down(self, session: AsyncSession) -> None:
    """The security hole this closes."""
    byra_team, _, company_id = await self._byra_with_client_company(session)
    consultant = await insert_user(session)
    await insert_team_member(session, byra_team, consultant, "admin")
    assert await company_role(session, company_id, consultant) == ("admin", "team")
    await session.execute(SET_ROLE, {"r": "member", "t": byra_team, "u": consultant})
    assert await company_role(session, company_id, consultant) == ("member", "team")

  async def test_never_touches_source_direct_rows(self, session: AsyncSession) -> None:
    byra_team, client, _ = await self._byra_with_client_company(session)
    consultant = await insert_user(session)
    # A direct membership on a second team company, made before the consultant joins the team: the INSERT
    # sync's ON CONFLICT DO NOTHING keeps the direct row.
    direct_company = await insert_team_company(session, client, byra_team, "Direct Client AB")
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, 'member', 'direct')"), {"c": direct_company, "u": consultant}
    )
    await insert_team_member(session, byra_team, consultant, "member")
    await session.execute(SET_ROLE, {"r": "admin", "t": byra_team, "u": consultant})
    assert await company_role(session, direct_company, consultant) == ("member", "direct")

  async def test_a_team_admin_can_drive_the_cascade(self, session: AsyncSession) -> None:
    """The owner-only guard on company_members passes the trigger cascade through. The team admin joins after the
    company exists, so the INSERT sync makes them company admin (source team), not company owner: exactly the caller
    the owner-only role guard would refuse without the pg_trigger_depth() passthrough."""
    byra_team, _, company_id = await self._byra_with_client_company(session)
    team_admin = await insert_user(session)
    await insert_team_member(session, byra_team, team_admin, "admin")
    consultant = await insert_user(session)
    await insert_team_member(session, byra_team, consultant, "member")
    async with as_user(session, team_admin):
      updated = await session.execute(SET_ROLE, {"r": "admin", "t": byra_team, "u": consultant})
      assert updated.rowcount == 1
      assert await company_role(session, company_id, consultant) == ("admin", "team")


class TestTeamsKindOpsOnlyGuardAndRenamePath:
  async def test_team_owner_can_rename_the_team(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team_id = await insert_team(session, owner, kind="byra", name="Old Name")
    async with as_user(session, owner):
      renamed = await session.execute(text("UPDATE teams SET name = 'New Name' WHERE id = :id RETURNING name"), {"id": team_id})
      assert renamed.scalar_one() == "New Name"

  async def test_rejects_kind_changes_from_a_user_session_with_42501(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    team_id = await insert_team(session, owner, kind="personal")
    async with as_user(session, owner):
      async with refused(session, "ops-managed") as refusal:
        await session.execute(text("UPDATE teams SET kind = 'byra' WHERE id = :id"), {"id": team_id})
    assert refusal.sqlstate == "42501"

  async def test_allows_kind_changes_on_the_ops_path(self, session: AsyncSession) -> None:
    """No user context: a worker, script or ops session."""
    owner = await insert_user(session)
    team_id = await insert_team(session, owner, kind="personal")
    changed = await session.execute(text("UPDATE teams SET kind = 'byra' WHERE id = :id RETURNING kind"), {"id": team_id})
    assert changed.scalar_one() == "byra"
