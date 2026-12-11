"""Port of tests/pg/ekonomisk-forening-foundation.pg.test.ts.

The SQL helpers the TS called are Python in Fortknox: supported_entity_types() is api.companies.entity_type.ENTITY_TYPES
(the list create_company_for_user checks), create_company_for_user and seed_chart_of_accounts are the services of the
same name. At the pin the list also carries bostadsrattsforening, which reaches ENTITY_TYPES with tenancy.delta.07
(src/lib/company/entity-type.ts): that case is held behind the pin until then.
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


async def accounts(session: AsyncSession, company_id: UUID) -> list[dict[str, str | None]]:
  rows = await session.execute(
    text("SELECT account_number, account_name, sru_code FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number"),
    {"c": company_id},
  )
  return [dict(r._mapping) for r in rows]


class TestDatabaseContract:
  async def test_accepts_the_form_in_every_entity_type_constraint(self, session: AsyncSession) -> None:
    assert "ekonomisk_forening" in await constraint_def(session, "companies", "companies_entity_type_check")
    assert "ekonomisk_forening" in await constraint_def(session, "company_settings", "company_settings_entity_type_check")
    assert "ekonomisk_forening" in await constraint_def(session, "booking_template_library", "booking_template_library_entity_type_check")

  async def test_validates_the_re_added_checks_in_the_follow_up_migration(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT conname, convalidated FROM pg_constraint
         WHERE conname IN ('companies_entity_type_check', 'company_settings_entity_type_check',
                           'booking_template_library_entity_type_check')
         ORDER BY conname
      """)
    )
    found = list(rows)
    assert [row.conname for row in found] == [
      "booking_template_library_entity_type_check",
      "companies_entity_type_check",
      "company_settings_entity_type_check",
    ]
    assert all(row.convalidated for row in found)

  @ENTITY_TYPE_LIST
  async def test_keeps_one_exhaustive_allow_list_for_all_creation_rpcs(self) -> None:
    assert list(ENTITY_TYPES) == ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]

  async def test_still_rejects_an_unsupported_legal_form(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with refused(session) as refusal:
      await session.execute(
        text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'HB', 'handelsbolag', :u)"),
        {"id": uuid4(), "u": user_id},
      )
    assert refusal.sqlstate == "23514"


class TestCompanyCreation:
  async def test_creates_the_company_through_the_shared_rpc_and_seeds_its_cash_account(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await create_company_for_user(session, user_id, "Testkooperativet", "ekonomisk_forening", None)
    assert await scalar(session, "SELECT entity_type FROM companies WHERE id = :c", c=company_id) == "ekonomisk_forening"
    cash = await scalar(
      session,
      "SELECT count(*)::int FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930' AND is_primary",
      c=company_id,
    )
    assert cash == 1

  async def test_keeps_unsupported_forms_outside_the_creation_rpc(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    with pytest.raises(CompanyCreationRefused, match="Invalid entity_type: handelsbolag"):
      await create_company_for_user(session, user_id, "HB", "handelsbolag", None)


class TestChartSeed:
  async def test_seeds_member_capital_ink2_result_equity_and_ordinary_member_settlement(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type="ekonomisk_forening", name="Testkooperativet")
    await seed_chart_of_accounts(session, company_id, "ekonomisk_forening")
    by_number = {row["account_number"]: row for row in await accounts(session, company_id)}

    for present in ("2083", "2084", "2086", "2091", "2099", "2890", "3901", "7010", "7210", "7510"):
      assert present in by_number
    for absent in ("2010", "2013", "2018", "2067", "2068", "2069", "2081", "2893"):
      assert absent not in by_number
    assert by_number.get("2083") == {"account_number": "2083", "account_name": "Medlemsinsatser", "sru_code": "7301"}
    assert by_number.get("2084") == {"account_number": "2084", "account_name": "Förlagsinsatser", "sru_code": "7301"}
    assert by_number.get("2086") == {"account_number": "2086", "account_name": "Reservfond", "sru_code": "7301"}
    assert by_number["2099"]["sru_code"] == "7302"
    assert by_number["2890"]["sru_code"] == "7369"
    assert by_number.get("3901") == {"account_number": "3901", "account_name": "Medlemsavgifter", "sru_code": "7413"}

  @pytest.mark.parametrize(
    ("entity_type", "present", "absent"),
    [
      ("enskild_firma", ("2010", "2013", "2018"), ("2081", "2083", "2890", "2893")),
      ("aktiebolag", ("2081", "2091", "2099", "2893"), ("2013", "2083", "2890", "3901")),
      ("ideell_forening", ("2067", "2068", "2069", "2890"), ("2081", "2083", "2099", "2893")),
    ],
  )
  async def test_does_not_change_the_seed(self, session: AsyncSession, entity_type: str, present: tuple[str, ...], absent: tuple[str, ...]) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type=entity_type)
    await seed_chart_of_accounts(session, company_id, entity_type)
    numbers = {row["account_number"] for row in await accounts(session, company_id)}
    for account in present:
      assert account in numbers
    for account in absent:
      assert account not in numbers
