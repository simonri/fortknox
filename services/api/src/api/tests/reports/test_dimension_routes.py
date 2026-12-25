"""Ports of src/app/api/reports/dimension-pnl/__tests__/route.test.ts and .../general-ledger/accounts/__tests__/route.test.ts, over
a real ledger where the TS mocked the generators."""

from decimal import Decimal
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.reports import dimension_pnl, general_ledger, report_budget
from api.reports.dimension_filter import dimension_filter_disclosure, dimension_filter_file_suffix, dimension_filter_partial_view
from api.tests.reports.conftest import Books
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

PNL = "/reports/dimension-pnl"
ACCOUNTS = "/reports/general-ledger/accounts"
INCOME = "3 Rörelsens inkomster/intäkter"
Q3 = {"from_date": "2026-07-01", "to_date": "2026-09-30"}


@pytest.fixture
def matrices(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=dimension_pnl.generate_dimension_pnl)
  monkeypatch.setattr(dimension_pnl, "generate_dimension_pnl", read)
  return read


@pytest.fixture
def overviews(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  read = AsyncMock(wraps=general_ledger.generate_general_ledger_overview)
  monkeypatch.setattr(general_ledger, "generate_general_ledger_overview", read)
  return read


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """Q3: 400 sold on P100 (Villa Almgren) and 100 without a project; 1 000 on P100 before it, 70 in the resultatavslut."""
  await books.accounts(k3001="Försäljning", k1930="Företagskonto")
  # The company may hold the system dimensions already.
  await books.session.execute(text("DELETE FROM dimensions WHERE company_id = :c"), {"c": books.company_id})
  projects = await books.insert("dimensions", sie_dim_no=6, name="Projekt")
  await books.insert("dimension_values", dimension_id=projects, code="P100", name="Villa Almgren")
  await books.verifikat("2026-02-01", ("1930", 1_000, 0), ("3001", 0, 1_000), dimensions={"6": "P100"})
  await books.verifikat("2026-07-10", ("1930", 400, 0), ("3001", 0, 400), dimensions={"6": "P100"})
  await books.verifikat("2026-08-10", ("1930", 100, 0), ("3001", 0, 100))
  await books.verifikat("2026-09-30", ("3001", 70, 0), ("2099", 0, 70), source_type="year_end", dimensions={"6": "P100"})
  return books


async def a_budget(books: Books, *lines: tuple[str, str, int, dict[str, str]], **columns: Any) -> str:
  budget = await books.insert("budgets", **{"fiscal_period_id": books.period_id, "name": "Budget 2026", "is_default": True, **columns})
  for account, month, amount, dimensions in lines:
    await books.insert("budget_lines", budget_id=budget, account_number=account, month=f"{month}-01", amount=amount, dimensions=dimensions)
  return budget


async def q3_budget(books: Books) -> str:
  """300 on P100 and 50 without a project in Q3, SIE sign; 999 outside it."""
  return await a_budget(
    books,
    ("3001", "2026-07", -200, {"6": "P100"}),
    ("3001", "2026-09", -100, {"6": "P100"}),
    ("3001", "2026-08", -50, {}),
    ("3001", "2026-10", -999, {}),
  )


def sheets_of(res: httpx.Response) -> dict[str, list[list[Any]]]:
  assert res.status_code == 200, res.text
  return {s.title: [["" if c is None else c for c in row] for row in s.iter_rows(values_only=True)] for s in load_workbook(BytesIO(res.content))}


class TestDimensionPnl:
  @pytest.mark.parametrize("url", [PNL, f"{PNL}/xlsx"])
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, url: str) -> None:
    assert (await anonymous.get(url)).status_code == 401

  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(PNL)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "REPORT_PERIOD_REQUIRED")

  async def test_answers_400_for_a_dim_no_that_is_no_sie_dimension_number(self, client: httpx.AsyncClient, books: Books, matrices: AsyncMock) -> None:
    for dim_no in ("6,is.null", "0", "", "12345"):
      res = await client.get(PNL, params={"period_id": str(books.period_id), "dim_no": dim_no})
      assert (res.status_code, res.json()) == (400, {"error": "dim_no must be an SIE dimension number"})
    matrices.assert_not_awaited()

  @pytest.mark.parametrize("url", [PNL, f"{PNL}/xlsx"])
  async def test_answers_404_when_the_period_is_not_the_companys(self, client: httpx.AsyncClient, books: Books, url: str) -> None:
    other = await books.insert("fiscal_periods", name="2026", period_start="2026-01-01", period_end="2026-12-31", company_id=uuid4())
    res = await client.get(url, params={"period_id": other})
    assert (res.status_code, res.json()) == (404, {"error": "Fiscal period not found"})

  async def test_answers_400_when_the_window_falls_outside_the_period_or_runs_backwards(
    self, client: httpx.AsyncClient, books: Books, matrices: AsyncMock
  ) -> None:
    for window in ({"from_date": "2025-12-01"}, {"from_date": "2026-09-30", "to_date": "2026-07-01"}):
      assert (await client.get(PNL, params={"period_id": str(books.period_id), **window})).status_code == 400
    matrices.assert_not_awaited()

  async def test_reports_the_whole_window_from_date_included(self, client: httpx.AsyncClient, ledger: Books, matrices: AsyncMock) -> None:
    res = await client.get(PNL, params={"period_id": str(ledger.period_id), "dim_no": "6", **Q3})
    assert res.status_code == 200
    assert res.json()["data"] == {
      "dimension": {"sie_dim_no": "6", "name": "Projekt"},
      "columns": [{"code": "P100", "name": "Villa Almgren"}, {"code": None, "name": None}],
      "groups": [
        {
          "class": 3,
          "class_label": INCOME,
          "rows": [{"account_number": "3001", "account_name": "Försäljning", "values": [400, 100], "total": 500}],
          "subtotals": [400, 100],
          "subtotal_total": 500,
        }
      ],
      "net_per_column": [400, 100],
      "net_total": 500,
      "period": {"start": "2026-07-01", "end": "2026-09-30"},
    }
    [call] = matrices.await_args_list
    assert call.args[1:] == (ledger.company_id, str(ledger.period_id), "6")
    assert call.kwargs == {**Q3, "budget_id": None}

  async def test_no_untagged_column_when_everything_is_tagged(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(PNL, params={"period_id": str(ledger.period_id), "from_date": "2026-07-01", "to_date": "2026-07-31"})
    assert [c["code"] for c in res.json()["data"]["columns"]] == ["P100"]
    assert res.json()["data"]["net_per_column"] == [400]

  async def test_exports_the_window_it_was_asked_for_and_states_it_in_the_file(
    self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]
  ) -> None:
    res = await client.get(f"{PNL}/xlsx", params={"period_id": str(ledger.period_id), **Q3})
    [(name, rows)] = sheets_of(res).items()
    assert name == "Resultat per Projekt"
    assert rows == [
      ["Grupp", "Konto", "Benämning", "P100 Villa Almgren", "(Utan dimension)", "Totalt"],
      ["Period: 2026-07-01 till 2026-09-30", "", "", "", "", ""],
      [INCOME, "3001", "Försäljning", 400, 100, 500],
      ["Resultat", "", "Beräknat resultat", 400, 100, 500],
    ]
    assert "resultat-per-dimension-testbolaget-ab-20260930.xlsx" in res.headers["content-disposition"]
    assert ledger_leases == ["report_export"]

  async def test_a_failure_is_the_generic_report_error(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dimension_pnl, "generate_dimension_pnl", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(PNL, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")


class TestTheBudgetView:
  async def test_400_for_a_budget_id_that_is_no_id_and_the_budget_reaches_the_report(self, client: httpx.AsyncClient, ledger: Books) -> None:
    period = {"period_id": str(ledger.period_id)}
    bad = await client.get(PNL, params={**period, "budget_id": "x"})
    assert (bad.status_code, bad.json()) == (400, {"error": "budget_id must be a budget id"})
    budget = await q3_budget(ledger)
    data = (await client.get(PNL, params={**period, **Q3, "budget_id": budget})).json()["data"]
    assert data["budget"] == {
      "budget_id": budget,
      "name": "Budget 2026",
      "is_default": True,
      "applied": True,
      "from_month": "2026-07",
      "to_month": "2026-09",
    }
    [row] = data["groups"][0]["rows"]
    assert (row["budget_values"], row["budget_total"]) == ([300, 50], 350)
    assert (data["budget_net_per_column"], data["budget_net_total"]) == ([300, 50], 350)

  async def test_a_budget_of_no_or_another_year_is_refused(self, client: httpx.AsyncClient, ledger: Books) -> None:
    other_year = await ledger.insert("fiscal_periods", name="2027", period_start="2027-01-01", period_end="2027-12-31")
    for budget, status, code in (
      (str(uuid4()), 404, "BUDGET_NOT_FOUND"),
      (await a_budget(ledger, fiscal_period_id=other_year), 400, "BUDGET_OTHER_FISCAL_YEAR"),
    ):
      res = await client.get(PNL, params={"period_id": str(ledger.period_id), "budget_id": budget})
      assert (res.status_code, res.json()["error"]["code"]) == (status, code)

  async def test_a_window_that_cuts_a_month_gets_no_budget_figures_and_says_why(self, client: httpx.AsyncClient, ledger: Books) -> None:
    query = {"period_id": str(ledger.period_id), "to_date": "2026-09-15", "budget_id": await q3_budget(ledger)}
    data = (await client.get(PNL, params=query)).json()["data"]
    assert data["budget"]["applied"] is False
    assert "budget_net_total" not in data
    [rows] = sheets_of(await client.get(f"{PNL}/xlsx", params=query)).values()
    assert rows[2][0] == "Budget Budget 2026: jämförs bara för hela månader, välj ett fönster som börjar och slutar med en hel månad"

  async def test_an_account_and_a_value_with_only_a_budget_get_their_row_and_column(self, client: httpx.AsyncClient, ledger: Books) -> None:
    await ledger.accounts(k5010="Lokalhyra")
    budget = await a_budget(ledger, ("5010", "2026-08", 80, {"6": "P200"}))
    data = (await client.get(PNL, params={"period_id": str(ledger.period_id), **Q3, "budget_id": budget})).json()["data"]
    assert [c["code"] for c in data["columns"]] == ["P100", "P200", None]
    [rent] = data["groups"][1]["rows"]
    assert (rent["account_name"], rent["values"], rent["budget_values"]) == ("Lokalhyra", [0, 0, 0], [0, -80, 0])

  async def test_exports_utfall_budget_and_avvikelse_as_three_sheets(self, client: httpx.AsyncClient, ledger: Books) -> None:
    query = {"period_id": str(ledger.period_id), **Q3, "budget_id": await q3_budget(ledger)}
    sheets = sheets_of(await client.get(f"{PNL}/xlsx", params=query))
    assert list(sheets) == ["Utfall", "Budget", "Avvikelse"]
    assert sheets["Budget"][2][0] == "Budget Budget 2026: 2026-07 till 2026-09"
    rows = {name: next(row for row in found if row[1] == "3001") for name, found in sheets.items()}
    assert rows == {
      "Utfall": [INCOME, "3001", "Försäljning", 400, 100, 500],
      "Budget": [INCOME, "3001", "Försäljning", 300, 50, 350],
      "Avvikelse": [INCOME, "3001", "Försäljning", 100, 50, 150],
    }


class TestGeneralLedgerAccounts:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(ACCOUNTS)).status_code == 401

  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, overviews: AsyncMock) -> None:
    res = await client.get(ACCOUNTS)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "REPORT_PERIOD_REQUIRED")
    overviews.assert_not_awaited()

  async def test_answers_400_when_the_range_falls_outside_the_period_or_the_filter_is_half_given(
    self, client: httpx.AsyncClient, books: Books, overviews: AsyncMock
  ) -> None:
    for query in ({"from_date": "2025-06-01"}, {"dim_no": "6"}, {"dim_code": "P1"}, {"dim_no": "6", "dim_code": '"{'}):
      res = await client.get(ACCOUNTS, params={"period_id": str(books.period_id), **query})
      assert res.status_code == 400, query
    overviews.assert_not_awaited()

  @pytest.mark.parametrize("summaries", [False, True])
  async def test_the_account_range_the_window_and_the_dimension_filter_reach_the_overview(
    self, client: httpx.AsyncClient, ledger: Books, overviews: AsyncMock, summaries: bool
  ) -> None:
    if summaries:
      await rebuild_summaries(ledger)
    res = await client.get(
      ACCOUNTS,
      params={"period_id": str(ledger.period_id), "account_from": "1900", "account_to": "1999", **Q3, "dim_no": "6", "dim_code": "P100"},
    )
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["period"] == {"start": "2026-07-01", "end": "2026-09-30"}
    [bank] = data["accounts"]
    [line] = bank.pop("lines")
    assert bank == {
      "account_number": "1930",
      "account_name": "Företagskonto",
      "opening_balance": 1_000,
      "closing_balance": 1_400,
      "total_debit": 400,
      "total_credit": 0,
      "line_count": 1,
    }
    assert {**line, "journal_entry_id": "*"} == {
      "date": "2026-07-10",
      "voucher_series": "A",
      "voucher_number": 2,
      "journal_entry_id": "*",
      "description": "Verifikat",
      "source_type": "manual",
      "debit": 400,
      "credit": 0,
      "balance": 1_400,
      "dimensions": {"6": "P100"},
    }
    [call] = overviews.await_args_list
    assert call.args[1:] == (ledger.company_id, str(ledger.period_id), "1900", "1999")
    assert call.kwargs == {"dimensions": {"6": "P100"}, **Q3}

  @pytest.mark.parametrize("summaries", [False, True])
  async def test_the_opening_balance_entry_is_the_ib_and_not_a_line(self, client: httpx.AsyncClient, books: Books, summaries: bool) -> None:
    ib = await books.verifikat("2026-01-01", ("1930", 250, 0), ("2010", 0, 250), source_type="opening_balance")
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": ib, "p": books.period_id})
    await books.verifikat("2026-03-01", ("1930", 50, 0), ("3001", 0, 50))
    if summaries:
      await rebuild_summaries(books)
    data = (await client.get(ACCOUNTS, params={"period_id": str(books.period_id)})).json()["data"]
    assert [(a["account_number"], a["opening_balance"], a["closing_balance"], a["line_count"], len(a["lines"])) for a in data["accounts"]] == [
      *(("1930", 250, 300, 1, 1), ("2010", -250, -250, 0, 0), ("3001", 0, -50, 1, 1)),
    ]
    assert data["accounts"][2]["account_name"] == "Konto 3001"

  async def test_a_larger_ledger_comes_without_its_lines(self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(general_ledger, "GENERAL_LEDGER_INLINE_LINES", 7)
    data = (await client.get(ACCOUNTS, params={"period_id": str(ledger.period_id)})).json()["data"]
    assert data["lines_included"] is False
    assert (sum(a["line_count"] for a in data["accounts"]), [a for a in data["accounts"] if "lines" in a]) == (8, [])

  async def test_answers_500_with_the_generic_report_error_when_the_overview_fails(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    failing = AsyncMock(side_effect=RuntimeError("get_trial_balance_aggregates failed: relation x"))
    monkeypatch.setattr(general_ledger, "generate_general_ledger_overview", failing)
    res = await client.get(ACCOUNTS, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")
    assert "relation x" not in res.text


async def rebuild_summaries(books: Books) -> None:
  """The day summaries of the lines written past their triggers, and the company marked as built."""
  company = {"c": books.company_id}
  for table, keys in (
    ("ledger_account_days", ""),
    ("ledger_dimension_days", ", t.key AS dim_no, t.value AS code"),
  ):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), company)
    names = ", dim_no, code" if keys else ""
    tags = "CROSS JOIN LATERAL jsonb_each_text(l.dimensions) t" if keys else ""
    await books.session.execute(
      text(f"""
        INSERT INTO {table} (company_id, fiscal_period_id, account_number, entry_date{names}, debit, credit, line_count)
        SELECT company_id, fiscal_period_id, account_number, entry_date{names}, sum(debit_amount), sum(credit_amount), count(*)
        FROM (SELECT e.company_id, e.fiscal_period_id, l.account_number, e.entry_date, l.debit_amount, l.credit_amount{keys}
              FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id {tags} WHERE e.company_id = :c) x
        GROUP BY company_id, fiscal_period_id, account_number, entry_date{names}
      """),
      company,
    )
  await books.session.execute(text("INSERT INTO ledger_account_days_companies (company_id) VALUES (:c) ON CONFLICT DO NOTHING"), company)


async def test_a_filtered_report_says_so_in_its_name_and_in_itself() -> None:
  both = {"10": "Å!", "6": "P001"}
  assert dimension_filter_file_suffix(both) == "-dim6-p001-dim10-a"
  assert dimension_filter_file_suffix({"6": "!!"}) == "-dim6"
  assert dimension_filter_file_suffix(None) == ""
  assert dimension_filter_disclosure(both) == "Filtrerad (dimension 6: P001, dimension 10: Å!), ej fullständig rapport"
  assert dimension_filter_partial_view({"6": "P001"}, scoped_opening_balances=True, balance_check=True) == {
    "complete": False,
    "disclosure": "Filtrerad (dimension 6: P001), ej fullständig rapport",
    "opening_balances": "dimension_scoped",
    "opening_balances_included": True,
    "is_balanced_meaningful": False,
  }


async def test_the_measures_of_a_report_without_a_budget_are_the_report() -> None:
  report = {"net_total": Decimal(1), "budget": {"applied": False}}
  assert dimension_pnl.dimension_pnl_measure(report, "deviation") is report


@pytest.mark.parametrize(
  ("from_date", "to_date", "window"),
  [
    ("2026-01-15", "2026-03-31", ("2026-01", "2026-03")),
    ("2026-02-01", "2026-12-20", ("2026-02", "2026-12")),
    ("2026-02-15", "2026-03-31", None),
    ("2026-02-01", "2026-03-30", None),
  ],
)
async def test_a_budget_compares_whole_months_and_the_periods_own_ends(from_date: str, to_date: str, window: tuple[str, str] | None) -> None:
  assert report_budget.whole_month_window(from_date, to_date, period_start="2026-01-15", period_end="2026-12-20") == window


async def test_a_blank_code_is_untagged() -> None:
  assert [dimension_pnl.normalize_code(raw) for raw in (" KS1 ", "  ", None)] == ["KS1", None, None]
