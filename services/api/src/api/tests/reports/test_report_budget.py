"""Port of src/lib/budgets/__tests__/report-budget.test.ts, over stored budget lines where the TS mocked the sums."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.reports import report_budget
from api.reports.report_budget import BudgetParamError, ReportBudgetError, budget_disclosure, load_report_budget, parse_budget_param, whole_month_window
from api.tests.reports.conftest import Books
from starlette.requests import Request

BUDGET_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
YEAR = {"period_start": "2026-01-01", "period_end": "2026-12-31"}


class TestWholeMonthWindow:
  @pytest.mark.parametrize(
    ("window", "months"),
    [
      (("2026-01-01", "2026-12-31"), ("2026-01", "2026-12")),
      (("2026-04-01", "2026-06-30"), ("2026-04", "2026-06")),
      (("2026-02-01", "2026-02-28"), ("2026-02", "2026-02")),
    ],
  )
  def test_takes_windows_of_whole_months(self, window: tuple[str, str], months: tuple[str, str]) -> None:
    assert whole_month_window(*window, **YEAR) == months

  @pytest.mark.parametrize("window", [("2026-01-01", "2026-10-29"), ("2026-01-15", "2026-03-31")])
  def test_refuses_a_window_that_cuts_a_month(self, window: tuple[str, str]) -> None:
    assert whole_month_window(*window, **YEAR) is None

  def test_counts_a_first_years_mid_month_start_as_a_whole_month(self) -> None:
    assert whole_month_window("2026-03-15", "2026-04-30", period_start="2026-03-15", period_end="2027-04-30") == ("2026-03", "2026-04")


class TestParamAndDisclosure:
  @staticmethod
  def asked(query: str) -> Request:
    return Request({"type": "http", "query_string": query.encode(), "headers": []})

  def test_reads_an_id_nothing_or_refuses_anything_else(self) -> None:
    assert parse_budget_param(self.asked("")) is None
    assert parse_budget_param(self.asked(f"budget_id={BUDGET_ID}")) == BUDGET_ID
    with pytest.raises(BudgetParamError):
      parse_budget_param(self.asked("budget_id=default"))

  def test_names_the_budget_and_its_months_or_why_there_are_no_figures(self) -> None:
    base = {"budget_id": "b", "name": "Budget 2026", "is_default": True}
    assert budget_disclosure(None) is None
    assert budget_disclosure({**base, "applied": True, "from_month": "2026-01", "to_month": "2026-06"}) == "Budget Budget 2026: 2026-01 till 2026-06"
    assert "hela månader" in (budget_disclosure({**base, "applied": False, "from_month": None, "to_month": None}) or "")


@pytest.mark.asyncio
class TestLoadReportBudget:
  async def load(self, books: Books, budget: str, to_date: str = "2026-03-31", **more: Any) -> report_budget.LoadedReportBudget:
    return await load_report_budget(
      books.session, books.company_id, budget_id=budget, fiscal_period_id=books.period_id, **YEAR, from_date="2026-01-01", to_date=to_date, **more
    )

  async def test_sums_the_window_and_answers_in_the_reports_sign(self, books: Books) -> None:
    await books.accounts(k3010="Försäljning")
    budget = await books.insert("budgets", fiscal_period_id=books.period_id, name="Budget 2026", is_default=True)
    for account, month, amount, tag in (
      ("3010", "2026-01", -500, {"1": "K1", "6": "H1"}),
      ("3010", "2026-03", -400, {"1": "K1", "6": "H1"}),
      ("3010", "2026-02", -100, {"1": "K1"}),
      ("5010", "2026-02", 300, {"1": "K1", "6": "H1"}),
      ("5010", "2026-04", 999, {"1": "K1"}),
      ("5010", "2026-02", 999, {"6": "H1"}),
    ):
      await books.insert("budget_lines", budget_id=budget, account_number=account, month=f"{month}-01", amount=amount, dimensions=tag)
    loaded = await self.load(books, budget, dimensions={"1": "K1"}, group_dim="6")
    assert loaded.info == {
      "budget_id": budget,
      "name": "Budget 2026",
      "is_default": True,
      "applied": True,
      "from_month": "2026-01",
      "to_month": "2026-03",
    }
    assert loaded.by_account == {"3010": 1000, "5010": -300}
    assert loaded.by_account_code == {"3010": {"H1": 900, "": 100}, "5010": {"H1": -300}}
    assert loaded.account_names == {"3010": "Försäljning"}

  async def test_refuses_another_companys_budget_and_another_years_and_reads_nothing_for_a_cut_month(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    sums = AsyncMock(return_value=[])
    monkeypatch.setattr(report_budget, "read_budget_sums", sums)
    foreign = await books.insert("budgets", fiscal_period_id=books.period_id, name="B", company_id=uuid4())
    other_year = await books.insert("budgets", fiscal_period_id=uuid4(), name="B")
    for budget, code in ((foreign, "BUDGET_NOT_FOUND"), (other_year, "BUDGET_OTHER_FISCAL_YEAR")):
      with pytest.raises(ReportBudgetError) as refused:
        await self.load(books, budget)
      assert refused.value.code == code
    mine = await books.insert("budgets", fiscal_period_id=books.period_id, name="Min")
    assert (await self.load(books, mine, to_date="2026-03-15")).info["applied"] is False
    sums.assert_not_awaited()
