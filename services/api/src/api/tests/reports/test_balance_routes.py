"""Ports of src/app/api/reports/balance-sheet/__tests__/route.test.ts, .../balansrapport/xlsx/__tests__/route.test.ts and the
balansrapport's doors of src/app/api/reports/__tests__/operational-report-period-doors.test.ts (the resultatrapport's come with
reports.api.01's second part), over a real ledger where the TS mocked the generators."""

import json
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.annual_report.ixbrl.k2_mapper import k2_br_section_for_account
from api.reports import balance_sheet, balansrapport, data_status
from api.reports.repository import ReportRepository
from api.tests.reports.conftest import Books, pdf_text
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

SHEET = "/reports/balance-sheet"
RAPPORT = "/reports/balansrapport"
K2_RUNS = json.loads(Path(__file__).with_name("k2_br_sections.expected.json").read_text())


def spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> AsyncMock:
  read = AsyncMock(wraps=getattr(module, name))
  monkeypatch.setattr(module, name, read)
  return read


@pytest.fixture
def sheets(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, balance_sheet, "generate_balance_sheet")


@pytest.fixture
def statuses(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, data_status, "build_report_data_status")


@pytest.fixture
def rapports(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  return spy(monkeypatch, balansrapport, "generate_balansrapport")


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """Inventarier 80 000 with 12 000 depreciated at the year's start and 4 000 more a quarter, and 500 on the BAS group header
  1200, which no post covers. The K2 total: 60 500 in assets, 60 500 in result."""
  await books.accounts(k1220="Inventarier", k1229="Ack avskr", k1200="Maskiner", k2099="Årets resultat")
  await books.verifikat("2026-01-01", ("1220", 80_000, 0), ("1229", 0, 12_000), ("2099", 0, 68_000), source_type="opening_balance")
  await books.verifikat("2026-03-31", ("7832", 4_000, 0), ("1229", 0, 4_000))
  await books.verifikat("2026-06-30", ("7832", 4_000, 0), ("1229", 0, 4_000))
  await books.verifikat("2026-07-01", ("1200", 500, 0), ("3001", 0, 500))
  return books


async def rows_of(res: httpx.Response, sheet: int = 0) -> list[list[Any]]:
  assert res.status_code == 200, res.text
  workbook = load_workbook(BytesIO(res.content))
  return [["" if cell is None else cell for cell in row] for row in workbook.worksheets[sheet].iter_rows(values_only=True)]


class TestBalanceSheet:
  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, sheets: AsyncMock, statuses: AsyncMock) -> None:
    assert (await anonymous.get(SHEET, params={"period_id": str(uuid4())})).status_code == 401
    sheets.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_answers_400_without_a_period_id(self, client: httpx.AsyncClient, books: Books, sheets: AsyncMock, statuses: AsyncMock) -> None:
    res = await client.get(SHEET)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "REPORT_PERIOD_REQUIRED")
    sheets.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_answers_400_when_from_date_is_after_to_date(self, client: httpx.AsyncClient, books: Books, sheets: AsyncMock, statuses: AsyncMock) -> None:
    res = await client.get(SHEET, params={"period_id": str(books.period_id), "from_date": "2026-07-01", "to_date": "2026-06-30"})
    assert res.status_code == 400
    sheets.assert_not_awaited()
    statuses.assert_not_awaited()

  async def test_returns_the_report_with_the_data_status_from_the_period_start_to_to_date(
    self, client: httpx.AsyncClient, ledger: Books, statuses: AsyncMock
  ) -> None:
    await ledger.settings(accounting_method="accrual")
    await ledger.insert("bank_connections", bank_name="Bank", provider="enable_banking", status="expired", last_synced_at="2026-05-20T06:00:00+00:00")
    for day in ("2026-05-21", "2026-06-02", "2026-08-01"):
      await ledger.insert("transactions", date=day, description="Kort", amount=-100, currency="SEK")
    res = await client.get(SHEET, params={"period_id": str(ledger.period_id), "from_date": "2026-04-01", "to_date": "2026-06-30"})
    assert res.status_code == 200
    body = res.json()
    assert body["data"]["total_assets"] == body["data"]["total_equity_liabilities"] == 60_000
    assert body["data"]["period"] == {"start": "2026-04-01", "end": "2026-06-30"}
    [section] = body["data"]["equity_liability_sections"]
    assert [(r["account_number"], r["account_name"], r["amount"]) for r in section["rows"]] == [
      ("2099", "Årets resultat", 68_000),
      ("", "Beräknat resultat", -8_000),
    ]
    status = body["data_status"]
    assert status["range"] == {"from": "2026-01-01", "to": "2026-06-30"}
    assert (status["accounting_method"], status["unbooked_transactions"], status["draft_entries"]) == ("accrual", 2, 0)
    assert (status["period"]["status"], status["preliminary"]) == ("open", True)
    assert status["bank"] == {"feed_status": "stopped", "last_sync_at": "2026-05-20T06:00:00+00:00", "stale": True, "reconciled_through": None}
    [call] = statuses.await_args_list
    assert call.kwargs == {"period_id": str(ledger.period_id), "to_date": "2026-06-30"}

  async def test_the_data_status_says_what_the_figures_lack(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.settings(accounting_method="cash", bookkeeping_locked_through="2026-06-30")
    await books.insert("transactions", date="2026-05-21", description="Kort", amount=-100, currency="SEK")
    await books.insert(
      "journal_entries",
      fiscal_period_id=books.period_id,
      entry_date="2026-05-01",
      status="draft",
      description="Utkast",
      voucher_series="A",
      voucher_number=0,
      source_type="manual",
    )
    statuses = {}
    for to_date in ("2026-06-30", "2026-07-31"):
      statuses[to_date] = (await client.get(SHEET, params={"period_id": str(books.period_id), "to_date": to_date})).json()["data_status"]
    locked, still_open = statuses.values()
    assert (locked["period"]["status"], locked["period"]["lock_date"], locked["preliminary"]) == ("locked", "2026-06-30", True)
    assert locked["caveats"] == [
      "1 bank transaction(s) dated 2026-01-01 to 2026-06-30 have no verifikat yet, so they are not in these figures.",
      "1 draft entry in the range are not posted and not included.",
      "Cash method (kontantmetoden): invoices are booked when paid; unpaid customer and supplier invoices enter the books only"
      + " through the year-end (bokslut) entries.",
    ]
    assert still_open["caveats"][0] == f"Period {still_open['period']['name']} is open: these figures can still change."

  async def test_returns_the_data_status_over_the_whole_rakenskapsar_without_a_range(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(SHEET, params={"period_id": str(books.period_id)})
    assert res.status_code == 200
    assert res.json()["data_status"]["range"] == {"from": "2026-01-01", "to": "2026-12-31"}

  async def test_still_answers_when_the_data_status_could_not_be_read(self, client: httpx.AsyncClient, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_args: Any) -> Any:
      await ledger.session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(data_status, "_bank_reconciliation", failing)
    res = await client.get(SHEET, params={"period_id": str(ledger.period_id)})
    assert res.status_code == 200
    assert res.json()["data"]["total_assets"] == 60_500
    assert res.json()["data_status"]["unavailable"] is True
    assert "division by zero" in res.json()["data_status"]["reason"]

  async def test_answers_500_when_the_generator_fails(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(balance_sheet, "generate_balance_sheet", AsyncMock(side_effect=RuntimeError("boom")))
    res = await client.get(SHEET, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")


class TestBalanceSheetFiles:
  async def test_the_pdf_is_a_draft_of_the_uppstallningsform(self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]) -> None:
    res = await client.get(f"{SHEET}/pdf", params={"period_id": str(ledger.period_id)})
    assert res.status_code == 200
    assert "balansrakning-2026-01-01--2026-12-31-utkast.pdf" in res.headers["content-disposition"]
    printed = pdf_text(res)
    for expected in (
      *("Balansräkning", "Period: 2026-01-01: 2026-12-31", "Maskiner och inventarier", "Summa maskiner och inventarier 60 500,00"),
      *("Beräknat resultat -7 500,00", "Summa eget kapital och skulder 60 500,00", "Arbetsutkast: ej undertecknat", "Sida 1 av 1"),
    ):
      assert expected in printed, printed
    assert ledger_leases == ["report_export"]

  async def test_no_pdf_of_a_sheet_that_does_not_balance(self, client: httpx.AsyncClient, ledger: Books) -> None:
    await ledger.verifikat("2026-07-02", ("1930", 1, 0))
    res = await client.get(f"{SHEET}/pdf", params={"period_id": str(ledger.period_id)})
    # A one-sided verifikat moves the computed result as well as the assets, so only the sheet's own differens is refused.
    assert res.status_code == 400
    assert res.json()["error"].startswith("Balansräkningen balanserar inte (tillgångar ≠ eget kapital och skulder).")

  async def test_no_pdf_without_the_period_or_the_settings(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(f"{SHEET}/pdf")).json() == {"error": "period_id is required"}
    unknown = await client.get(f"{SHEET}/pdf", params={"period_id": str(uuid4())})
    assert (unknown.status_code, unknown.json()["error"]) == (
      400,
      "Räkenskapsperioden kunde inte läsas. Välj en befintlig period innan du genererar PDF.",
    )
    await books.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": books.company_id})
    res = await client.get(f"{SHEET}/pdf", params={"period_id": str(books.period_id)})
    assert (res.status_code, res.json()["error"]) == (404, "Företagsinställningar saknas")

  async def test_the_xlsx_lists_every_section_with_its_subtotal(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(f"{SHEET}/xlsx", params={"period_id": str(ledger.period_id), "to_date": "2026-06-30"})
    assert "balansrakning-testbolaget-ab-20260630.xlsx" in res.headers["content-disposition"]
    assert await rows_of(res) == [
      ["Sektion", "Konto", "Kontonamn", "Belopp"],
      ["Maskiner och inventarier", "1220", "Inventarier", 80_000],
      ["Maskiner och inventarier", "1229", "Ack avskr", -20_000],
      ["Maskiner och inventarier", "", "Summa Maskiner och inventarier", 60_000],
      ["Tillgångar", "", "Summa tillgångar", 60_000],
    ]
    assert (await rows_of(res, 1))[-1] == ["Eget kapital och skulder", "", "Summa eget kapital och skulder", 60_000]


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
    res = await client.get(url, params={"period_id": str(books.period_id), "from_date": "2026-01-01", "to_date": "2026-06-30"})
    assert res.status_code == 200
    [call] = rapports.await_args_list
    assert call.args[1:] == (books.company_id, str(books.period_id))
    assert call.kwargs == {"from_date": "2026-01-01", "to_date": "2026-06-30"}

  async def test_a_generation_failure_is_a_500_logged_at_error(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch, url: str
  ) -> None:
    monkeypatch.setattr(balansrapport, "generate_balansrapport", AsyncMock(side_effect=RuntimeError("connection reset")))
    with structlog.testing.capture_logs() as logged:
      res = await client.get(url, params={"period_id": str(books.period_id)})
    assert res.status_code == 500
    assert any("connection reset" in str(line) for line in logged if line["log_level"] == "error")


class TestBalansrapport:
  async def test_each_account_under_its_arl_heading_with_a_summa_line_per_heading(self, client: httpx.AsyncClient, ledger: Books) -> None:
    rows = await rows_of(await client.get(f"{RAPPORT}/xlsx", params={"period_id": str(ledger.period_id), "from_date": "2026-04-01"}))
    assert rows[1][0].startswith("Senaste bokförda verifikat: ")
    assert rows[0] == ["Grupp", "Avsnitt", "Konto", "Kontonamn", "Ingående balans", "Ingående saldo", "Förändring", "Utgående balans"]
    assets = [r for r in rows[2:] if r[0] == "1 Tillgångar"]
    assert [[r[1], r[2], r[3], r[7]] for r in [*assets, rows[-1]]] == [
      ["Materiella anläggningstillgångar", "1220", "Inventarier", 80_000],
      ["Materiella anläggningstillgångar", "1229", "Ack avskr", -20_000],
      ["Materiella anläggningstillgångar", "", "Summa materiella anläggningstillgångar", 60_000],
      ["Anläggningstillgångar", "", "Summa anläggningstillgångar", 60_000],
      ["Ej klassificerade konton", "1200", "Maskiner", 500],
      ["Ej klassificerade konton", "", "Summa ej klassificerade konton", 500],
      ["", "", "Summa 1 Tillgångar", 60_500],
      ["", "", "Beräknat resultat", -7_500],
    ]

  async def test_the_years_ingaende_balans_beside_the_ingaende_saldo_at_the_range_start(self, client: httpx.AsyncClient, ledger: Books) -> None:
    rows = await rows_of(await client.get(f"{RAPPORT}/xlsx", params={"period_id": str(ledger.period_id), "from_date": "2026-04-01"}))
    by_name = {r[3]: r[4:] for r in rows}
    assert by_name["Ack avskr"] == [-12_000, -16_000, -4_000, -20_000]
    assert by_name["Summa materiella anläggningstillgångar"] == [68_000, 64_000, -4_000, 60_000]
    assert by_name["Summa 1 Tillgångar"] == [68_000, 64_000, -3_500, 60_500]

  async def test_a_differens_row_when_it_does_not_balance_so_the_rows_add_up(self, client: httpx.AsyncClient, ledger: Books) -> None:
    await ledger.verifikat("2026-07-02", ("1930", 10_500, 0))
    rows = await rows_of(await client.get(f"{RAPPORT}/xlsx", params={"period_id": str(ledger.period_id)}))
    assert [[r[3], r[7]] for r in rows[-2:]] == [["Beräknat resultat", -7_500], ["Differens (balanserar ej)", 10_500]]
    assert rows[-1][4:7] == ["", "", ""]

  async def test_the_json_adds_up_debit_positive(self, client: httpx.AsyncClient, ledger: Books) -> None:
    report = (await client.get(RAPPORT, params={"period_id": str(ledger.period_id)})).json()["data"]
    assert (report["total_assets_ub"], report["total_equity_liabilities_ub"]) == (60_500, -68_000)
    assert (report["beraknat_resultat"], report["differens"], report["is_balanced"]) == (-7_500, 0, True)
    [equity] = report["groups"][1]["sections"]
    assert (equity["label"], [s["label"] for s in equity["sections"]]) == ("Eget kapital", ["Fritt eget kapital"])
    assert [s.get("note") is not None for s in report["groups"][0]["sections"]] == [False, True]

  async def test_leaves_out_an_account_that_came_and_went_inside_the_range(self, client: httpx.AsyncClient, ledger: Books) -> None:
    await ledger.accounts(k1630="Skattekonto")
    await ledger.verifikat("2026-03-01", ("1630", 10, 0), ("1930", 0, 10))
    await ledger.verifikat("2026-03-02", ("1930", 10, 0), ("1630", 0, 10))
    assert "1630" not in (await client.get(RAPPORT, params={"period_id": str(ledger.period_id)})).text

  async def test_an_enskild_firma_has_one_equity_heading(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": books.company_id})
    await books.verifikat("2026-02-01", ("1930", 1_000, 0), ("2010", 0, 1_000))
    report = (await client.get(RAPPORT, params={"period_id": str(books.period_id)})).json()["data"]
    [equity] = report["groups"][1]["sections"]
    assert (equity["key"], equity["sections"], equity["rows"][0]["account_number"]) == ("egetKapital", [], "2010")

  async def test_the_pdf_prints_the_balance_check(self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]) -> None:
    res = await client.get(f"{RAPPORT}/pdf", params={"period_id": str(ledger.period_id)})
    assert res.status_code == 200
    assert "balansrapport-2026-01-01--2026-12-31.pdf" in res.headers["content-disposition"]
    printed = pdf_text(res)
    for expected in (
      *("Senaste bokförda verifikat: A 4", "Summa anläggningstillgångar 68 000,00 68 000,00 -8 000,00 60 000,00", "Balanserar", "Ej klassificerade konton"),
      *("Kontona kan inte placeras under någon rubrik", "Beräknat resultat (ej bokslutsjusterat) -7 500,00", "Org.nr: 556677-8899"),
    ):
      assert expected in printed, printed
    assert "Balanserar ej" not in printed
    await ledger.verifikat("2026-07-02", ("1930", 1, 0))
    printed = pdf_text(await client.get(f"{RAPPORT}/pdf", params={"period_id": str(ledger.period_id)}))
    assert "Balanserar ej Balansrapporten balanserar inte (differens 1,00 kr)." in printed
    assert ledger_leases == ["report_export"] * 2


@pytest.mark.parametrize("form", ["aktiebolag", "ekonomisk_forening"])
async def test_every_balance_account_sits_where_accounteds_k2_mapper_puts_it(form: Any) -> None:
  """k2_br_sections.expected.json is Accounted's own k2BrSectionForAccount over 1000-2999, as runs."""
  for low, high, section in K2_RUNS[form]:
    for account in range(int(low), int(high) + 1):
      assert k2_br_section_for_account(str(account), form) == section, account


async def test_the_result_counts_every_row_outside_classes_1_and_2() -> None:
  def row(klass: int | None, debit: int, credit: int) -> Any:
    return {"account_class": klass, "closing_debit": Decimal(debit), "closing_credit": Decimal(credit)}

  assert balance_sheet.computed_result([row(1, 100, 0), row(2, 0, 40), row(3, 0, 60), row(None, 5, 0), row(9, 0, 3)]) == Decimal(58)
