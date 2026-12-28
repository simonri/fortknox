"""The K3 punkt 18.7 model of a company (src/lib/bokslut/assets/development-model.ts), which Accounted tests through its
route (tests/tenancy/test_company_policy_routes.py) and its RPC (tests/integrity/test_pg_development_expenditure_model.py)."""

from datetime import date
from uuid import UUID

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.closing.development_model import DevelopmentModelRefusedError, get_development_model, set_development_model
from api.tests.assets.pg_assets import run
from api.tests.fixtures.pg import Seeded, insert_company, insert_user, scalar, seed_company
from api.tests.integrity.test_pg_development_expenditure_model import insert_intangible, k3_company, k3_next_year, model_audit
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def chosen(session: AsyncSession, company_id: UUID) -> str | None:
  return await scalar(session, "SELECT development_expenditure_model FROM companies WHERE id = :c", c=company_id)


class TestTheFramework:
  async def test_is_k3_when_an_open_year_is(self, session: AsyncSession) -> None:
    following, year = await k3_next_year(session)
    assert await get_development_model(session, following.company_id) == {"model": None, "framework": "k3"}
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=year)
    assert (await get_development_model(session, following.company_id))["framework"] == "k2"

  async def test_is_the_company_setting_before_the_first_year(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    company = await insert_company(session, user)
    assert (await get_development_model(session, company))["framework"] == "k2"
    await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=company)
    assert (await get_development_model(session, company))["framework"] == "k3"
    assert await set_development_model(session, company, "expense", user_id=user) == "expense"
    assert await get_development_model(session, company) == {"model": "expense", "framework": "k3"}


class TestSet:
  async def capitalising(self, session: AsyncSession) -> Seeded:
    seed = await k3_company(session)
    await set_development_model(session, seed.company_id, "capitalise", user_id=seed.user_id)
    return seed

  async def test_refuses_a_k2_company(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    with pytest.raises(DevelopmentModelRefusedError) as refused:
      await set_development_model(session, seed.company_id, "capitalise", dry_run=True)
    assert refused.value.reason == "not_k3"

  async def test_refuses_leaving_capitalised_own_development_behind(self, session: AsyncSession) -> None:
    seed = await self.capitalising(session)
    asset = await insert_intangible(session, seed, "1010", True)
    with pytest.raises(DevelopmentModelRefusedError) as refused:
      await set_development_model(session, seed.company_id, "expense", user_id=seed.user_id)
    assert refused.value.reason == "capitalised_assets"
    assert await chosen(session, seed.company_id) == "capitalise"
    await run(session, "UPDATE assets SET disposed_at = :d, disposed_proceeds = 0 WHERE id = :a", d=date(2026, 6, 30), a=asset)
    assert await set_development_model(session, seed.company_id, "expense", user_id=seed.user_id) == "expense"

  async def test_a_dry_run_and_a_model_that_stands_write_nothing(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    assert await set_development_model(session, seed.company_id, "capitalise", dry_run=True) == "capitalise"
    assert await chosen(session, seed.company_id) is None
    await set_development_model(session, seed.company_id, "capitalise", user_id=seed.user_id)
    await set_development_model(session, seed.company_id, "capitalise", user_id=seed.user_id)
    assert len(await model_audit(session, seed.company_id)) == 1

  async def test_records_the_credential_of_the_surrounding_actor(self, session: AsyncSession) -> None:
    seed = await k3_company(session)
    await run_with_actor(
      CommitActor(type="api_key", label="Nyckel"), lambda: set_development_model(session, seed.company_id, "capitalise", user_id=seed.user_id)
    )
    audited = (await model_audit(session, seed.company_id))[0]
    assert (audited["user_id"], audited["actor_type"], audited["actor_label"]) == (seed.user_id, "api_key", "Nyckel")
    # The named actor is the change's alone.
    assert await scalar(session, "SELECT app.actor_label()") is None
