"""Port of src/lib/reports/__tests__/report-budget-columns.test.ts (accounted#134): Budget and Avvikelse in the resultatrapport and
per value column of the dimension P&L, over a booked ledger and stored budget lines where the TS mocked both."""

from collections.abc import Mapping
from typing import Any

import pytest
import pytest_asyncio
from api.reports import resultatrapport as resultatrapport_module
from api.reports.dimension_pnl import dimension_pnl_measure, generate_dimension_pnl
from api.reports.resultatrapport import generate_resultatrapport
from api.tests.reports.cash_flow_books import pair
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

H1, H2 = {"6": "H1"}, {"6": "H2"}
NO_TAG: dict[str, str] = {}


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  for table in ("dimension_values", "dimensions", "chart_of_accounts"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  await books.accounts(k3001="Försäljning", k4010="Inköp", k5010="Lokalhyra", k8410="Räntekostnader", k8811="Avsättning till periodiseringsfond", k8910="Skatt")
  await books.insert("dimensions", sie_dim_no=6, name="Projekt")
  return books


async def budget_of(books: Books, *lines: tuple[str, int, Mapping[str, str]], month: str = "2026-02") -> str:
  """Budget lines by account, in the report's sign (revenue positive) where the table holds SIE's."""
  budget = await books.insert("budgets", fiscal_period_id=books.period_id, name="Budget 2026", is_default=True)
  for account, amount, dimensions in lines:
    await books.insert("budget_lines", budget_id=budget, account_number=account, month=f"{month}-01", amount=-amount, dimensions=dimensions)
  return budget


async def resultatrapport(books: Books, **options: Any) -> dict[str, Any]:
  return await generate_resultatrapport(books.session, books.company_id, books.period_id, **options)


async def by_project(books: Books, budget: str) -> dict[str, Any]:
  return await generate_dimension_pnl(books.session, books.company_id, books.period_id, "6", budget_id=budget)


def group(report: Mapping[str, Any], klass: int) -> dict[str, Any]:
  return next(found for found in report["groups"] if found["class"] == klass)


def compared(budget: float, deviation: float, percent: float | None) -> dict[str, float | None]:
  return {"budget": budget, "deviation": deviation, "deviation_percent": percent}


class TestResultatrapport:
  async def test_every_row_subtotal_and_the_result_and_a_row_for_a_budget_never_booked(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", *pair("1930", "3001", 120_000))
    await ledger.verifikat("2026-02-01", *pair("4010", "1930", 30_000))
    budget = await budget_of(ledger, ("3001", 100_000, NO_TAG), ("4010", -40_000, NO_TAG), ("5010", -12_000, NO_TAG))
    report = await resultatrapport(ledger, budget_id=budget)

    assert report["budget"] == {
      "budget_id": budget,
      "name": "Budget 2026",
      "is_default": True,
      "applied": True,
      "from_month": "2026-01",
      "to_month": "2026-12",
    }
    assert group(report, 3)["rows"][0]["budget"] == compared(100_000, 20_000, 20)
    # Less cost than budgeted is a positive deviation.
    assert group(report, 4)["rows"][0]["budget"] == compared(-40_000, 10_000, 25)
    rent = group(report, 5)
    never_booked = compared(-12_000, 12_000, 100)
    assert rent["rows"] == [{"account_number": "5010", "account_name": "Lokalhyra", "current_period": 0, "prior_period": 0, "budget": never_booked}]
    assert rent["subtotal_budget"] == never_booked
    assert report["net_result_current"] == 90_000
    assert report["net_result_budget"] == compared(48_000, 42_000, 87.5)

  async def test_each_class_8_block_and_resultat_efter_finansiella_poster(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", *pair("1930", "3001", 120_000))
    await ledger.verifikat("2026-02-01", *pair("8410", "1930", 2_000))
    await ledger.verifikat("2026-02-01", *pair("8910", "2510", 20_000))
    # A periodiseringsfond budgeted and never booked.
    budget = await budget_of(ledger, ("3001", 100_000, NO_TAG), ("8410", -1_000, NO_TAG), ("8811", -10_000, NO_TAG))
    report = await resultatrapport(ledger, budget_id=budget)

    assert [(block["key"], block["subtotal_current"], block["subtotal_budget"]) for block in group(report, 8)["subgroups"]] == [
      ("finansiella_poster", -2_000, compared(-1_000, -1_000, -100)),
      ("bokslutsdispositioner", 0, compared(-10_000, 10_000, 100)),
      ("skatter", -20_000, compared(0, -20_000, None)),
    ]
    after = report["result_after_financial"]
    assert (after["label"], after["current"], after["prior"]) == ("Resultat efter finansiella poster", 118_000, 0)
    assert {key: float(value) for key, value in after["budget"].items()} == compared(99_000, 19_000, 19.19)

  async def test_the_window_and_the_filter_reach_the_budget_and_a_cut_month_shows_no_figures(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", *pair("1930", "3001", 5_000), dimensions=H1)
    budget = await budget_of(ledger, ("3001", 4_000, H1), ("3001", 900, NO_TAG))
    await ledger.insert("budget_lines", budget_id=budget, account_number="3001", month="2026-04-01", amount=-70, dimensions=H1)

    quarter = await resultatrapport(ledger, from_date="2026-01-01", to_date="2026-03-31", dimensions=H1, budget_id=budget)
    assert quarter["net_result_budget"] == compared(4_000, 1_000, 25)

    cut = await resultatrapport(ledger, from_date="2026-01-01", to_date="2026-03-15", dimensions=H1, budget_id=budget)
    assert (cut["budget"]["applied"], cut["budget"]["from_month"], cut["budget"]["to_month"]) == (False, None, None)
    assert "budget" not in cut["groups"][0]["rows"][0]
    assert "net_result_budget" not in cut

  async def test_reads_no_budget_when_none_is_asked_for(self, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await ledger.verifikat("2026-02-01", *pair("1930", "3001", 5_000))
    await budget_of(ledger, ("3001", 4_000, NO_TAG))
    monkeypatch.delattr(resultatrapport_module, "load_report_budget")
    report = await resultatrapport(ledger)
    assert "budget" not in report
    assert "budget" not in report["groups"][0]["rows"][0]


class TestDimensionPnl:
  async def test_each_value_has_its_budget_a_budget_only_value_a_column_and_the_untagged_its_own(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", *pair("1930", "3001", 1_000), dimensions=H1)
    budget = await budget_of(ledger, ("3001", 900, H1), ("3001", 600, H2), ("5010", -200, NO_TAG))
    report = await by_project(ledger, budget)

    assert [column["code"] for column in report["columns"]] == ["H1", "H2", None]
    sales, rent = group(report, 3)["rows"][0], group(report, 5)["rows"][0]
    assert (sales["values"], sales["total"], sales["budget_values"], sales["budget_total"]) == ([1_000, 0, 0], 1_000, [900, 600, 0], 1_500)
    assert rent["account_name"] == "Lokalhyra"
    assert (rent["values"], rent["total"], rent["budget_values"], rent["budget_total"]) == ([0, 0, 0], 0, [0, 0, -200], -200)
    assert (report["budget_net_per_column"], report["budget_net_total"]) == ([900, 600, -200], 1_300)

    # The page's toggle and the export's sheets.
    assert dimension_pnl_measure(report, "budget")["net_per_column"] == [900, 600, -200]
    deviation = dimension_pnl_measure(report, "deviation")
    assert (deviation["net_per_column"], deviation["net_total"]) == ([100, -600, 200], -300)
    assert dimension_pnl_measure(report, "actual") is report

  async def test_keeps_a_row_whose_budget_cancels_out_over_the_values(self, ledger: Books) -> None:
    report = await by_project(ledger, await budget_of(ledger, ("5010", 1_000, H1), ("5010", -1_000, H2)))
    row = group(report, 5)["rows"][0]
    assert (row["budget_values"], row["budget_total"]) == ([1_000, -1_000], 0)
    assert report["budget_net_per_column"] == [1_000, -1_000]
