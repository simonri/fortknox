"""Port of tests/pg/ideell-forening-medlemsavgifter.pg.test.ts: an ideell förening's chart carries 3901 Medlemsavgifter
(migration 20261015180200), the account behind the first income post of its förenklat årsbokslut.

seed_chart_of_accounts is the Python service of the same name. The backfill is replayed as the TS replayed the migration
file, inside the test's rolled-back transaction: its data INSERT ... SELECT verbatim. The file's CREATE OR REPLACE of
seed_chart_of_accounts is not replayed (the TS put the current body back afterwards; in Fortknox the seed is Python).
"""

from typing import Literal
from uuid import UUID

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.tests.fixtures.pg import insert_company, insert_user, scalar, step
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SEED_3901 = behind_pin("db_objects", "function:seed_chart_of_accounts", "the ideell förening seed gains 3901 Medlemsavgifter")

BACKFILL = """
INSERT INTO public.chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group,
  account_type, normal_balance, plan_type, is_system_account, sru_code)
SELECT
  COALESCE(
    c.created_by,
    (SELECT a.user_id FROM public.chart_of_accounts a WHERE a.company_id = c.id ORDER BY a.created_at LIMIT 1)
  ),
  c.id, '3901', 'Medlemsavgifter', 3, '39', 'revenue', 'credit', 'k1', true, NULL
FROM public.companies c
WHERE c.entity_type = 'ideell_forening'
  AND EXISTS (SELECT 1 FROM public.chart_of_accounts a WHERE a.company_id = c.id)
  AND NOT EXISTS (
    SELECT 1 FROM public.chart_of_accounts a WHERE a.company_id = c.id AND a.account_number = '3901'
  )
  AND NOT EXISTS (
    SELECT 1 FROM public.company_migration_resets m WHERE m.source_company_id = c.id
  )
ON CONFLICT (company_id, account_number) DO NOTHING
"""


async def replay_migration(session: AsyncSession) -> None:
  await step(session, text(BACKFILL))


async def account(session: AsyncSession, company_id: UUID, number: str) -> dict[str, str | None] | None:
  row = (
    await session.execute(
      text("SELECT account_number, account_name, sru_code FROM chart_of_accounts WHERE company_id = :c AND account_number = :n"),
      {"c": company_id, "n": number},
    )
  ).first()
  return dict(row._mapping) if row else None


async def seeded(session: AsyncSession, entity_type: Literal["ideell_forening", "aktiebolag", "ekonomisk_forening"]) -> UUID:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await seed_chart_of_accounts(session, company_id, entity_type)
  return company_id


MEDLEMSAVGIFTER = {"account_number": "3901", "account_name": "Medlemsavgifter", "sru_code": None}


class TestSeed:
  @SEED_3901
  async def test_seeds_3901_for_a_new_ideell_forening_without_an_sru_code(self, session: AsyncSession) -> None:
    company_id = await seeded(session, "ideell_forening")
    assert await account(session, company_id, "3901") == MEDLEMSAVGIFTER

  async def test_keeps_the_ekonomisk_forening_3901_on_its_ink2r_code_and_gives_an_aktiebolag_none(self, session: AsyncSession) -> None:
    ekonomisk = await account(session, await seeded(session, "ekonomisk_forening"), "3901")
    assert ekonomisk is not None
    assert ekonomisk["sru_code"] == "7413"
    assert await account(session, await seeded(session, "aktiebolag"), "3901") is None


class TestBackfill:
  @SEED_3901
  async def test_adds_3901_to_an_existing_forening_that_lacks_it_and_leaves_everyone_else_as_they_are(self, session: AsyncSession) -> None:
    lacking = await seeded(session, "ideell_forening")
    await step(session, text("DELETE FROM chart_of_accounts WHERE company_id = :c AND account_number = '3901'"), {"c": lacking})
    own_account = await seeded(session, "ideell_forening")
    await step(
      session,
      text("UPDATE chart_of_accounts SET account_name = 'Egna medlemsintäkter' WHERE company_id = :c AND account_number = '3901'"),
      {"c": own_account},
    )
    aktiebolag = await seeded(session, "aktiebolag")
    user_id = await insert_user(session)
    empty_chart = await insert_company(session, user_id, entity_type="ideell_forening")

    await replay_migration(session)

    assert await account(session, lacking, "3901") == MEDLEMSAVGIFTER
    own = await account(session, own_account, "3901")
    assert own is not None
    assert own["account_name"] == "Egna medlemsintäkter"
    assert await account(session, aktiebolag, "3901") is None
    assert await account(session, empty_chart, "3901") is None

  async def test_is_safe_to_run_twice(self, session: AsyncSession) -> None:
    company_id = await seeded(session, "ideell_forening")
    await replay_migration(session)
    await replay_migration(session)
    assert await scalar(session, "SELECT count(*)::int FROM chart_of_accounts WHERE company_id = :c AND account_number = '3901'", c=company_id) == 1
