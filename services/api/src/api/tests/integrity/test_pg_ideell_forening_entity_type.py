"""Port of tests/pg/ideell-forening-entity-type.pg.test.ts.

The SQL helpers the TS called are Python in Fortknox: supported_entity_types() is api.companies.entity_type.ENTITY_TYPES,
create_company_for_user and seed_chart_of_accounts are the services of the same name. The list gains
bostadsrattsforening with tenancy.delta.07 (src/lib/company/entity-type.ts): that case is held behind the pin until then.
"""

from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.companies.create_company import CompanyCreationRefused, create_company_for_user
from api.companies.entity_type import ENTITY_TYPES
from api.tests.fixtures.pg import insert_company, insert_user, refused, scalar
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENTITY_TYPE_LIST = behind_pin("files", "src/lib/company/entity-type.ts", "ENTITY_TYPES gains bostadsrattsforening")


async def constraint_def(session: AsyncSession, table: str, name: str) -> str:
  return (
    await scalar(
      session,
      """
      SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
      WHERE t.relname = :t AND c.conname = :n
      """,
      t=table,
      n=name,
    )
    or ""
  )


async def account_numbers(session: AsyncSession, company_id: UUID) -> list[str]:
  rows = await session.execute(text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"), {"c": company_id})
  return [row.account_number for row in rows]


class TestCheckConstraints:
  async def test_companies_company_settings_and_booking_template_library_accept_the_value(self, session: AsyncSession) -> None:
    assert "ideell_forening" in await constraint_def(session, "companies", "companies_entity_type_check")
    assert "ideell_forening" in await constraint_def(session, "company_settings", "company_settings_entity_type_check")
    assert "ideell_forening" in await constraint_def(session, "booking_template_library", "booking_template_library_entity_type_check")

  async def test_still_rejects_an_unknown_form_on_companies(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with refused(session) as refusal:
      await session.execute(
        text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'HB', 'handelsbolag', :u)"),
        {"id": uuid4(), "u": user_id},
      )
    assert refusal.sqlstate == "23514"

  @ENTITY_TYPE_LIST
  async def test_supported_entity_types_is_the_list_the_rpcs_validate_against(self) -> None:
    assert list(ENTITY_TYPES) == ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]


class TestCreateCompanyForUser:
  async def test_creates_a_forening_and_seeds_its_1930_cash_account(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await create_company_for_user(session, user_id, "SS Testklubb", "ideell_forening", None)
    assert await scalar(session, "SELECT entity_type FROM companies WHERE id = :c", c=company_id) == "ideell_forening"
    cash = await scalar(
      session,
      "SELECT count(*)::int FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930' AND is_primary",
      c=company_id,
    )
    assert cash == 1

  async def test_rejects_an_unknown_form_with_the_rpc_message_not_a_constraint_error(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    with pytest.raises(CompanyCreationRefused, match="Invalid entity_type: handelsbolag"):
      await create_company_for_user(session, user_id, "HB", "handelsbolag", None)


class TestSeedChartOfAccounts:
  async def test_seeds_the_2060_series_equity_block_and_2890_and_no_owner_or_ab_accounts(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type="ideell_forening", name="IF")
    await seed_chart_of_accounts(session, company_id, "ideell_forening")
    numbers = await account_numbers(session, company_id)

    for expected in ("2067", "2068", "2069", "2890", "1930", "2440", "3100", "6991"):
      assert expected in numbers
    for absent in ("2010", "2013", "2018", "2081", "2091", "2099", "2893", "7010", "7210", "7510"):
      assert absent not in numbers

    rows = await session.execute(
      text("""
        SELECT account_number, account_name, sru_code FROM chart_of_accounts
         WHERE company_id = :c AND account_number IN ('2069', '2890') ORDER BY account_number
      """),
      {"c": company_id},
    )
    assert [dict(row._mapping) for row in rows] == [
      {"account_number": "2069", "account_name": "Årets resultat", "sru_code": None},
      {"account_number": "2890", "account_name": "Övriga kortfristiga skulder", "sru_code": None},
    ]

  async def test_leaves_the_aktiebolag_seed_unchanged(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type="aktiebolag")
    await seed_chart_of_accounts(session, company_id, "aktiebolag")
    numbers = await account_numbers(session, company_id)
    for expected in ("2081", "2091", "2099", "2893", "7010", "7210", "7510"):
      assert expected in numbers
    for absent in ("2067", "2068", "2069", "2890"):
      assert absent not in numbers
