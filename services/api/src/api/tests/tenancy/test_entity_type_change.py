"""correct_company_entity_type refuses while a budget has amounts on the chart it would replace (the case of
tests/pg/correct-company-entity-type.pg.test.ts added at the f55bc8614 pin, accounted#134; the RPC's +2 lines are
ported early by tenancy.delta.01, the rest of that pg test stays with tenancy.tests.02)."""

from uuid import UUID

import pytest
from api.companies.entity_type_change import correct_company_entity_type
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _seeded_account(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_system_account)
      VALUES (:u, :c, '3001', 'Försäljning inom Sverige, 25 % moms', 3, 'revenue', 'credit', true)
    """),
    {"u": user_id, "c": company_id},
  )


class TestBudgetAmountsBlockTheCorrection:
  async def test_refuses_while_a_budget_has_amounts_on_the_chart_that_would_be_replaced(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, entity_type="aktiebolag")
    await _seeded_account(session, company_id, user.id)
    fiscal_period_id = (
      await session.execute(
        text("""
          INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end)
          VALUES (:u, :c, '2026', '2026-01-01', '2026-12-31') RETURNING id
        """),
        {"u": user.id, "c": company_id},
      )
    ).scalar_one()
    budget_id = (
      await session.execute(
        text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :f, 'Budget 2026') RETURNING id"),
        {"c": company_id, "u": user.id, "f": fiscal_period_id},
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:b, :c, '3001', '2026-01-01', 100)"),
      {"b": budget_id, "c": company_id},
    )

    result = await correct_company_entity_type(session, user.id, company_id, "ekonomisk_forening")

    assert result == {"ok": False, "code": "ENTITY_TYPE_CHANGE_CONFIGURED_ACCOUNTS", "configured_references": 1}
    entity_type = (await session.execute(text("SELECT entity_type FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()
    assert entity_type == "aktiebolag"
    lines = (await session.execute(text("SELECT count(*) FROM budget_lines WHERE budget_id = :b"), {"b": budget_id})).scalar_one()
    assert lines == 1
