"""Ports of the route tests of src/app/api/reports/{general-ledger/xlsx,salary-journal,salary-journal/xlsx,statement-reconciliation},
over a real ledger and real salary runs where the TS mocked the generators, and the doors without a test of their own there:
journal-register/xlsx and monthly-breakdown."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.dates import stockholm_year_month
from api.reports import dimension_labels, general_ledger, monthly_breakdown, register_endpoints, salary_journal, statement_reconciliation
from api.tax.ink2 import engine as ink2_engine
from api.tax.ne_bilaga import engine as ne_engine
from api.tests.reports.conftest import Books, rebuild_summaries
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

LEDGER = "/reports/general-ledger/xlsx"
REGISTER = "/reports/journal-register/xlsx"
SALARY = "/reports/salary-journal"
MONTHS = "/reports/monthly-breakdown"
RECONCILIATION = "/reports/statement-reconciliation"
LEDGER_COLUMNS = ["Konto", "Kontonamn", "Datum", "Verifikat", "Beskrivning", "Källa", "Debet", "Kredit", "Saldo"]


def spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> AsyncMock:
  read = AsyncMock(wraps=getattr(module, name))
  monkeypatch.setattr(module, name, read)
  return read


def sheets_of(res: httpx.Response) -> dict[str, list[list[Any]]]:
  assert res.status_code == 200, res.text
  workbook = load_workbook(BytesIO(res.content))
  return {
    ws.title: [["" if v is None else v.date().isoformat() if isinstance(v, datetime) else v for v in row] for row in ws.iter_rows(values_only=True)]
    for ws in workbook.worksheets
  }


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """2025 leaves 500 on 1930; 2026 sells 1 000 in March and 400 in August for project P100, and pays 300 rent in August."""
  await books.accounts(k1930="Företagskonto", k3001="Försäljning")
  last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  await books.verifikat("2025-06-01", ("1930", 500, 0), ("2010", 0, 500), fiscal_period_id=last_year)
  await books.verifikat("2026-03-01", ("1930", 1_000, 0), ("3001", 0, 1_000))
  await books.verifikat("2026-08-15", ("1930", 400, 0), ("3001", 0, 400), dimensions={"6": "P100", "1": "KS01", "20": "X1"}, description="Faktura 1001")
  await books.verifikat("2026-08-20", ("5010", 300, 0), ("1930", 0, 300))
  return books


class TestGeneralLedgerXlsx:
  @pytest.fixture
  def ledgers(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    return spy(monkeypatch, general_ledger, "generate_general_ledger")

  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(LEDGER)).status_code == 401

  async def test_answers_400_without_a_period_or_with_half_a_dimension_filter(self, client: httpx.AsyncClient, books: Books, ledgers: AsyncMock) -> None:
    assert (await client.get(LEDGER)).status_code == 400
    assert (await client.get(LEDGER, params={"period_id": str(books.period_id), "dim_no": "6"})).status_code == 400
    ledgers.assert_not_awaited()

  async def test_adds_a_dimensioner_column_naming_each_tag_after_its_registry_dimension(self, client: httpx.AsyncClient, ledger: Books) -> None:
    for number, name in ((1, "Kostnadsställe"), (6, "Projekt")):
      await ledger.insert("dimensions", sie_dim_no=number, name=name)
    [rows] = sheets_of(await client.get(LEDGER, params={"period_id": str(ledger.period_id)})).values()
    assert rows[0] == [*LEDGER_COLUMNS, "Dimensioner"]
    assert [row[9] for row in rows if row[3] == "A3"] == ["Kostnadsställe KS01, Projekt P100, 20: X1"] * 2
    assert {row[9] for row in rows[1:] if row[3] != "A3"} == {""}

  async def test_leaves_the_file_as_it_was_for_a_ledger_with_no_tagged_line(
    self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch, ledger_leases: list[str]
  ) -> None:
    names = spy(monkeypatch, dimension_labels, "load_dimension_names")
    res = await client.get(LEDGER, params={"period_id": str(ledger.period_id), "to_date": "2026-03-31", "account_from": "1930", "account_to": "3000"})
    assert sheets_of(res) == {
      "Huvudbok": [
        LEDGER_COLUMNS,
        ["1930", "Företagskonto", "", "", "Ingående balans", "", 0, 0, 500],
        ["1930", "Företagskonto", "2026-03-01", "A2", "Verifikat", "manual", 1000, 0, 1500],
        ["1930", "Företagskonto", "", "", "Utgående balans", "", 1000, 0, 1500],
        ["2010", "Konto 2010", "", "", "Ingående balans", "", 0, 0, -500],
        ["2010", "Konto 2010", "", "", "Utgående balans", "", 0, 0, -500],
      ]
    }
    assert 'filename="huvudbok-testbolaget-ab-20260331.xlsx"' in res.headers["content-disposition"]
    names.assert_not_awaited()
    assert ledger_leases == ["report_export"]

  async def test_lines_before_the_range_roll_into_its_opening_balance(self, client: httpx.AsyncClient, ledger: Books) -> None:
    params = {"period_id": str(ledger.period_id), "from_date": "2026-08-01", "account_from": "1930", "account_to": "1930"}
    [rows] = sheets_of(await client.get(LEDGER, params=params)).values()
    assert [row[3:9] for row in rows[1:]] == [
      ["", "Ingående balans", "", 0, 0, 1500],
      ["A3", "Faktura 1001", "manual", 400, 0, 1900],
      ["A4", "Verifikat", "manual", 0, 300, 1600],
      ["", "Utgående balans", "", 400, 300, 1600],
    ]

  async def test_a_filtered_ledger_says_so_on_its_first_row(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(LEDGER, params={"period_id": str(ledger.period_id), "dim_no": "6", "dim_code": "P100"})
    [rows] = sheets_of(res).values()
    assert "P100" in rows[1][0]
    assert rows[1][1:] == ["", "", "", "Ingående balans avser endast objektets egna IB-rader", "", "", "", "", ""]
    assert [(row[0], row[8]) for row in rows if row[4] == "Utgående balans"] == [("1930", 400), ("3001", -400)]

  async def test_an_unknown_period_is_an_empty_file(self, client: httpx.AsyncClient, books: Books) -> None:
    assert sheets_of(await client.get(LEDGER, params={"period_id": "period-1"})) == {"Huvudbok": [LEDGER_COLUMNS]}


class TestJournalRegisterXlsx:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(REGISTER)).status_code == 401

  async def test_answers_400_without_a_period(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(REGISTER)
    assert (res.status_code, res.json()) == (400, {"error": "period_id is required"})

  async def test_lists_every_verifikat_in_registration_order(self, client: httpx.AsyncClient, books: Books, ledger_leases: list[str]) -> None:
    await books.accounts(k1930="Företagskonto")
    opening = await books.verifikat("2026-01-01", ("2010", 0, 500), ("1930", 500, 0), voucher_series="B", source_type="opening_balance")
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": books.period_id})
    await books.verifikat("2026-02-02", ("1930", 0, 20), ("5010", 20, 0), voucher_number=10)
    await books.verifikat("2026-03-03", ("1930", 0, 9), ("5010", 9, 0), voucher_number=9, status="reversed", description="Bensin")
    await books.verifikat("2026-04-04", ("1930", 1, 0), ("5010", 0, 1), voucher_number=0, status="draft")
    res = await client.get(REGISTER, params={"period_id": str(books.period_id)})
    assert sheets_of(res) == {
      "Grundbok": [
        ["Verifikat", "Datum", "Beskrivning", "Källa", "Status", "Konto", "Kontonamn", "Debet", "Kredit"],
        ["A9", "2026-03-03", "Bensin", "manual", "reversed", "1930", "Företagskonto", 0, 9],
        ["A9", "2026-03-03", "Bensin", "manual", "reversed", "5010", "Konto 5010", 9, 0],
        ["A10", "2026-02-02", "Verifikat", "manual", "posted", "1930", "Företagskonto", 0, 20],
        ["A10", "2026-02-02", "Verifikat", "manual", "posted", "5010", "Konto 5010", 20, 0],
        ["B1", "2026-01-01", "Verifikat", "opening_balance", "posted", "1930", "Företagskonto", 500, 0],
        ["B1", "2026-01-01", "Verifikat", "opening_balance", "posted", "2010", "Konto 2010", 0, 500],
      ]
    }
    assert 'filename="grundbok-testbolaget-ab-20261231.xlsx"' in res.headers["content-disposition"]
    assert ledger_leases == ["report_export"]


type AddSalary = Callable[..., Awaitable[str]]


@pytest.fixture
def add_salary(books: Books) -> AddSalary:
  """One employee's row on the booked run of a month; an employee is made the first time a name is seen."""
  employees: dict[str, str] = {}
  runs: dict[tuple[int, int], str] = {}

  async def add(name: str, gross: int, *, year: int = 2026, month: int = 8, status: str = "booked", employee: dict[str, Any] | None = None, **row: Any) -> str:
    first, last = name.split()
    if name not in employees:
      stored = {"first_name": first, "last_name": last, "personnummer": name, "personnummer_last4": "1234", "employment_start": "2020-01-01"}
      employees[name] = await books.insert("employees", **{**stored, "employment_type": "employee", **(employee or {})})
    if (year, month) not in runs:
      runs[year, month] = await books.insert("salary_runs", period_year=year, period_month=month, payment_date=f"{year}-{month:02d}-25", status=status)
    figures = {
      "gross_salary": gross,
      "tax_withheld": 100,
      "net_salary": gross - 100,
      "avgifter_amount": 10,
      "vacation_accrual": 5,
      "vacation_accrual_avgifter": 1,
    }
    stored = {"employment_degree": 100, "monthly_salary": gross, "salary_type": "monthly", "personnel_category": "tjansteman"}
    await books.insert(
      "salary_run_employees",
      salary_run_id=runs[year, month],
      employee_id=employees[name],
      **{**stored, **figures, **row},
    )
    return employees[name]

  return add


@pytest.fixture
def journals(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, salary_journal, "generate_salary_journal")


@pytest.fixture
def new_years_night(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(register_endpoints, "stockholm_year_month", lambda: stockholm_year_month(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)))


class TestSalaryJournal:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, journals: AsyncMock) -> None:
    assert (await anonymous.get(SALARY, params={"year": "2026"})).status_code == 401
    journals.assert_not_awaited()

  async def test_reports_the_year_and_months_asked_for(self, client: httpx.AsyncClient, books: Books, add_salary: AddSalary, journals: AsyncMock) -> None:
    for month in (1, 2, 3, 4):
      await add_salary("Anna Ek", 1_000 * month, year=2025, month=month)
    await add_salary("Anna Ek", 9_000, year=2026, month=2)
    res = await client.get(SALARY, params={"year": "2025", "month_from": "2", "month_to": "3"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert [(r["periodYear"], r["periodMonth"], r["grossSalary"]) for r in data["rows"]] == [(2025, 2, 2000), (2025, 3, 3000)]
    assert data["period"] == {"year": 2025, "monthFrom": 2, "monthTo": 3}
    assert journals.await_args is not None
    assert journals.await_args.args[1:] == (books.company_id, 2025, 2, 3)

  async def test_a_row_carries_the_effective_figures_and_the_booked_category(self, client: httpx.AsyncClient, books: Books, add_salary: AddSalary) -> None:
    await add_salary("Örjan Ek", 200, employee={"personnel_category": "tjansteman"}, personnel_category="arbetare")
    anna = await add_salary("Anna Ek", 1_000, tax_withheld_override=150, avgifter_amount_override=20, sick_days="1.5", override_reason="Jämkning")
    await add_salary("Bo Ek", 5_000, month=9, status="draft")
    data = (await client.get(SALARY, params={"year": "2026"})).json()["data"]
    assert [(r["employeeName"], r["personnelCategory"]) for r in data["rows"]] == [("Anna Ek", "tjansteman"), ("Örjan Ek", "arbetare")]
    assert data["rows"][0] == {
      "employeeId": anna,
      "employeeName": "Anna Ek",
      "personnummerLast4": "1234",
      "employmentType": "employee",
      "personnelCategory": "tjansteman",
      "periodYear": 2026,
      "periodMonth": 8,
      "paymentDate": "2026-08-25",
      "grossSalary": 1000,
      "taxWithheld": 150,
      "netSalary": 850,
      "avgifterAmount": 20,
      "avgifterRate": 0.3142,
      "vacationAccrual": 5,
      "vacationAccrualAvgifter": 1,
      "totalEmployerCost": 1026,
      "sickDays": 1.5,
      "vabDays": 0,
      "parentalDays": 0,
      "vacationDaysTaken": 0,
      "salaryRunStatus": "booked",
    }
    assert data["totals"] == {
      "grossSalary": 1200,
      "taxWithheld": 250,
      "netSalary": 950,
      "avgifterAmount": 30,
      "vacationAccrual": 10,
      "vacationAccrualAvgifter": 2,
      "totalEmployerCost": 1242,
    }

  async def test_takes_the_swedish_year_when_none_is_given_also_on_new_years_night(
    self, client: httpx.AsyncClient, books: Books, journals: AsyncMock, new_years_night: None
  ) -> None:
    data = (await client.get(SALARY)).json()["data"]
    assert (data["rows"], data["groupTotals"], data["period"]) == ([], [], {"year": 2027})
    assert journals.await_args is not None
    assert journals.await_args.args[1:] == (books.company_id, 2027, None, None)

  async def test_answers_500_when_the_report_cannot_be_generated(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await client.get(SALARY, params={"year": "i fjol"})).status_code == 500
    monkeypatch.setattr(salary_journal, "generate_salary_journal", AsyncMock(side_effect=RuntimeError("boom")))
    assert (await client.get(SALARY, params={"year": "2026"})).status_code == 500


class TestSalaryJournalXlsx:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, journals: AsyncMock) -> None:
    assert (await anonymous.get(f"{SALARY}/xlsx", params={"year": "2026"})).status_code == 401
    journals.assert_not_awaited()

  async def test_takes_the_swedish_year_when_none_is_given_also_on_new_years_night(
    self, client: httpx.AsyncClient, books: Books, journals: AsyncMock, new_years_night: None
  ) -> None:
    res = await client.get(f"{SALARY}/xlsx")
    assert 'filename="lonejournal-testbolaget-ab-20271231.xlsx"' in res.headers["content-disposition"]
    assert journals.await_args is not None
    assert journals.await_args.args[1:] == (books.company_id, 2027, None, None)

  async def test_month_zero_is_a_month_in_the_name(self, client: httpx.AsyncClient, books: Books, journals: AsyncMock) -> None:
    res = await client.get(f"{SALARY}/xlsx", params={"year": "2026", "month_to": "0"})
    assert 'filename="lonejournal-testbolaget-ab-20260031.xlsx"' in res.headers["content-disposition"]

  async def test_puts_the_category_after_anstallning_and_leaves_it_empty_for_owners(
    self, client: httpx.AsyncClient, add_salary: AddSalary, ledger_leases: list[str]
  ) -> None:
    await add_salary("Anna Ek", 1_000, personnel_category="arbetare")
    await add_salary("Bo Ek", 1_000)
    await add_salary("Cia Ek", 1_000, employee={"employment_type": "company_owner"})
    res = await client.get(f"{SALARY}/xlsx", params={"year": "2026", "month_to": "9"})
    header, *rows = sheets_of(res)["Lönejournal"]
    column = header.index("Personalkategori")
    assert column == header.index("Anställning") + 1
    assert [row[column] for row in rows] == ["Arbetare", "Tjänsteman", ""]
    assert rows[0] == ["Anna Ek", "1234", "employee", "Arbetare", 2026, 8, "2026-08-25", 1000, 100, 900, 10, 5, 1, 1016, 0, 0, 0, 0, "booked"]
    assert 'filename="lonejournal-testbolaget-ab-20260931.xlsx"' in res.headers["content-disposition"]
    assert ledger_leases == ["report_export"]

  async def test_adds_a_totals_sheet_per_category_owners_and_board_on_their_own_rows(self, client: httpx.AsyncClient, add_salary: AddSalary) -> None:
    await add_salary("Anna Ek", 30_000, personnel_category="arbetare")
    await add_salary("Anna Ek", 31_000, month=9, personnel_category="arbetare")
    await add_salary("Bo Ek", 40_000)
    await add_salary("Cia Ek", 50_000, employee={"employment_type": "company_owner"})
    await add_salary("Dan Ek", 5_000, employee={"employment_type": "board_member"})
    header, *rows = sheets_of(await client.get(f"{SALARY}/xlsx", params={"year": "2026"}))["Summa per kategori"]
    amounts = ["Bruttolön", "Skatt", "Nettolön", "Arbetsgivaravgifter", "Semesterlönereservation", "Semesterskuld avgifter", "Total arbetsgivarkostnad"]
    assert header == ["Kategori", "Anställda", *amounts]
    assert [row[:3] for row in rows] == [["Arbetare", 1, 61000], ["Tjänstemän", 1, 40000], ["Företagsledare", 1, 50000], ["Styrelse", 1, 5000]]

  async def test_answers_500_with_a_message_when_the_report_cannot_be_generated(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(salary_journal, "generate_salary_journal", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(f"{SALARY}/xlsx", params={"year": "2026"})
    assert res.status_code == 500
    assert isinstance(res.json()["error"], str)


class TestMonthlyBreakdown:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(MONTHS)).status_code == 401

  async def test_answers_400_without_a_period_or_with_half_a_dimension_filter(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(MONTHS)).status_code == 400
    assert (await client.get(MONTHS, params={"period_id": str(books.period_id), "dim_no": "6"})).status_code == 400

  @pytest.mark.parametrize("read_from", ["lines", "summaries", "filtered lines"])
  async def test_every_read_agrees_on_every_class_and_on_a_closed_year(self, client: httpx.AsyncClient, books: Books, read_from: str) -> None:
    """Class 8 counts by each line's sign, 8999 not at all, a storno nets its original, and the bokslut is left out."""
    tagged = {"dimensions": {"6": "P100"}}
    await books.verifikat("2026-01-10", ("1930", 1_000, 0), ("3001", 0, 1_000), **tagged)
    await books.verifikat("2026-01-11", ("4010", 200, 0), ("7210", 50, 0), ("1930", 0, 250), **tagged)
    await books.verifikat("2026-03-01", ("8310", 0, 30), ("8410", 70, 0), ("1930", 40, 0), **tagged)
    reversed_entry = await books.verifikat("2026-04-01", ("5010", 99, 0), ("1930", 0, 99), status="reversed", **tagged)
    await books.verifikat("2026-04-02", ("5010", 0, 99), ("1930", 99, 0), source_type="storno", reverses_id=reversed_entry, **tagged)
    await books.verifikat("2026-12-31", ("3001", 1_000, 0), ("4010", 0, 200), ("2099", 0, 800), source_type="year_end", **tagged)
    await books.verifikat("2026-12-30", ("8999", 500, 0), ("2099", 0, 500), **tagged)
    if read_from == "summaries":
      await rebuild_summaries(books)
    params = {"period_id": str(books.period_id), **({"dim_no": "6", "dim_code": "P100"} if read_from == "filtered lines" else {})}
    res = await client.get(MONTHS, params=params)
    months = res.json()["data"]["months"]
    assert [m["label"] for m in months] == ["Jan", "Feb", "Mar", "Apr", "Maj", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dec"]
    assert {m["label"]: (m["income"], m["expenses"], m["net"]) for m in months if m["income"] or m["expenses"]} == {
      "Jan": (1000, 250, 750),
      "Mar": (30, 70, -40),
    }

  async def test_an_untagged_line_is_not_in_a_filtered_chart(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(MONTHS, params={"period_id": str(ledger.period_id), "dim_no": "6", "dim_code": "P100"})
    assert sum(m["income"] - m["expenses"] for m in res.json()["data"]["months"]) == 400

  async def test_a_broken_year_names_its_months_with_the_year(self) -> None:
    bucket = {"year": 2027, "month0": 0, "income": Decimal("10.005"), "expenses": Decimal(4)}
    months = monthly_breakdown.assemble_monthly_breakdown("2026-11-01", "2027-02-28", [bucket, bucket])["months"]
    assert [m["label"] for m in months] == ["Nov 2026", "Dec 2026", "Jan 2027", "Feb 2027"]
    assert months[2] == {"label": "Jan 2027", "income": Decimal("20.01"), "expenses": 8, "net": Decimal("12.01")}

  async def test_an_unknown_period_has_no_months(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(MONTHS, params={"period_id": str(uuid4())})).json() == {"data": {"months": []}}

  async def test_a_failed_read_is_an_error_and_not_a_chart_of_zeros(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monthly_breakdown.kpi_aggregates, "fetch_kpi_aggregates", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(MONTHS, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()) == (500, {"error": "Failed to generate monthly breakdown"})


class TestStatementReconciliation:
  @pytest_asyncio.fixture
  async def closed(self, books: Books) -> Books:
    """A closed 2025 with 442 000,90 on 2099."""
    year = await books.insert("fiscal_periods", name="Räkenskapsår 2025", period_start="2025-01-01", period_end="2025-12-31", is_closed=True)
    await books.verifikat("2025-05-01", ("1930", "442000.90", 0), ("3001", 0, "442000.90"), fiscal_period_id=year)
    await books.verifikat("2025-12-31", ("3001", "442000.90", 0), ("2099", 0, "442000.90"), fiscal_period_id=year, source_type="year_end")
    books.period_id = year  # type: ignore[assignment]
    return books

  def declares(self, monkeypatch: pytest.MonkeyPatch, result: int) -> None:
    monkeypatch.setattr(ink2_engine, "generate_ink2_declaration", AsyncMock(return_value={"ink2r": {"7450": result, "7550": 0}}))

  async def test_answers_401_when_unauthenticated(self, anonymous: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    reconcile = spy(monkeypatch, statement_reconciliation, "reconcile_statements")
    assert (await anonymous.get(RECONCILIATION, params={"period_id": str(uuid4())})).status_code == 401
    reconcile.assert_not_awaited()

  async def test_answers_400_without_period_id(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(RECONCILIATION)
    assert res.status_code == 400
    assert "period_id" in res.json()["error"]

  async def test_answers_404_when_the_fiscal_period_does_not_exist(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(RECONCILIATION, params={"period_id": "missing"})).status_code == 404

  async def test_returns_the_figures_and_the_reconciled_flag(self, client: httpx.AsyncClient, closed: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await closed.settings(entity_type="aktiebolag")
    self.declares(monkeypatch, 441_998)
    res = await client.get(RECONCILIATION, params={"period_id": str(closed.period_id)})
    assert res.status_code == 200
    assert res.json() == {
      "fiscalYear": {"id": str(closed.period_id), "name": "Räkenskapsår 2025", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True},
      "figures": [
        {"surface": "Bokfört resultat (konto 2099)", "family": "ledger", "aretsResultat": 442000},
        {"surface": "INK2R (3.26/3.27)", "family": "statutory", "aretsResultat": 441998},
        {
          "surface": "Resultaträkning",
          "family": "operational",
          "aretsResultat": 442000,
          "note": "Visar resultatet före bokslutsdispositioner och skatt.",
        },
      ],
      "disagreements": [],
      "isReconciled": True,
    }

  async def test_surfaces_a_disagreement_rather_than_hiding_it(self, client: httpx.AsyncClient, closed: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await closed.settings(entity_type="aktiebolag")
    self.declares(monkeypatch, 0)
    body = (await client.get(RECONCILIATION, params={"period_id": str(closed.period_id)})).json()
    assert body["isReconciled"] is False
    assert body["disagreements"] == [
      "INK2R (3.26/3.27) visar 0 kr medan bokföringen visar 442000 kr på konto 2099. Deklarationen stämmer inte med det fastställda bokslutet."
    ]

  async def test_a_declaration_that_cannot_be_made_is_a_finding(self, client: httpx.AsyncClient, closed: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await closed.settings(entity_type="enskild_firma")
    monkeypatch.setattr(ne_engine, "generate_ne_declaration", AsyncMock(side_effect=RuntimeError("closing_entry_id saknas")))
    body = (await client.get(RECONCILIATION, params={"period_id": str(closed.period_id)})).json()
    assert (body["figures"][1]["surface"], body["figures"][1]["aretsResultat"]) == ("NE-bilaga (R11)", None)
    assert "closing_entry_id saknas" in body["disagreements"][0]
    assert body["isReconciled"] is False

  async def test_an_open_year_flags_nothing_and_a_form_without_a_declaration_says_so(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.settings(entity_type="ideell_forening")
    body = (await client.get(RECONCILIATION, params={"period_id": str(books.period_id)})).json()
    assert body["figures"][0]["note"] == "Räkenskapsåret är inte stängt, så resultatet ligger kvar på resultatkontona."
    assert body["figures"][1] == {
      "surface": "Deklaration",
      "family": "statutory",
      "aretsResultat": None,
      "note": "Ingen deklarationsblankett stöds för den här företagsformen.",
    }
    assert body["isReconciled"] is True
