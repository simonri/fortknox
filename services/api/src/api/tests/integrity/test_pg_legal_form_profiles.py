"""Port of tests/pg/legal-form-profiles.pg.test.ts: the legal-form profiles (api.companies.forms) and the SQL side agree.

supported_entity_types() and result_closing_account() are python_service helpers with no SQL function in Fortknox
(ENTITY_TYPES and result_closing_accounts carry them), so the first two cases create Accounted's head definitions
(docs/port/schema/accounted_public_schema.sql) inside the test's transaction and hold the Python against them. The
third runs per form against the Python port of seed_chart_of_accounts (api.accounts.chart_seed): the seeded chart
carries the profile's closing and owner settlement accounts. Its bostadsrattsforening run is a strict xfail until
ledger.delta.02 ports the head seed's branch for that form (the 2890 settlement account).
"""

import re
from functools import cache
from pathlib import Path

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.companies.entity_type import ENTITY_TYPES, legal_form_profile, result_closing_accounts
from api.tests.fixtures.pg import insert_company, insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEAD_SCHEMA = Path(__file__).resolve().parents[6] / "docs/port/schema/accounted_public_schema.sql"


@cache
def head_function(name: str) -> str:
  m = re.search(rf"^CREATE FUNCTION public\.{name}\(.*?^\$\$;$", HEAD_SCHEMA.read_text(), re.M | re.S)
  assert m, f"{name} is not in the head schema"
  return m.group(0)


async def create_head_function(session: AsyncSession, name: str) -> None:
  await session.execute(text(f"DROP FUNCTION IF EXISTS public.{name}"))
  await session.execute(text(head_function(name)))


async def account_numbers(session: AsyncSession, company_id: object) -> list[str]:
  rows = await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"), {"c": company_id})
  return [r[0] for r in rows]


class TestLegalFormProfilesSqlAgreesWithTheRegistry:
  async def test_supported_entity_types_lists_exactly_the_forms_that_have_a_profile(self, session: AsyncSession) -> None:
    await create_head_function(session, "supported_entity_types")
    assert await scalar(session, "SELECT public.supported_entity_types()") == list(ENTITY_TYPES)

  async def test_result_closing_account_is_each_profiles_closing_account(self, session: AsyncSession) -> None:
    await create_head_function(session, "result_closing_account")
    for form in ENTITY_TYPES:
      account = await scalar(session, "SELECT public.result_closing_account(CAST(:f AS text))", f=form)
      assert account == legal_form_profile(form).equity.closing, form
      assert result_closing_accounts(form)["closing"] == account, form

  @pytest.mark.parametrize(
    "form",
    [
      pytest.param(form, marks=pytest.mark.xfail(strict=True, reason="ledger.delta.02 brings seed_chart_of_accounts' bostadsrattsforening branch (2890)"))
      if form == "bostadsrattsforening"
      else form
      for form in ENTITY_TYPES
    ],
  )
  async def test_the_seeded_chart_carries_the_profiles_closing_and_settlement_accounts(self, session: AsyncSession, form: str) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type=form, name=f"Profile {form}")
    await seed_chart_of_accounts(session, company_id, form)
    numbers = await account_numbers(session, company_id)
    equity = legal_form_profile(form).equity  # type: ignore[arg-type]
    for expected in {equity.closing, equity.settlement.withdrawal, equity.settlement.contribution}:
      assert expected in numbers, f"{form}: {expected} missing from the seeded chart"
