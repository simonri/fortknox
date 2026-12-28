"""A budget's spread over the months and its copy of last year's actuals against Accounted's TypeScript (record_reports_budget.py)."""

from typing import Any

from api.reports.budget_copy import AccountMonthAmount, copy_actuals_to_months
from api.reports.budget_spread import MonthAmount, profile_from_actuals, spread_by_profile, spread_evenly


def budget_spread(total: Any, months: list[str], actuals: list[MonthAmount]) -> dict[str, Any]:
  season = spread_by_profile(total, months, profile_from_actuals(actuals))
  return {"even": spread_evenly(total, months), "season": season.months, "fellBack": season.fell_back_to_even}


def budget_copy(actuals: list[AccountMonthAmount], months: list[str], percent_change: Any) -> list[AccountMonthAmount]:
  return copy_actuals_to_months(actuals, months, percent_change)


def test_the_months_of_a_spread(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(budget_spread, parity_fixture("reports/budget_spread.expected.json.gz"))


def test_the_cells_of_a_copy(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(budget_copy, parity_fixture("reports/budget_copy.expected.json.gz"))
