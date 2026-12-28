"""Ports of src/app/api/reports/income-statement/__tests__/route.test.ts and xlsx.test.ts, .../resultatrapport/__tests__/budget.test.ts
and xlsx.test.ts, and the resultatrapport's doors of src/app/api/reports/__tests__/operational-report-period-doors.test.ts, over a
real ledger where the TS mocked the generators."""

from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.reports import data_status, income_statement, resultatrapport
from api.reports.repository import ReportRepository
from api.tests.reports.conftest import Books, pdf_text
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

STATEMENT = "/reports/income-statement"
RAPPORT = "/reports/resultatrapport"
H1 = {"from_date": "2026-01-01", "to_date": "2026-06-30"}


def spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> AsyncMock:
  read = AsyncMock(wraps=getattr(module, name))
  monkeypatch.setattr(module, name, read)
  return read


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, income_statement, "generate_income_statement")


@pytest.fixture
def statuses(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, data_status, "build_report_data_status")


@pytest.fixture
def rapports(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, resultatrapport, "generate_resultatrapport")


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """2026: 1 000 sold and 400 rent in March, 250 more sold in May on project P001. 8411 and the year-end entries come per test."""
  await books.accounts(k3001="Försäljning", k5010="Lokalhyra", k8410="Räntekostnader", k8811="Avsättning till periodiseringsfond", k8910="Skatt på resultatet")
  await books.verifikat("2026-03-10", ("1930", 1_000, 0), ("3001", 0, 1_000))
  await books.verifikat("2026-03-12", ("5010", 400, 0), ("1930", 0, 400))
  await books.verifikat("2026-05-02", ("1930", 250, 0), ("3001", 0, 250), dimensions={"6": "P001"})
  return books


@pytest_asyncio.fixture
async def class8(ledger: Books) -> Books:
  """Interest, an appropriation and tax booked by hand, and last year's figures."""
  await ledger.verifikat("2026-12-31", ("8410", 2_000, 0), ("1930", 0, 2_000))
  await ledger.verifikat("2026-12-31", ("8811", 50_000, 0), ("2129", 0, 50_000))
  await ledger.verifikat("2026-12-31", ("8910", 68_000, 0), ("2510", 0, 68_000))
  last_year = await ledger.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  await ledger.verifikat("2025-06-01", ("1930", 900, 0), ("3001", 0, 900), fiscal_period_id=last_year)
  await ledger.verifikat("2025-06-02", ("8410", 100, 0), ("1930", 0, 100), fiscal_period_id=last_year)
  return ledger


async def budget_of(books: Books, *lines: tuple[str, str, int], **columns: Any) -> str:
  budget = await books.insert("budgets", **{"fiscal_period_id": books.period_id, "name": "Budget 2026", "is_default": True, **columns})
  for account, month, amount in lines:
    await books.insert("budget_lines", budget_id=budget, account_number=account, month=f"{month}-01", amount=amount, dimensions={})
  return budget


def sheets_of(res: httpx.Response) -> dict[str, list[list[Any]]]:
  assert res.status_code == 200, res.text
  workbook = load_workbook(BytesIO(res.content))
  return {ws.title: [["" if cell is None else cell for cell in row] for row in ws.iter_rows(values_only=True)] for ws in workbook.worksheets}


class TestIncomeStatement:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, statements: AsyncMock, statuses: AsyncMock) -> None:
    assert (await anonymous.get(STATEMENT, params={"period_id": str(uuid4())})).status_code == 401
    statements.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, statements: AsyncMock, statuses: AsyncMock) -> None:
    res = await client.get(STATEMENT)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "REPORT_PERIOD_REQUIRED")
    statements.assert_not_awaited()
    statuses.assert_not_awaited()

  @pytest.mark.parametrize("params", [{"from_date": "2025-12-01", "to_date": "2026-03-31"}, {"dim_no": "6"}])
  async def test_answers_400_for_a_range_outside_the_rakenskapsar_or_half_a_dimension_filter(
    self, client: httpx.AsyncClient, books: Books, statements: AsyncMock, statuses: AsyncMock, params: dict[str, str]
  ) -> None:
    assert (await client.get(STATEMENT, params={"period_id": str(books.period_id), **params})).status_code == 400
    statements.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_a_repeated_date_is_read_as_its_first_value(self, client: httpx.AsyncClient, ledger: Books, statements: AsyncMock) -> None:
    params = [("period_id", str(ledger.period_id)), ("from_date", "2026-05-01"), ("from_date", "x"), ("to_date", "2026-05-31"), ("to_date", "2020-01-01")]
    assert (await client.get(STATEMENT, params=params)).status_code == 200
    assert statements.await_args is not None
    window = {key: statements.await_args.kwargs[key] for key in ("from_date", "to_date")}
    assert window == {"from_date": "2026-05-01", "to_date": "2026-05-31"}

  async def test_returns_the_report_with_the_data_status_over_the_same_range_built_once(
    self, client: httpx.AsyncClient, ledger: Books, statuses: AsyncMock
  ) -> None:
    window = {"from_date": "2026-05-01", "to_date": "2026-05-31"}
    res = await client.get(STATEMENT, params={"period_id": str(ledger.period_id), **window})
    assert res.status_code == 200
    data = res.json()["data"]
    # The window's movements, not the year to date the closing columns hold.
    assert (data["total_revenue"], data["total_expenses"], data["net_result"]) == (250, 0, 250)
    assert data["period"] == {"start": "2026-05-01", "end": "2026-05-31"}
    assert res.json()["data_status"]["range"] == {"from": "2026-05-01", "to": "2026-05-31"}
    [call] = statuses.await_args_list
    assert call.args[1:] == (ledger.company_id,)
    assert call.kwargs == {"period_id": str(ledger.period_id), **window}

  async def test_every_line_of_the_result_with_its_definition_the_bokslut_left_out(self, client: httpx.AsyncClient, class8: Books) -> None:
    await class8.verifikat("2026-02-01", ("1930", 30, 0), ("3740", 0, "10.10"), ("3990", 0, "19.90"))
    # 6600 has no group of its own: the catch-all keeps it in the total. 8999 and the year-end entry stay out.
    await class8.verifikat("2026-02-02", ("6600", 5, 0), ("1930", 0, 5))
    await class8.verifikat("2026-12-31", ("8999", 77, 0), ("2099", 0, 77))
    await class8.verifikat("2026-12-31", ("7832", 11, 0), ("1229", 0, 11), source_type="year_end")
    data = (await client.get(STATEMENT, params={"period_id": str(class8.period_id)})).json()["data"]
    assert [(s["title"], s["subtotal"]) for s in data["revenue_sections"]] == [
      ("Huvudintäkter", 1250),
      ("Intäktskorrigeringar", 10.1),
      ("Övriga rörelseintäkter", 19.9),
    ]
    assert [(s["title"], s["subtotal"]) for s in data["expense_sections"]] == [("Lokalkostnader", 400), ("Övriga kostnader", 5)]
    assert [s["title"] for s in data["financial_sections"]] == ["Räntekostnader", "Bokslutsdispositioner", "Skatter och årets resultat"]
    assert (data["total_revenue"], data["total_expenses"], data["total_financial"]) == (1280, 405, -120_000)
    assert (data["nettoomsattning"], data["aktiverat_arbete"], data["ovriga_rorelseintakter"]) == (1260.1, 0, 19.9)
    assert (data["rorelseresultat"], data["net_result"]) == (875, -119_125)
    assert data["period"] == {"start": "2026-01-01", "end": "2026-12-31"}
    assert list(data["definitions"])[0] == "basis"
    assert data["definitions"]["net_result"]["definition"].startswith("Resultat före bokslutstransaktioner: rorelseresultat")

  async def test_keeps_the_data_status_company_wide_under_a_dimension_filter(
    self, client: httpx.AsyncClient, ledger: Books, statements: AsyncMock, statuses: AsyncMock
  ) -> None:
    res = await client.get(STATEMENT, params={"period_id": str(ledger.period_id), "dim_no": "6", "dim_code": "P001"})
    assert (res.status_code, res.json()["data"]["net_result"]) == (200, 250)
    assert statements.await_args is not None and statuses.await_args is not None
    assert statements.await_args.kwargs == {"from_date": None, "to_date": None, "dimensions": {"6": "P001"}}
    assert statuses.await_args.kwargs == {"period_id": str(ledger.period_id), "from_date": None, "to_date": None}

  async def test_still_answers_with_the_report_when_the_data_status_could_not_be_read(
    self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(data_status, "_build", AsyncMock(side_effect=RuntimeError("bank connection read failed")))
    body = (await client.get(STATEMENT, params={"period_id": str(ledger.period_id)})).json()
    assert body["data"]["net_result"] == 850
    assert body["data_status"]["unavailable"] is True

  async def test_answers_500_when_the_generator_fails(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(income_statement, "generate_income_statement", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(STATEMENT, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")


class TestIncomeStatementXlsx:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, statements: AsyncMock) -> None:
    assert (await anonymous.get(f"{STATEMENT}/xlsx", params={"period_id": str(uuid4())})).status_code == 401
    statements.assert_not_awaited()

  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, statements: AsyncMock) -> None:
    assert (await client.get(f"{STATEMENT}/xlsx")).status_code == 400
    statements.assert_not_awaited()

  async def test_names_the_bottom_line_resultat_fore_bokslutstransaktioner(self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]) -> None:
    res = await client.get(f"{STATEMENT}/xlsx", params={"period_id": str(ledger.period_id)})
    assert sheets_of(res)["Sammanfattning"][1:] == [
      ["Sammanfattning", "", "Rörelseresultat", 850],
      ["Sammanfattning", "", "Resultat före bokslutstransaktioner", 850],
    ]
    assert 'filename="resultatrakning-testbolaget-ab-20261231.xlsx"' in res.headers["content-disposition"]
    assert ledger_leases == ["report_export"]

  async def test_gives_bokslutsdispositioner_and_skatter_sheets_of_their_own(self, client: httpx.AsyncClient, class8: Books) -> None:
    sheets = sheets_of(await client.get(f"{STATEMENT}/xlsx", params={"period_id": str(class8.period_id)}))
    assert list(sheets) == ["Intäkter", "Kostnader", "Finansiella poster", "Bokslutsdispositioner", "Skatter", "Sammanfattning"]
    assert sheets["Kostnader"] == [
      ["Sektion", "Konto", "Kontonamn", "Belopp"],
      ["Lokalkostnader", "5010", "Lokalhyra", 400],
      ["Lokalkostnader", "", "Summa Lokalkostnader", 400],
      ["Rörelsekostnader", "", "Summa rörelsekostnader", 400],
    ]
    assert sheets["Finansiella poster"][1:] == [
      ["Räntekostnader", "8410", "Räntekostnader", -2000],
      ["Räntekostnader", "", "Summa Räntekostnader", -2000],
      ["Finansiella poster", "", "Summa finansiella poster", -2000],
    ]
    assert sheets["Skatter"][-1] == ["Skatter", "", "Summa skatter", -68_000]
    assert sheets["Sammanfattning"][1:] == [
      ["Sammanfattning", "", "Rörelseresultat", 850],
      ["Sammanfattning", "", "Resultat efter finansiella poster", -1150],
      ["Sammanfattning", "", "Bokslutsdispositioner", -50_000],
      ["Sammanfattning", "", "Skatt på årets resultat", -68_000],
      ["Sammanfattning", "", "Resultat före bokslutstransaktioner", -119_150],
    ]

  async def test_a_filtered_export_says_so_on_every_sheet_and_in_its_name(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(f"{STATEMENT}/xlsx", params={"period_id": str(ledger.period_id), "dim_no": "6", "dim_code": "P001"})
    for rows in sheets_of(res).values():
      assert rows[1] == ["Filtrerad (dimension 6: P001), ej fullständig rapport", "", "", ""]
    assert "resultatrakning-dim6-p001-testbolaget-ab-20261231.xlsx" in res.headers["content-disposition"]


class TestIncomeStatementPdf:
  async def test_prints_the_blocks_costs_negated_and_the_summary(self, client: httpx.AsyncClient, class8: Books) -> None:
    res = await client.get(f"{STATEMENT}/pdf", params={"period_id": str(class8.period_id)})
    assert (res.status_code, res.headers["content-type"]) == (200, "application/pdf")
    assert 'filename="resultatrakning-2026-01-01--2026-12-31-utkast.pdf"' in res.headers["content-disposition"]
    printed = pdf_text(res)
    assert "Resultaträkning" in printed and "Arbetsutkast: ej undertecknat" in printed
    for line in (
      "Summa rörelsekostnader -400,00",
      "Summa skatter -68 000,00",
      "Resultat efter finansiella poster -1 150,00",
      "Skatt på årets resultat -68 000,00",
    ):
      assert line in printed, line

  async def test_refuses_without_settings_or_with_an_unreadable_period(self, client: httpx.AsyncClient, books: Books) -> None:
    for url in (f"{STATEMENT}/pdf", f"{RAPPORT}/pdf"):
      assert (await client.get(url)).json() == {"error": "period_id is required"}
      unreadable = await client.get(url, params={"period_id": str(uuid4())})
      assert (unreadable.status_code, unreadable.json()["error"][:22]) == (400, "Räkenskapsperioden kun")
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    for url in (f"{STATEMENT}/pdf", f"{RAPPORT}/pdf"):
      res = await client.get(url, params={"period_id": str(books.period_id)})
      assert (res.status_code, res.json()) == (404, {"error": "Företagsinställningar saknas"})


@pytest.mark.parametrize("url", [RAPPORT, f"{RAPPORT}/xlsx"])
class TestPeriodDoors:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, rapports: AsyncMock, url: str) -> None:
    assert (await anonymous.get(url, params={"period_id": str(uuid4())})).status_code == 401
    rapports.assert_not_awaited()

  async def test_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, rapports: AsyncMock, url: str) -> None:
    res = await client.get(url)
    assert (res.status_code, res.json()) == (400, {"error": "period_id is required"})
    rapports.assert_not_awaited()

  async def test_an_unreadable_period_id_is_the_databases_refusal(self, client: httpx.AsyncClient, books: Books, rapports: AsyncMock, url: str) -> None:
    res = await client.get(url, params={"period_id": "not-a-uuid"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    rapports.assert_not_awaited()

  async def test_404_for_a_period_that_is_not_the_active_companys_logged_at_warn(
    self, client: httpx.AsyncClient, books: Books, rapports: AsyncMock, url: str
  ) -> None:
    other = await books.insert("fiscal_periods", name="2026", period_start="2026-01-01", period_end="2026-12-31", company_id=uuid4())
    with structlog.testing.capture_logs() as logged:
      res = await client.get(url, params={"period_id": other})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "PERIOD_NOT_FOUND")
    rapports.assert_not_awaited()
    assert any("PERIOD_NOT_FOUND" in str(line) for line in logged if line["log_level"] == "warning")
    assert not [line for line in logged if line["log_level"] == "error" and "session-timeout" not in line["event"]]

  async def test_a_failed_period_read_is_a_5xx_never_a_404(
    self, client: httpx.AsyncClient, books: Books, rapports: AsyncMock, monkeypatch: pytest.MonkeyPatch, url: str
  ) -> None:
    monkeypatch.setattr(ReportRepository, "fiscal_period", AsyncMock(side_effect=RuntimeError("fetch failed")))
    with structlog.testing.capture_logs() as logged:
      res = await client.get(url, params={"period_id": str(books.period_id)})
    assert res.status_code == 503
    rapports.assert_not_awaited()
    assert any("fetch failed" in str(line) for line in logged if line["log_level"] == "error")

  async def test_generates_the_report_from_the_companys_own_period(self, client: httpx.AsyncClient, books: Books, rapports: AsyncMock, url: str) -> None:
    res = await client.get(url, params={"period_id": str(books.period_id), **H1})
    assert res.status_code == 200
    [call] = rapports.await_args_list
    assert call.args[1:] == (books.company_id, str(books.period_id))
    assert call.kwargs == {**H1, "dimensions": None, "budget_id": None}

  async def test_a_generation_failure_is_a_500_logged_at_error(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch, url: str
  ) -> None:
    monkeypatch.setattr(resultatrapport, "generate_resultatrapport", AsyncMock(side_effect=RuntimeError("connection reset")))
    with structlog.testing.capture_logs() as logged:
      res = await client.get(url, params={"period_id": str(books.period_id)})
    assert res.status_code == 500
    assert any("connection reset" in str(line) for line in logged if line["log_level"] == "error")


class TestResultatrapportBudget:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(RAPPORT, params={"period_id": str(uuid4()), "budget_id": str(uuid4())})).status_code == 401

  @pytest.mark.parametrize("url", [RAPPORT, f"{RAPPORT}/pdf", f"{RAPPORT}/xlsx"])
  async def test_400_for_a_budget_id_that_is_not_an_id(self, client: httpx.AsyncClient, books: Books, rapports: AsyncMock, url: str) -> None:
    res = await client.get(url, params={"period_id": str(books.period_id), "budget_id": "default"})
    assert (res.status_code, res.json()) == (400, {"error": "budget_id must be a budget id"})
    rapports.assert_not_awaited()

  @pytest.mark.parametrize("url", [RAPPORT, f"{RAPPORT}/pdf", f"{RAPPORT}/xlsx"])
  async def test_404_and_400_from_the_generator(self, client: httpx.AsyncClient, books: Books, url: str) -> None:
    missing = await client.get(url, params={"period_id": str(books.period_id), "budget_id": str(uuid4())})
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "BUDGET_NOT_FOUND")
    last_year = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
    other = await client.get(url, params={"period_id": str(books.period_id), "budget_id": await budget_of(books, fiscal_period_id=last_year)})
    assert (other.status_code, other.json()["error"]["code"]) == (400, "BUDGET_OTHER_FISCAL_YEAR")

  async def test_passes_the_budget_with_the_window_and_the_filter(self, client: httpx.AsyncClient, ledger: Books, rapports: AsyncMock) -> None:
    budget = await budget_of(ledger, ("3001", "2026-03", -1_000))
    res = await client.get(RAPPORT, params={"period_id": str(ledger.period_id), "budget_id": budget, **H1, "dim_no": "6", "dim_code": "P001"})
    assert res.status_code == 200
    [call] = rapports.await_args_list
    assert call.kwargs == {**H1, "dimensions": {"6": "P001"}, "budget_id": budget}
    data = res.json()["data"]
    # The untagged budget line is no part of the project's; nor is there a year before or a voucher range.
    assert data["net_result_budget"] == {"budget": 0, "deviation": 250, "deviation_percent": None}
    assert data["prior_period"] is None and "latest_vouchers" not in data

  async def test_the_sheet_adds_budget_avvikelse_and_avvikelse_percent_and_names_the_budget(self, client: httpx.AsyncClient, ledger: Books) -> None:
    # 5410 is budgeted and never booked: a row of its own.
    budget = await budget_of(ledger, ("3001", "2026-03", -1_000), ("5010", "2026-03", 500), ("5410", "2026-04", 60))
    params = {"period_id": str(ledger.period_id), "budget_id": budget}
    [(_, rows)] = sheets_of(await client.get(f"{RAPPORT}/xlsx", params=params)).items()
    assert rows[0] == ["Grupp", "Konto", "Kontonamn", "Aktuell period", "Budget", "Avvikelse", "Avvikelse %", "Föregående period"]
    assert [row[0] for row in rows[1:3]] == ["Senaste bokförda verifikat: A 3", "Budget Budget 2026: 2026-01 till 2026-12"]
    assert [row[1:] for row in rows[1:] if row[1]] == [
      ["3001", "Försäljning", 1250, 1000, 250, 0.25, 0],
      ["5010", "Lokalhyra", -400, -500, 100, 0.2, 0],
      ["5410", "", 0, -60, 60, 1, 0],
    ]
    assert rows[-1] == ["Resultat", "", "Beräknat resultat", 850, 440, 410, pytest.approx(0.9318), 0]
    # A window that cuts a month gets no budget figures, and says so.
    [(_, cut)] = sheets_of(await client.get(f"{RAPPORT}/xlsx", params={**params, "to_date": "2026-06-15"})).items()
    assert "Budget" not in cut[0]
    assert cut[2][0].startswith("Budget Budget 2026: jämförs bara för hela månader")

  async def test_the_pdf_turns_landscape_for_the_budget(self, client: httpx.AsyncClient, class8: Books) -> None:
    params = {"period_id": str(class8.period_id)}
    plain = await client.get(f"{RAPPORT}/pdf", params=params)
    assert 'filename="resultatrapport-2026-01-01--2026-12-31.pdf"' in plain.headers["content-disposition"]
    printed = pdf_text(plain)
    assert "3001 Försäljning 1 250,00 900,00" in printed
    assert "Resultat efter finansiella poster -1 150,00 800,00" in printed
    assert "AVVIKELSE" not in printed.upper()
    budget = await budget_of(class8, ("3001", "2026-03", -1_000))
    compared = pdf_text(await client.get(f"{RAPPORT}/pdf", params={**params, "budget_id": budget}))
    assert "3001 Försäljning 1 250,00 1 000,00 250,00 25,0 % 900,00" in compared
    assert "Budget Budget 2026: 2026-01 till 2026-12" in compared


class TestResultatrapportXlsx:
  async def test_lists_class_8_by_block_with_resultat_efter_finansiella_poster_between(self, client: httpx.AsyncClient, class8: Books) -> None:
    [(_, rows)] = sheets_of(await client.get(f"{RAPPORT}/xlsx", params={"period_id": str(class8.period_id)})).items()
    assert rows[1][0] == "Senaste bokförda verifikat: A 6"
    assert rows[2:] == [
      ["3 Rörelsens inkomster/intäkter", "3001", "Försäljning", 1250, 900],
      ["3 Rörelsens inkomster/intäkter", "", "Summa 3 Rörelsens inkomster/intäkter", 1250, 900],
      ["5 Övriga externa kostnader", "5010", "Lokalhyra", -400, 0],
      ["5 Övriga externa kostnader", "", "Summa 5 Övriga externa kostnader", -400, 0],
      ["Finansiella poster", "8410", "Räntekostnader", -2000, -100],
      ["Finansiella poster", "", "Summa finansiella poster", -2000, -100],
      ["Resultat", "", "Resultat efter finansiella poster", -1150, 800],
      ["Bokslutsdispositioner", "8811", "Avsättning till periodiseringsfond", -50_000, 0],
      ["Bokslutsdispositioner", "", "Summa bokslutsdispositioner", -50_000, 0],
      ["Skatter", "8910", "Skatt på resultatet", -68_000, 0],
      ["Skatter", "", "Summa skatter", -68_000, 0],
      ["Resultat", "", "Beräknat resultat", -119_150, 800],
    ]

  async def test_a_narrowed_window_compares_with_the_same_dates_last_year(self, client: httpx.AsyncClient, class8: Books) -> None:
    data = (await client.get(RAPPORT, params={"period_id": str(class8.period_id), "from_date": "2026-06-02", "to_date": "2026-06-02"})).json()["data"]
    assert data["prior_period"] == {"start": "2025-06-02", "end": "2025-06-02"}
    assert (data["net_result_current"], data["net_result_prior"]) == (0, -100)


class TestShiftDate:
  @pytest.mark.parametrize(("day", "shifted"), [("2026-03-15", "2025-03-15"), ("2028-02-29", "2027-02-28"), ("2029-02-28", "2028-02-28")])
  async def test_one_year_back_a_leap_day_clamped(self, day: str, shifted: str) -> None:
    assert resultatrapport.shift_date_one_year_back(day) == shifted
