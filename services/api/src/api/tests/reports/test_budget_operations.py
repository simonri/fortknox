"""getBudget and budgetVsActual (src/lib/budgets/service.ts), which only the v1 and MCP doors reach: the scenarios of
src/app/api/v1/companies/[companyId]/budgets/__tests__/budgets.test.ts (whose doors come with v1), over real books."""

from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.reports.budget_schemas import BudgetVsActualInput, GetBudgetInput
from api.reports.budget_service import budget_vs_actual, get_budget
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio

HOME = {"6": "P001"}


@pytest.fixture
def ctx(books: Books) -> OperationContext:
  return OperationContext(session=books.session, company_id=books.company_id, user_id=books.user_id, log=MagicMock())


@pytest_asyncio.fixture
async def budget(books: Books) -> str:
  await books.accounts(k1930="Företagskonto", k3010="Försäljning")
  budget = await books.insert("budgets", fiscal_period_id=books.period_id, name="Budget 2026", is_default=True)
  for month, tag, amount in (("2026-02-01", HOME, -10000), ("2026-02-01", {}, -500), ("2026-03-01", HOME, -7)):
    await books.insert("budget_lines", budget_id=budget, account_number="3010", month=month, dimensions=tag, amount=amount)
  await books.insert("budget_lines", budget_id=budget, account_number="5010", month="2026-01-01", dimensions={}, amount=Decimal("99.5"))
  return budget


async def compare(ctx: OperationContext, **asked: Any) -> OperationOutcome:
  return await budget_vs_actual(ctx, BudgetVsActualInput(**asked))


class TestGetBudget:
  async def test_the_budget_and_a_page_of_its_lines(self, ctx: OperationContext, budget: str) -> None:
    data = (await get_budget(ctx, GetBudgetInput(budget_id=budget, limit=3))).data
    assert (data["budget"]["budget_id"], data["budget"]["archived"], data["total_lines"], data["has_more"]) == (budget, False, 4, True)
    assert [(line["account_number"], line["month"]) for line in data["lines"]] == [("3010", "2026-02"), ("3010", "2026-02"), ("3010", "2026-03")]
    rest = (await get_budget(ctx, GetBudgetInput(budget_id=budget, limit=3, offset=3))).data
    [line] = rest["lines"]
    assert (line["account_number"], line["month"], line["dimensions"], line["amount"], rest["has_more"]) == ("5010", "2026-01", {}, Decimal("99.5"), False)

  async def test_one_accounts_lines(self, ctx: OperationContext, budget: str) -> None:
    data = (await get_budget(ctx, GetBudgetInput(budget_id=budget, account_number="5010"))).data
    assert (len(data["lines"]), data["total_lines"], data["has_more"]) == (1, 1, False)

  async def test_404_for_a_budget_the_company_does_not_have(self, ctx: OperationContext, budget: str) -> None:
    other = OperationContext(session=ctx.session, company_id=uuid4(), user_id=ctx.user_id, log=ctx.log)
    outcome = await get_budget(other, GetBudgetInput(budget_id=budget))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "BUDGET_NOT_FOUND", {"budget_id": budget})


class TestBudgetVsActual:
  async def test_compares_whole_months_filtered_by_one_dimension_value_on_both_sides(self, ctx: OperationContext, books: Books, budget: str) -> None:
    await books.verifikat("2026-02-28", ("1930", 12000, 0), ("3010", 0, 12000), dimensions=HOME)
    await books.verifikat("2026-02-10", ("1930", 900, 0), ("3010", 0, 900))
    await books.verifikat("2026-03-01", ("1930", 50, 0), ("3010", 0, 50), dimensions=HOME)
    outcome = await compare(ctx, budget_id=budget, from_month="2026-01", to_month="2026-02", dim_no="6", dim_code="P001")
    assert outcome.ok
    data = outcome.data
    assert {key: data[key] for key in ("from_month", "to_month", "months", "dimension_filter")} == {
      "from_month": "2026-01",
      "to_month": "2026-02",
      "months": ["2026-01", "2026-02"],
      "dimension_filter": HOME,
    }
    february = {"budget": 10000, "actual": 12000, "deviation": 2000, "deviation_percent": 20}
    assert data["rows"] == [
      {
        "account_number": "3010",
        "account_name": "Försäljning",
        "months": [{"month": "2026-01", "budget": 0, "actual": 0, "deviation": 0, "deviation_percent": None}, {"month": "2026-02", **february}],
        "total": february,
      }
    ]
    assert data["fiscal_period"]["fiscal_period_id"] == str(books.period_id)

  async def test_the_years_default_budget_over_the_whole_year(self, ctx: OperationContext, books: Books, budget: str) -> None:
    await books.insert("budgets", fiscal_period_id=books.period_id, name="Prognos", is_default=False)
    data = (await compare(ctx, fiscal_period_id=str(books.period_id))).data
    assert (data["budget"]["budget_id"], data["from_month"], data["to_month"], data["dimension_filter"]) == (budget, "2026-01", "2026-12", None)
    assert [(row["account_number"], row["account_name"], row["total"]["budget"]) for row in data["rows"]] == [
      ("3010", "Försäljning", 10507),
      ("5010", None, Decimal("-99.5")),
    ]

  async def test_404_when_the_year_has_no_default_budget_or_does_not_exist(self, ctx: OperationContext, books: Books) -> None:
    period = str(books.period_id)
    outcome = await compare(ctx, fiscal_period_id=period)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "BUDGET_NONE_FOR_YEAR", {"fiscal_period_id": period})
    assert (await compare(ctx, fiscal_period_id=str(uuid4()))).code == "PERIOD_NOT_FOUND"
    assert (await compare(ctx, budget_id=str(uuid4()))).code == "BUDGET_NOT_FOUND"

  async def test_400_for_a_window_outside_the_budgets_year_or_another_years_budget(self, ctx: OperationContext, budget: str) -> None:
    outside = await compare(ctx, budget_id=budget, from_month="2025-12")
    assert (outside.code, outside.details) == (
      "BUDGET_MONTH_OUTSIDE_YEAR",
      {"months": ["2025-12"], "period_start": "2026-01-01", "period_end": "2026-12-31"},
    )
    other = await compare(ctx, budget_id=budget, fiscal_period_id=str(uuid4()))
    assert (other.code, other.details["field"]) == ("VALIDATION_ERROR", "fiscal_period_id")
