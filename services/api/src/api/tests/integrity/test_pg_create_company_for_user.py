"""Port of tests/pg/create-company-for-user.pg.test.ts (migration 20260825120000): the service-path twin of
create_company_with_owner used by the MCP tool gnubok_create_company and POST /api/v1/companies.

create_company_for_user is Python in api.companies.create_company (tenancy.api.03); refusals raise
CompanyCreationRefused with the plpgsql SQLSTATE.

- run: the creation rows (company, owner membership, 1930 cash account, active-company preference, trial grants), the
  unknown owner (23503), the foreign team (42501), and the entity-type / empty-name refusals.
- needs_stub: "runs the whole creation core under the real service_role, including the BAS chart seed" reaches the
  ledger chart seed (api.accounts.service.seed_chart_of_accounts). Fortknox has no service_role (PLAN 4.1 step 4), so
  the case is the creation followed by the seed on the server path.
- dropped (2 cases): "refuses an authenticated caller even for their own user id" and "refuses an anon caller"
  asserted the EXECUTE grant (42501 for the authenticated/anon roles). Fortknox has no client database role; the
  function is a Python service only the server paths (MCP, /api/v1) call with the key's owner (DECISIONS
  platform.tests.01).
"""

from uuid import UUID, uuid4

import pytest
from api.accounts import service as accounts_service
from api.companies.create_company import CompanyCreationRefused, create_company_for_user
from api.tests.fixtures.pg import insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestCreateCompanyForUser:
  async def test_creates_company_owner_membership_cash_account_and_preference_for_the_explicit_owner(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    name = f"Provisioned AB {str(uuid4())[:8]}"

    company_id = await create_company_for_user(session, user_id, name, "aktiebolag", None)
    assert isinstance(company_id, UUID)

    company = (await session.execute(text("SELECT name, entity_type, created_by, team_id FROM companies WHERE id = :c"), {"c": company_id})).one()
    assert (company.name, company.entity_type, company.created_by, company.team_id) == (name, "aktiebolag", user_id, None)

    role = (
      await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
    ).scalar_one()
    assert role == "owner"

    cash = (await session.execute(text("SELECT ledger_account, is_primary FROM cash_accounts WHERE company_id = :c"), {"c": company_id})).all()
    assert [tuple(r) for r in cash] == [("1930", True)]

    active = (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one()
    assert active == company_id

    # The trial trigger on companies covers this path like every other one.
    grants = (
      await session.execute(text("SELECT count(*)::int FROM capability_grants WHERE company_id = :c AND source = 'trial'"), {"c": company_id})
    ).scalar_one()
    assert grants > 0

  @pytest.mark.needs_stub("api.accounts.service.seed_chart_of_accounts")
  async def test_runs_the_whole_creation_core_on_the_server_path_including_the_bas_chart_seed(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await create_company_for_user(session, user_id, "Service AB", "aktiebolag", None)
    await accounts_service.seed_chart_of_accounts(session, company_id, "aktiebolag")
    count = (await session.execute(text("SELECT count(*)::int FROM chart_of_accounts WHERE company_id = :c"), {"c": company_id})).scalar_one()
    # The starter chart is a curated subset (41 accounts on CI), not the full BAS list.
    assert count > 0

  async def test_refuses_an_unknown_owner(self, session: AsyncSession) -> None:
    with pytest.raises(CompanyCreationRefused) as raised:
      await create_company_for_user(session, uuid4(), "Ghost AB", "aktiebolag", None)
    assert raised.value.sqlstate == "23503"

  async def test_refuses_a_team_the_owner_is_not_a_member_of(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    other = await insert_user(session)
    team_id = uuid4()
    await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:id, 'Other', :u)"), {"id": team_id, "u": other})
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": other})
    with pytest.raises(CompanyCreationRefused) as raised:
      await create_company_for_user(session, owner, "Wrong Team AB", "aktiebolag", team_id)
    assert raised.value.sqlstate == "42501"

  async def test_rejects_an_unsupported_entity_type_and_an_empty_name(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    with pytest.raises(CompanyCreationRefused, match="Invalid entity_type"):
      await create_company_for_user(session, user_id, "X HB", "handelsbolag", None)
    with pytest.raises(CompanyCreationRefused, match="p_name is required"):
      await create_company_for_user(session, user_id, "   ", "aktiebolag", None)
