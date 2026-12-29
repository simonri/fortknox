"""What a budget file's rows become in one budget (port of src/lib/import/budget/__tests__/import-budget.test.ts, 9 cases): the
plan is pure, the import runs through its two doors against a stored budget where the TS mocked the client."""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.sie import budget_import
from api.sie.budget_file import BudgetFileFormat, BudgetFileRead, BudgetFileRow
from api.sie.budget_import import plan_budget_import
from api.tests.import_export.test_budget_file import xlsx
from api.tests.reports.conftest import Books, books
from sqlalchemy import text

__all__ = ["books"]

YEAR = [f"2027-{month:02}" for month in range(1, 13)]
CHART = [
  {"account_number": number, "account_name": name}
  for number, name in (("1930", "Företagskonto"), ("3010", "Försäljning"), ("3041", "Försäljning tjänst"), ("5010", "Lokalhyra"))
]


def row(account: str = "3010", month: str | None = "2027-01", amount: int = -1000, *, dimensions: dict[str, str] | None = None) -> BudgetFileRow:
  return BudgetFileRow(account, month, month[5:7] if month else "03", dimensions or {}, Decimal(amount), 1)


def read(*rows: BudgetFileRow, file_format: BudgetFileFormat = "sie") -> BudgetFileRead:
  return BudgetFileRead(file_format, list(rows))


def plan(file: BudgetFileRead, **options: Any) -> budget_import.BudgetImportPlan:
  return plan_budget_import(file, **{"year_months": YEAR, "chart": CHART, "objects": set(), **options})


def cell(account: str, month: str, amount: int, dimensions: dict[str, str] | None = None) -> dict[str, Any]:
  return {"account_number": account, "month": month, "dimensions": dimensions or {}, "amount": amount}


class TestPlan:
  def test_keeps_a_sie_files_sign_and_the_years_months_and_counts_the_other_years(self) -> None:
    planned = plan(read(row(), row("5010", "2027-02", 400), row(month="2026-12", amount=-900)))
    assert planned.lines == [cell("3010", "2027-01", -1000), cell("5010", "2027-02", 400)]
    summary = planned.summary
    assert [summary[k] for k in ("format", "sign", "detected_sign", "cells", "accounts")] == ["sie", "debit_positive", None, 2, 2]
    assert (summary["skipped"]["months_outside_year"], summary["skipped"]["rows"]) == (1, 0)
    # Resultatrapport sign: revenue positive.
    assert summary["class_totals"] == [{"account_class": 3, "amount": 1000}, {"account_class": 5, "amount": -400}]
    assert (summary["result"], summary["sign_suspect"]) == (600, False)

  def test_maps_accounts_through_the_stored_sie_mappings_and_adds_rows_that_land_on_one_cell(self) -> None:
    stored = [{"source_account": "3011", "target_account": "3010", "source_name": "Fortnox 3011", "confidence": 1, "match_type": "manual"}]
    planned = plan(read(row("3011", amount=-300), row(amount=-700)), stored_mappings=stored)
    assert planned.lines == [cell("3010", "2027-01", -1000)]
    assert planned.summary["mapped_accounts"] == [{"source": "3011", "target": "3010"}]

  def test_skips_and_names_an_account_the_kontoplan_lacks_a_balance_account_and_an_unknown_object(self) -> None:
    rows = (row("3999"), row("1930", amount=5), row(dimensions={"6": "H9"}), row(dimensions={"6": "H1"}, amount=-50))
    planned = plan(read(*rows), objects={("6", "H1")})
    assert planned.lines == [cell("3010", "2027-01", -50, {"6": "H1"})]
    skipped = planned.summary["skipped"]
    assert (skipped["accounts_not_in_chart"], skipped["balance_accounts"], skipped["rows"]) == (["3999"], ["1930"], 3)
    assert skipped["unknown_objects"] == [{"dim_no": "6", "code": "H9"}]

  def test_reads_a_sheet_with_revenue_positive_and_month_names_into_the_budget_year(self) -> None:
    planned = plan(read(row(month=None, amount=1000), row("5010", None, -400), file_format="wide"))
    assert (planned.summary["detected_sign"], planned.summary["sign_suspect"]) == ("revenue_positive", False)
    assert planned.lines == [cell("3010", "2027-03", -1000), cell("5010", "2027-03", 400)]

  def test_flags_a_sheet_whose_costs_read_as_revenue(self) -> None:
    sheet = read(row(amount=1000), row("5010", amount=400), file_format="long")
    assert [plan(sheet).summary[k] for k in ("sign", "sign_suspect")] == ["revenue_positive", True]
    # The user's choice wins over the detection.
    assert [line["amount"] for line in plan(sheet, sign="debit_positive").lines] == [1000, 400]

  def test_replace_clears_the_budgets_cells_the_file_leaves_out(self) -> None:
    left_out = {"account_number": "5010", "month": "2027-04", "dimensions": {"6": "H1"}}
    planned = plan(read(row()), replace=True, existing=[{"account_number": "3010", "month": "2027-01", "dimensions": {}}, left_out])
    assert planned.lines == [cell("3010", "2027-01", -1000), {**left_out, "amount": 0}]
    assert planned.summary["cells"] == 1

  def test_replace_never_wipes_the_budget_when_the_file_gives_the_year_nothing(self) -> None:
    assert plan(read(row(month="2026-12")), replace=True, existing=[{"account_number": "3010", "month": "2027-01", "dimensions": {}}]).lines == []


SIE = b'#SIETYP 4\n#RAR 0 20260101 20261231\n#PBUDGET 0 202601 3010 {6 "H1"} -1000\n#PBUDGET 0 202602 3011 {} -500.50\n#PBUDGET -1 202501 3010 {} -7\n'


@pytest_asyncio.fixture
async def budget(books: Books) -> str:
  """An empty budget of 2026, with one project, H1, and 3011 read as 3010 by an earlier SIE import."""
  await books.accounts(k1930="Företagskonto", k3010="Försäljning", k5010="Lokalhyra")
  projects = await books.insert("dimensions", sie_dim_no=6, name="Projekt")
  await books.insert("dimension_values", dimension_id=projects, code="H1", name="Huset")
  await books.insert("sie_account_mappings", source_account="3011", target_account="3010", source_name="Fortnox", confidence=1, match_type="manual")
  return await books.insert("budgets", fiscal_period_id=books.period_id, name="Budget 2026", is_default=True)


async def saved(books: Books, budget: str) -> list[tuple[Any, ...]]:
  rows = await books.session.execute(
    text("SELECT account_number, to_char(month, 'YYYY-MM-DD'), dimensions::text, amount FROM budget_lines WHERE budget_id = :b ORDER BY 1, 2"), {"b": budget}
  )
  return [(account, month, json.loads(tag), float(amount)) for account, month, tag, amount in rows]


async def send(client: httpx.AsyncClient, budget: str, content: bytes = SIE, name: str = "fortnox.se", *, door: str = "", **form: str) -> httpx.Response:
  return await client.post(f"/budgets/{budget}/import{door}", files={"file": (name, content)}, data=form)


def refusal(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


@pytest.mark.asyncio
class TestImport:
  async def test_previews_through_the_saves_own_dry_run_and_writes_nothing(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    response = await send(client, budget, door="/preview")
    assert response.status_code == 200
    preview = response.json()["data"]
    counts = {"budget_id": budget, "inserted": 2, "updated": 0, "deleted": 0, "unchanged": 0}
    assert preview == {
      **counts,
      "format": "sie",
      "sign": "debit_positive",
      "detected_sign": None,
      "replace": False,
      "rows_read": 3,
      "cells": 2,
      "accounts": 1,
      "mapped_accounts": [{"source": "3011", "target": "3010"}],
      "skipped": {
        "accounts_not_in_chart": [],
        "balance_accounts": [],
        "unknown_objects": [],
        "rows": 0,
        "months_outside_year": 1,
        "unreadable": [],
        "unreadable_count": 0,
      },
      "file_years": [{"year_index": 0, "start": "2026-01-01", "end": "2026-12-31"}],
      "class_totals": [{"account_class": 3, "amount": 1500.5}],
      "result": 1500.5,
      "sign_suspect": False,
    }
    assert await saved(books, budget) == []
    # The import answers what the preview did, and saves it.
    assert (await send(client, budget)).json()["data"] == preview
    assert await saved(books, budget) == [("3010", "2026-01-01", {"6": "H1"}, -1000.0), ("3010", "2026-02-01", {}, -500.5)]

  async def test_replace_removes_the_cells_a_sheet_leaves_out(self, client: httpx.AsyncClient, books: Books, budget: str) -> None:
    """Added in the port: the current cells read from the budget, a sheet in the resultatrapport's sign, and another company's."""
    await send(client, budget)
    sheet = "Konto;feb;mar\n3010;700;\n5010;;-90,25\n".encode("cp1252")
    kept = (await send(client, budget, sheet, "budget.csv")).json()["data"]
    assert (kept["sign"], kept["inserted"], kept["updated"], kept["deleted"]) == ("revenue_positive", 1, 1, 0)
    replaced = (await send(client, budget, sheet, "budget.csv", replace="true")).json()["data"]
    assert (replaced["replace"], replaced["unchanged"], replaced["deleted"]) == (True, 2, 1)
    assert await saved(books, budget) == [("3010", "2026-02-01", {}, -700.0), ("5010", "2026-03-01", {}, 90.25)]

  async def test_refuses_an_archived_budget_an_unknown_file_type_and_a_file_with_nothing_for_the_year(
    self, client: httpx.AsyncClient, books: Books, budget: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert refusal(await send(client, budget, name="budget.pdf")) == (400, "BUDGET_IMPORT_UNSUPPORTED_FILE")
    assert refusal(await send(client, budget, b"")) == (400, "BUDGET_IMPORT_UNREADABLE")
    assert refusal(await send(client, budget, b"PK\x03\x04 cut", "budget.xlsx")) == (400, "BUDGET_IMPORT_UNREADABLE")
    boolean = xlsx([["Konto", "Månad", "Belopp"], ["3010", "2026-01", True], ["3010", "2026-02", 5]])
    assert refusal(await send(client, budget, boolean, "budget.xlsx")) == (400, "BUDGET_IMPORT_UNREADABLE")
    assert refusal(await send(client, budget, b"#SIETYP 4\n")) == (400, "BUDGET_IMPORT_NO_BUDGET_IN_FILE")
    assert refusal(await send(client, budget, b"Datum;Text\n", "budget.csv")) == (400, "BUDGET_IMPORT_LAYOUT_UNKNOWN")

    other_year = b"#SIETYP 4\n#PBUDGET 0 202501 3010 {} -1000\n"
    nothing = await send(client, budget, other_year)
    assert refusal(nothing) == (400, "BUDGET_IMPORT_NOTHING_TO_IMPORT")
    assert nothing.json()["error"]["details"]["skipped"]["months_outside_year"] == 1
    # The preview still answers, so the user sees why.
    preview = (await send(client, budget, other_year, door="/preview")).json()["data"]
    assert (preview["budget_id"], preview["inserted"], preview["cells"], preview["skipped"]["months_outside_year"]) == (budget, 0, 0, 1)

    with monkeypatch.context() as small:
      small.setattr(budget_import, "BUDGET_IMPORT_MAX_BYTES", 10)
      assert refusal(await send(client, budget)) == (413, "BUDGET_IMPORT_FILE_TOO_LARGE")
    await books.session.execute(text("UPDATE budgets SET archived_at = now(), is_default = false WHERE id = CAST(:b AS uuid)"), {"b": budget})
    # Before the file is read: the save refuses an archived budget too.
    archived = await send(client, budget, name="budget.pdf")
    assert archived.json()["error"]["code"] == "BUDGET_ARCHIVED"
    assert await saved(books, budget) == []
