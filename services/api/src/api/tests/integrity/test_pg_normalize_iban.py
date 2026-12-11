"""Port of tests/pg/normalize-iban.pg.test.ts: in SQL the normalization of an IBAN is public.normalize_iban (kept,
sql_keep) and nothing else. A body that spells the expression by hand fails here, because two spellings is how the
same bank account read as two.

plan_cash_account_twins is a python_service RPC in Fortknox (api.cash_accounts.service, banking.api.05): the third
case reads the plan through it.
"""

import json
from uuid import uuid4

import pytest
from api.cash_accounts.service import plan_cash_account_twins
from api.tests.fixtures.pg import insert_cash_account, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IBAN = "SE4550000000058398257466"


class TestNormalizeIban:
  async def test_is_the_one_normalization_no_spaces_upper_case_blank_is_null(self, session: AsyncSession) -> None:
    row = (
      (
        await session.execute(
          text(r"""
          SELECT public.normalize_iban('se45 5000 0000') AS spaced,
                 public.normalize_iban(E'SE45\t5000\n') AS tabbed,
                 public.normalize_iban('   ') AS blank,
                 public.normalize_iban('') AS empty,
                 public.normalize_iban(NULL) AS absent
        """)
        )
      )
      .mappings()
      .one()
    )
    assert dict(row) == {"spaced": "SE4550000000", "tabbed": "SE455000", "blank": None, "empty": None, "absent": None}

  async def test_no_function_spells_the_expression_by_hand(self, session: AsyncSession) -> None:
    rows = (
      (
        await session.execute(
          text("""
          SELECT p.oid::regprocedure::text AS fn
          FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
          WHERE n.nspname = 'public'
            AND p.prokind = 'f'
            AND p.proname <> 'normalize_iban'
            AND pg_get_functiondef(p.oid) ~* :pattern
        """),
          {"pattern": r"regexp_replace\([^;]{0,40}iban"},
        )
      )
      .scalars()
      .all()
    )
    assert rows == []

  async def test_a_twin_plan_and_a_physical_key_read_through_it(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    primary = await insert_cash_account(session, company_id, "1930", is_primary=True)
    await session.execute(text("UPDATE cash_accounts SET iban = :iban WHERE id = :id"), {"id": primary, "iban": IBAN})
    other = await insert_cash_account(session, company_id, "1940")
    await session.execute(text("UPDATE cash_accounts SET iban = :iban WHERE id = :id"), {"id": other, "iban": str(uuid4())[:8]})
    await session.execute(text("UPDATE cash_accounts SET iban = :iban WHERE id = :id"), {"id": other, "iban": "se45 5000 0000 0583 9825 7466"})
    plan = await plan_cash_account_twins(session, company_id)
    assert f"{IBAN}:SEK" in json.dumps(plan, default=str)
