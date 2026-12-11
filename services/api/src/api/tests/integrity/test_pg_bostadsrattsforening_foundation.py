"""Port of tests/pg/bostadsrattsforening-foundation.pg.test.ts: migrations 20261027180101 (foundation) and 20261027180103
(VALIDATE).

The SQL helpers the TS called are Python in Fortknox: supported_entity_types() is api.companies.entity_type.ENTITY_TYPES
(the list create_company_for_user checks), result_closing_account() is result_closing_accounts()["closing"],
create_company_for_user and seed_chart_of_accounts are the services of the same name. Brf reaches ENTITY_TYPES with
tenancy.delta.07 (src/lib/company/entity-type.ts), its legal-form profile with the same chunk's forms/index.ts, and its
seed with ledger.delta.02 (function:seed_chart_of_accounts): those cases are held behind the pin until then.
"""

from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.companies.create_company import create_company_for_user
from api.companies.entity_type import ENTITY_TYPES, result_closing_accounts
from api.tests.fixtures.pg import insert_company, insert_user, refused, scalar
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENTITY_TYPE_LIST = behind_pin("files", "src/lib/company/entity-type.ts", "ENTITY_TYPES gains bostadsrattsforening")
LEGAL_FORM_PROFILE = behind_pin("files", "src/lib/company/forms/index.ts", "LEGAL_FORMS gains SE_BOSTADSRATTSFORENING")
BRF_SEED = behind_pin("db_objects", "function:seed_chart_of_accounts", "the bostadsrattsforening seed of 20261027180101")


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
    text("""
      SELECT account_number, account_name, account_type, sru_code FROM chart_of_accounts
      WHERE company_id = :c ORDER BY account_number
    """),
    {"c": company_id},
  )
  return [dict(r._mapping) for r in rows]


class TestDatabaseContract:
  async def test_accepts_the_form_in_every_entity_type_constraint_validated(self, session: AsyncSession) -> None:
    assert "bostadsrattsforening" in await constraint_def(session, "companies", "companies_entity_type_check")
    assert "bostadsrattsforening" in await constraint_def(session, "company_settings", "company_settings_entity_type_check")
    assert "bostadsrattsforening" in await constraint_def(session, "booking_template_library", "booking_template_library_entity_type_check")
    validated = (
      await session.execute(
        text("""
          SELECT convalidated FROM pg_constraint
          WHERE conname IN ('companies_entity_type_check', 'company_settings_entity_type_check',
                            'booking_template_library_entity_type_check')
        """)
      )
    ).scalars()
    rows = list(validated)
    assert len(rows) == 3
    assert all(rows)

  @ENTITY_TYPE_LIST
  @LEGAL_FORM_PROFILE
  async def test_lists_the_form_last_in_supported_entity_types_and_closes_its_result_to_2099(self) -> None:
    assert ENTITY_TYPES[-1] == "bostadsrattsforening"
    assert result_closing_accounts("bostadsrattsforening")["closing"] == "2099"  # type: ignore[arg-type]

  async def test_still_rejects_an_unsupported_legal_form(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with refused(session) as refusal:
      await session.execute(
        text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Samfälligheten', 'samfallighetsforening', :u)"),
        {"id": uuid4(), "u": user_id},
      )
    assert refusal.sqlstate == "23514"


class TestCompanyCreation:
  @ENTITY_TYPE_LIST
  async def test_creates_the_company_through_the_shared_rpc(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await create_company_for_user(session, user_id, "Brf Sjöutsikten", "bostadsrattsforening", None)
    assert await scalar(session, "SELECT entity_type FROM companies WHERE id = :c", c=company_id) == "bostadsrattsforening"


class TestChartSeed:
  @BRF_SEED
  async def test_seeds_insatser_the_fond_for_yttre_underhall_the_result_pair_member_settlement_and_the_inre_fond(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type="bostadsrattsforening", name="Brf Hamnen")
    await seed_chart_of_accounts(session, company_id, "bostadsrattsforening")
    by_number = {row["account_number"]: row for row in await accounts(session, company_id)}

    assert by_number.get("2083") == {"account_number": "2083", "account_name": "Insatser", "account_type": "equity", "sru_code": "7301"}
    assert by_number.get("2088") == {
      "account_number": "2088",
      "account_name": "Fond för yttre underhåll",
      "account_type": "equity",
      "sru_code": "7301",
    }
    assert by_number["2091"]["sru_code"] == "7302"
    assert by_number["2099"]["sru_code"] == "7302"
    assert by_number["2890"]["account_type"] == "liability"
    assert by_number.get("2892") == {
      "account_number": "2892",
      "account_name": "Inre reparationsfond/underhållsfond",
      "account_type": "liability",
      "sru_code": "7369",
    }
    for present in ("1930", "7010", "7210", "7510", "8410"):
      assert present in by_number
    for absent in ("2010", "2081", "2084", "2086", "2893", "3901"):
      assert absent not in by_number

  @pytest.mark.parametrize(
    ("entity_type", "present", "absent"),
    [
      ("aktiebolag", ("2081", "2091", "2099", "2893"), ("2083", "2088", "2892")),
      ("ekonomisk_forening", ("2083", "2084", "2086", "2890", "3901"), ("2088", "2892")),
    ],
  )
  async def test_does_not_change_the_seed(self, session: AsyncSession, entity_type: str, present: tuple[str, ...], absent: tuple[str, ...]) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id, entity_type=entity_type)
    await seed_chart_of_accounts(session, company_id, entity_type)
    rows = await accounts(session, company_id)
    numbers = {row["account_number"] for row in rows}
    for account in present:
      assert account in numbers
    for account in absent:
      assert account not in numbers
    if entity_type == "ekonomisk_forening":
      assert next(row["account_name"] for row in rows if row["account_number"] == "2083") == "Medlemsinsatser"
