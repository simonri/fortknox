"""Port of src/lib/budgets/__tests__/budget-vs-actual.test.ts."""

from decimal import Decimal as D
from typing import Any

import pytest
from api.money import Number
from api.reports.budget_vs_actual import compute_budget_vs_actual, figures

MONTHS = ["2027-01", "2027-02", "2027-03"]
NAMES = {"3010": "Försäljning tjänster", "5010": "Lokalhyra", "6110": "Kontorsmateriel"}


def stated(budget: Number, actual: Number, deviation: Number, percent: str | int | None) -> dict[str, Any]:
  return {"budget": budget, "actual": actual, "deviation": deviation, "deviation_percent": None if percent is None else D(percent)}


class TestFigures:
  def test_deviation_is_actual_minus_budget_in_percent_of_the_budgets_size(self) -> None:
    assert figures(D(1000), D(1200)) == stated(1000, 1200, 200, 20)
    # A cost: 100 kr worse than budgeted.
    assert figures(D(-500), D(-600)) == stated(-500, -600, -100, -20)

  def test_no_percentage_where_nothing_is_budgeted(self) -> None:
    assert figures(D(0), D(250))["deviation_percent"] is None

  def test_rounds_the_percentage_to_two_decimals(self) -> None:
    assert figures(D(3), D(4))["deviation_percent"] == D("33.33")


@pytest.fixture
def table() -> dict[str, Any]:
  def cells(*rows: tuple[str, str, int]) -> list[dict[str, Any]]:
    return [{"account_number": account, "month": month, "amount": D(amount)} for account, month, amount in rows]

  # SIE sign in, as the budget and the ledger keep it.
  return compute_budget_vs_actual(
    months=MONTHS,
    budget=cells(*(("3010", month, -10000) for month in MONTHS), ("5010", "2027-01", 4000), ("5010", "2027-04", 4000), ("7010", "2027-04", 1)),
    actual=cells(("3010", "2027-01", -12000), ("3010", "2027-02", -9000), ("6110", "2027-02", 300)),
    account_names=NAMES,
  )


class TestComputeBudgetVsActual:
  def test_answers_in_the_resultatrapports_sign(self, table: dict[str, Any]) -> None:
    revenue, rent, _ = table["rows"]
    assert revenue["months"][0] == {"month": "2027-01", **stated(10000, 12000, 2000, 20)}
    assert rent["months"][0] == {"month": "2027-01", **stated(-4000, 0, 4000, 100)}

  def test_lists_every_account_with_a_budget_or_an_actual_by_number(self, table: dict[str, Any]) -> None:
    assert [(row["account_number"], row["account_name"]) for row in table["rows"]] == list(NAMES.items())
    assert table["rows"][2]["total"] == stated(0, -300, -300, None)

  def test_leaves_out_months_outside_the_window(self, table: dict[str, Any]) -> None:
    rent = table["rows"][1]
    assert rent["total"]["budget"] == -4000
    assert [month["month"] for month in rent["months"]] == MONTHS

  def test_totals_each_account_and_the_result_over_every_account(self, table: dict[str, Any]) -> None:
    assert table["rows"][0]["total"] == stated(30000, 21000, -9000, -30)
    # Budget 30000 - 4000; actual 21000 - 300.
    assert table["totals"]["total"] == stated(26000, 20700, -5300, "-20.38")
    assert table["totals"]["months"][1] == {"month": "2027-02", **stated(10000, 8700, -1300, -13)}

  def test_is_empty_with_nothing_budgeted_and_nothing_booked(self) -> None:
    empty = compute_budget_vs_actual(months=MONTHS, budget=[], actual=[], account_names=NAMES)
    assert empty["rows"] == []
    assert empty["totals"]["total"] == stated(0, 0, 0, None)
    assert len(empty["totals"]["months"]) == 3
