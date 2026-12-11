"""Port of src/lib/company/__tests__/default-team.test.ts (api.companies.default_team), against real Postgres.

The TS pinned the PostgREST chain; here the teams are seeded and the pick is read back. Its second case (the embed
must select every column it orders by, or every lookup failed with 42703) becomes the order itself: a tie on
created_at resolves to the lower id.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies.default_team import default_team_for_new_company
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import new_team
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TEAM_A = UUID("44444444-4444-4444-8444-444444444444")
TEAM_B = UUID("55555555-5555-4555-8555-555555555555")


async def team(session: AsyncSession, owner: UUID, kind: str, created_at: str) -> UUID:
  made = await new_team(session, owner, kind=kind)
  await session.execute(text("UPDATE teams SET created_at = :at WHERE id = :t"), {"at": datetime.fromisoformat(created_at), "t": made})
  return made


class TestDefaultTeamForNewCompany:
  async def test_reads_the_owners_personal_team_as_ensure_user_team_picks_it_earliest_created_then_lowest_id(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    await team(session, owner, "byra", "2026-01-01T00:00:00Z")
    earliest = await team(session, owner, "personal", "2026-02-01T00:00:00Z")
    await team(session, owner, "personal", "2026-03-01T00:00:00Z")
    assert await default_team_for_new_company(session, owner) == earliest

  async def test_breaks_a_tie_on_created_at_by_the_lowest_team_id(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    for team_id in (TEAM_B, TEAM_A):
      await session.execute(
        text("INSERT INTO teams (id, name, created_by, kind, created_at) VALUES (:id, 'Personal', :u, 'personal', '2026-02-01T00:00:00Z')"),
        {"id": team_id, "u": owner},
      )
      await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": owner})
    assert await default_team_for_new_company(session, owner) == TEAM_A

  async def test_answers_null_when_the_owner_has_no_personal_team(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    await team(session, owner, "byra", "2026-01-01T00:00:00Z")
    assert await default_team_for_new_company(session, owner) is None

  async def test_throws_company_create_failed_when_the_lookup_fails_never_an_answer_of_no_team(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    owner = await insert_user(session)

    async def failing(*_: Any, **__: Any) -> Any:
      raise ProgrammingError("SELECT", {}, Exception("column team_members_teams_1.id does not exist"))

    monkeypatch.setattr(session, "execute", failing)
    with pytest.raises(Exception) as raised:
      await default_team_for_new_company(session, owner)
    assert getattr(raised.value, "code", None) == "COMPANY_CREATE_FAILED"
    assert "column team_members_teams_1.id does not exist" in str(raised.value)
