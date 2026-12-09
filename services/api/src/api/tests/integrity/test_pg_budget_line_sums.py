"""Port of tests/pg/budget-line-sums.pg.test.ts: get_budget_line_sums (accounted#134, part 2), migration
20261031121400_budget_line_sums.sql.

The sum the grid's summed view and the reports' Budget columns read instead of the lines: per account and month, over
a window, filtered by containment or by the exact tag, per code of one dimension, and never across companies.

The function is python_service; its port is api.reports.budget_sums.get_budget_line_sums, a stub until reports.api.10
ports src/lib/budgets, so every case is needs_stub. The service-role call is the user-less server path; RLS on
budget_lines for a session (withUserContext) is the CompanyScoped hook, `company_scope` (PLAN 4.2). Dropped under
PLAN 4.1 step 4: 'is not callable by anon' (an EXECUTE grant; no SQL function or roles in Fortknox).
"""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.reports.budget_sums import get_budget_line_sums
from api.tests.fixtures.pg import Seeded, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.reports.budget_sums.get_budget_line_sums")]

LINES: list[tuple[str, str, dict[str, str], int]] = [
  ("3010", "2026-01-01", {"6": "H1"}, -1000),
  ("3010", "2026-01-01", {"6": "H2"}, -2000),
  ("3010", "2026-02-01", {"6": "H1"}, -1500),
  ("3010", "2026-01-01", {}, -100),
  ("5010", "2026-01-01", {"1": "K1", "6": "H1"}, 300),
  ("5010", "2026-03-01", {}, 400),
]


async def insert_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, numbers: list[str]) -> None:
  for n in numbers:
    cls = int(n[0])
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts
          (user_id, company_id, account_number, account_name, account_class,
           account_group, account_type, normal_balance, plan_type, is_system_account)
        VALUES (:u, :c, :n, :name, :cls, :grp, :type, :nb, 'full_bas', false)
        ON CONFLICT (company_id, account_number) DO NOTHING
      """),
      {
        "u": user_id,
        "c": company_id,
        "n": n,
        "name": f"Konto {n}",
        "cls": cls,
        "grp": n[:2],
        "type": "revenue" if cls == 3 else "expense",
        "nb": "credit" if cls == 3 else "debit",
      },
    )


async def seed_budget(session: AsyncSession) -> tuple[Seeded, UUID]:
  c = await seed_company(session)
  await insert_accounts(session, c.company_id, c.user_id, ["3010", "5010"])
  budget_id = (
    await session.execute(
      text("""
        INSERT INTO budgets (company_id, user_id, fiscal_period_id, name, is_default)
        VALUES (:c, :u, :p, :name, true) RETURNING id
      """),
      {"c": c.company_id, "u": c.user_id, "p": c.fiscal_period_id, "name": f"Budget {str(uuid4())[:8]}"},
    )
  ).scalar_one()
  for account, month, dims, amount in LINES:
    await session.execute(
      text("""
        INSERT INTO budget_lines (budget_id, company_id, account_number, month, dimensions, amount)
        VALUES (:b, :c, :a, :m, CAST(:d AS jsonb), :amount)
      """),
      {"b": budget_id, "c": c.company_id, "a": account, "m": date.fromisoformat(month), "d": json.dumps(dims), "amount": amount},
    )
  return c, budget_id


async def sums(session: AsyncSession, company_id: UUID, budget_id: UUID, **options: Any) -> dict[str, int]:
  rows = await get_budget_line_sums(session, company_id, budget_id, **options)
  return {f"{r['account_number']}|{r['month'].strftime('%Y-%m') if r['month'] else '*'}|{r['dim_code'] or '-'}": int(r["amount"]) for r in rows}


class TestGetBudgetLineSums:
  async def test_sums_every_tag_per_account_and_month_inside_the_window(self, session: AsyncSession) -> None:
    b, budget = await seed_budget(session)
    assert await sums(session, b.company_id, budget) == {
      "3010|2026-01|-": -3100,
      "3010|2026-02|-": -1500,
      "5010|2026-01|-": 300,
      "5010|2026-03|-": 400,
    }
    assert await sums(session, b.company_id, budget, from_=date(2026, 2, 1), to=date(2026, 3, 1)) == {
      "3010|2026-02|-": -1500,
      "5010|2026-03|-": 400,
    }

  async def test_filters_by_containment_or_by_the_exact_tag(self, session: AsyncSession) -> None:
    b, budget = await seed_budget(session)
    # {6:H1} contains the line tagged {1:K1, 6:H1}, as journal line filters do.
    assert await sums(session, b.company_id, budget, dimensions={"6": "H1"}) == {
      "3010|2026-01|-": -1000,
      "3010|2026-02|-": -1500,
      "5010|2026-01|-": 300,
    }
    assert await sums(session, b.company_id, budget, dimensions={"6": "H1"}, exact=True) == {
      "3010|2026-01|-": -1000,
      "3010|2026-02|-": -1500,
    }
    # {} exactly is the untagged lines.
    assert await sums(session, b.company_id, budget, dimensions={}, exact=True) == {
      "3010|2026-01|-": -100,
      "5010|2026-03|-": 400,
    }

  async def test_sums_over_the_window_per_account_split_per_code_of_one_dimension(self, session: AsyncSession) -> None:
    b, budget = await seed_budget(session)
    assert await sums(session, b.company_id, budget, by_month=False, group_dim="6") == {
      "3010|*|H1": -2500,
      "3010|*|H2": -2000,
      "3010|*|-": -100,
      "5010|*|H1": 300,
      "5010|*|-": 400,
    }

  async def test_answers_nothing_for_another_companys_budget_on_the_server_path_and_for_a_session(self, session: AsyncSession) -> None:
    b, budget = await seed_budget(session)
    other, _ = await seed_budget(session)
    assert await sums(session, other.company_id, budget) == {}

    await set_active_company(session, other.user_id, other.company_id)
    async with company_scope(session, other.user_id, other.company_id):
      assert await get_budget_line_sums(session, b.company_id, budget) == []

    await set_active_company(session, b.user_id, b.company_id)
    async with company_scope(session, b.user_id, b.company_id):
      assert len(await get_budget_line_sums(session, b.company_id, budget)) == 4
