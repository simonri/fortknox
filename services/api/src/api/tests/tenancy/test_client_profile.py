"""The byrå's client-profile choice (api.companies.client_profile, api.companies.profiles), ported early by
tenancy.delta.01. Not ports of a TS test file: lib/company/__tests__/client-profile.test.ts and
lib/modules/__tests__/profiles.test.ts come with the chunks that own those rows; these pin what the invite routes use.
"""

from uuid import UUID

import pytest
from api.companies import client_profile
from api.companies.profiles import PROFILE_IDS, STANDARD_PROFILE_ID, get_profile, is_profile_id, latest_profile
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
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
