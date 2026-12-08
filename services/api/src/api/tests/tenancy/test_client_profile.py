"""The byrå's client-profile choice (api.companies.client_profile, api.companies.profiles), ported early by
tenancy.delta.01. TestClientProfileLib ports lib/company/__tests__/client-profile.test.ts (tenancy.api.06) against real
Postgres; the other classes pin what the invite routes use, and lib/modules/__tests__/profiles.test.ts comes with the
chunk that owns it.
"""

from typing import Any
from uuid import UUID

import pytest
from api.companies import client_profile
from api.companies.profiles import PROFILE_IDS, STANDARD_PROFILE_ID, get_profile, is_profile_id, latest_profile
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestProfiles:
  def test_the_ids_in_the_order_a_picker_shows_them(self) -> None:
    assert PROFILE_IDS == (
      "sole-trader",
      "limited-company-no-employees",
      "limited-company-with-employees",
      "retail",
      "association",
      "standard",
    )
    assert STANDARD_PROFILE_ID == "standard"

  def test_is_profile_id(self) -> None:
    assert is_profile_id("retail")
    assert not is_profile_id("freelancer")
    assert not is_profile_id(None)

  def test_versions_and_names(self) -> None:
    assert latest_profile("association").version == 1
    assert latest_profile("association").name_sv == "Förening"
    assert get_profile("standard", 1) is not None
    assert get_profile("standard", 2) is None
    assert get_profile("freelancer") is None


async def client_company(session: AsyncSession, user: User, *, byra: bool = True) -> UUID:
  team = await new_team(session, user, kind="byra" if byra else "personal", role="admin")
  return await make_company(session, user, name="Klient AB", team_id=team)


class TestReadClientProfileChoice:
  async def test_preselects_standard_for_a_client_company_without_a_profile(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    choice = await client_profile.read_client_profile_choice(session, company, user.id)
    assert choice is not None
    assert (choice.current, choice.preselected) == (None, "standard")

  async def test_preselects_the_stored_profile_over_the_suggested_one(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    await session.execute(
      text("""
        UPDATE companies SET profile_id = 'retail', profile_version = 1,
          suggested_profile_id = 'sole-trader', suggested_profile_version = 1 WHERE id = :c
      """),
      {"c": company},
    )
    choice = await client_profile.read_client_profile_choice(session, company, user.id)
    assert choice is not None
    assert (choice.current, choice.preselected) == ("retail", "retail")

  async def test_none_for_a_company_that_is_not_on_a_byra_team(self, session: AsyncSession, user: User) -> None:
    assert await client_profile.read_client_profile_choice(session, await client_company(session, user, byra=False), user.id) is None
    assert await client_profile.read_client_profile_choice(session, await make_company(session, user), user.id) is None

  async def test_none_for_someone_outside_the_byra(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    assert await client_profile.read_client_profile_choice(session, company, await insert_user(session)) is None


class TestStoreAndPreparedProfile:
  async def test_stores_the_latest_version_and_shows_it_to_the_invited_client(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    assert await client_profile.store_client_profile(session, company, "association") is None
    row = (await session.execute(text("SELECT profile_id, profile_version FROM companies WHERE id = :c"), {"c": company})).one()
    assert (row.profile_id, row.profile_version) == ("association", 1)
    prepared = await client_profile.read_prepared_profile(session, company, user.id)
    assert prepared == client_profile.PreparedProfile(id="association", name="Association", name_sv="Förening")

  async def test_no_prepared_profile_for_an_invitation_from_outside_the_byra(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    await client_profile.store_client_profile(session, company, "retail")
    assert await client_profile.read_prepared_profile(session, company, await insert_user(session)) is None
    assert await client_profile.read_prepared_profile(session, company, None) is None


async def set_profile(session: AsyncSession, company: UUID, **columns: Any) -> None:
  assignments = ", ".join(f"{name} = :{name}" for name in columns)
  await session.execute(text(f"UPDATE companies SET {assignments} WHERE id = :c"), {**columns, "c": company})


def failing_company_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """A database without the profile columns yet: every read of companies fails."""
  execute = session.execute

  async def failing(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if "FROM companies" in str(statement):
      raise ProgrammingError(str(statement), {}, Exception("column companies.profile_id does not exist"))
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", failing)


class TestClientProfileLib:
  async def test_offers_the_choice_to_a_member_of_the_byra_team_the_company_is_on(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    await set_profile(session, company, suggested_profile_id="limited-company-no-employees", suggested_profile_version=1)
    assert await client_profile.read_client_profile_choice(session, company, user.id) == client_profile.ClientProfileChoice(
      current=None, preselected="limited-company-no-employees"
    )

  async def test_preselects_the_stored_profile_first_and_standard_for_a_company_from_before_profiles(self, session: AsyncSession, user: User) -> None:
    stored = await client_company(session, user)
    await set_profile(session, stored, profile_id="retail", profile_version=1, suggested_profile_id="sole-trader", suggested_profile_version=1)
    assert await client_profile.read_client_profile_choice(session, stored, user.id) == client_profile.ClientProfileChoice(
      current="retail", preselected="retail"
    )
    old = await client_company(session, user)
    assert await client_profile.read_client_profile_choice(session, old, user.id) == client_profile.ClientProfileChoice(
      current=None, preselected="standard"
    )

  async def test_offers_nothing_outside_a_byra_no_team_a_personal_team_or_a_user_outside_the_team(self, session: AsyncSession, user: User) -> None:
    assert await client_profile.read_client_profile_choice(session, await make_company(session, user), user.id) is None
    assert await client_profile.read_client_profile_choice(session, await client_company(session, user, byra=False), user.id) is None
    outsider = await insert_user(session)
    assert await client_profile.read_client_profile_choice(session, await client_company(session, user), outsider) is None

  async def test_offers_nothing_when_the_read_fails_as_on_a_database_without_the_columns_yet(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await client_company(session, user)
    failing_company_reads(session, monkeypatch)
    assert await client_profile.read_client_profile_choice(session, company, user.id) is None

  async def test_store_client_profile_writes_the_id_and_the_latest_version_on_the_company(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    other = await client_company(session, user)
    assert await client_profile.store_client_profile(session, company, "association") is None
    rows = (await session.execute(text("SELECT id, profile_id, profile_version FROM companies WHERE id IN (:c, :o)"), {"c": company, "o": other})).all()
    assert {r.id: (r.profile_id, r.profile_version) for r in rows} == {company: ("association", 1), other: (None, None)}

  async def test_read_prepared_profile_names_the_profile_when_a_member_of_the_byra_sent_the_invitation(self, session: AsyncSession, user: User) -> None:
    company = await client_company(session, user)
    await set_profile(session, company, profile_id="sole-trader", profile_version=1)
    assert await client_profile.read_prepared_profile(session, company, user.id) == client_profile.PreparedProfile(
      id="sole-trader", name="Sole trader", name_sv="Enskild firma"
    )

  async def test_read_prepared_profile_says_nothing_without_a_stored_profile_outside_a_byra_from_the_clients_own_people_or_on_a_failed_read(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    none = await client_company(session, user)
    assert await client_profile.read_prepared_profile(session, none, user.id) is None
    personal = await client_company(session, user, byra=False)
    await set_profile(session, personal, profile_id="retail", profile_version=1)
    assert await client_profile.read_prepared_profile(session, personal, user.id) is None
    client = await client_company(session, user)
    await set_profile(session, client, profile_id="retail", profile_version=1)
    assert await client_profile.read_prepared_profile(session, client, await insert_user(session)) is None
    assert await client_profile.read_prepared_profile(session, client, None) is None
    failing_company_reads(session, monkeypatch)
    assert await client_profile.read_prepared_profile(session, client, user.id) is None
