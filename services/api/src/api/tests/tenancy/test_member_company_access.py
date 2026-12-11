"""Port of src/lib/company/__tests__/member-company-access.test.ts (api.companies.member_company_access), against real
Postgres: the queued mock's rows are seeded, and its filter checks become companies the filter must leave out (another
team's, an archived one)."""

from typing import Any
from uuid import UUID

import pytest
from api.common.zod import parse, safe_parse
from api.companies.member_company_access import ChosenCompanyIds, filter_team_client_company_ids
from api.models.user import User
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession


def uuid(n: int) -> str:
  return f"00000000-0000-4000-8000-{n:012d}"


class TestChosenCompanyIdsSchema:
  def test_drops_duplicates_and_keeps_the_order(self) -> None:
    assert parse(ChosenCompanyIds, [uuid(2), uuid(1), uuid(2)]) == [uuid(2), uuid(1)]

  def test_refuses_an_empty_choice_and_non_uuid_ids(self) -> None:
    assert safe_parse(ChosenCompanyIds, []).success is False
    assert safe_parse(ChosenCompanyIds, ["co-1"]).success is False


@pytest.mark.asyncio
class TestFilterTeamClientCompanyIds:
  async def client(self, session: AsyncSession, user: User, team: UUID | None, *, archived: bool = False) -> str:
    company = await make_company(session, user, team_id=team, active=False)
    if archived:
      await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})
    return str(company)

  async def test_keeps_only_the_team_clients_in_input_order(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user, kind="byra")
    other_team = await new_team(session, user, kind="byra")
    first = await self.client(session, user, team)
    third = await self.client(session, user, team)
    elsewhere = await self.client(session, user, other_team)
    archived = await self.client(session, user, team, archived=True)
    assert await filter_team_client_company_ids(session, team, [first, elsewhere, archived, third]) == [first, third]

  async def test_splits_a_long_choice_into_several_in_filters(self, session: AsyncSession, user: User) -> None:
    team = await new_team(session, user, kind="byra")
    ids = [await self.client(session, user, team) for _ in range(160)]
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      if "FROM companies" in statement:
        statements.append(statement)

    engine = session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", record)
    try:
      assert await filter_team_client_company_ids(session, team, ids) == ids
    finally:
      event.remove(engine, "before_cursor_execute", record)
    assert len(statements) == 2

  async def test_throws_on_a_read_error_instead_of_reporting_the_ids_as_foreign(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_: Any, **__: Any) -> Any:
      raise OperationalError("SELECT", {}, Exception("boom"))

    monkeypatch.setattr(session, "execute", failing)
    with pytest.raises(OperationalError):
      await filter_team_client_company_ids(session, "team-1", [uuid(1)])
