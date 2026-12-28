"""Ports of src/app/api/reports/vat-declaration/{ruta/[ruta]/sources,settlement-proposal}/__tests__/route.test.ts, over a real
company's books where the TS mocked the RPC, and tests of the xlsx door, which had none."""

from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from api.reports import vat_declaration, vat_endpoints, vat_settlement
from api.tests.reports.conftest import Books
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("accounted_sql")]

VAT = "/reports/vat-declaration"
PROPOSAL = f"{VAT}/settlement-proposal"
XLSX = f"{VAT}/xlsx"
MAY = {"periodType": "monthly", "year": "2026", "period": "5"}
Q1 = {"periodType": "quarterly", "year": "2026", "period": "1"}
_LINE_ID = "00000000-0000-4000-8000-000000000001"
YEAR = {"periodType": "yearly", "year": "2026", "period": "1"}


def sources(ruta: str) -> str:
  return f"{VAT}/ruta/{ruta}/sources"


async def accounts(client: httpx.AsyncClient, ruta: str) -> list[tuple[str, float, float]]:
  """The lines of May behind the ruta: (date, debit, credit)."""
  res = await client.get(sources(ruta), params=MAY)
  assert res.status_code == 200
  assert res.json()["data"]["ruta"] == f"ruta{ruta}"
  return [(line["date"], line["debit"], line["credit"]) for line in res.json()["data"]["lines"]]


class TestRutaSources:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(sources("10"), params=MAY)).status_code == 401

  async def test_returns_400_without_a_period(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.get(sources("10"))).status_code == 400

  async def test_returns_404_for_a_ruta_without_accounts(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(sources("99"), params=MAY)
    assert (res.status_code, res.json()["error"]) == (404, "Ruta 99 har inga underliggande konton")

  async def test_returns_the_lines_behind_the_ruta(self, client: httpx.AsyncClient, books: Books) -> None:
    sale = await books.verifikat("2026-05-12", ("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250), description="Faktura 1001", voucher_number=12)
    for ruta in ("10", "ruta10"):
      data = (await client.get(sources(ruta), params=MAY)).json()["data"]
      assert data == {
        "ruta": "ruta10",
        "lines": [
          {
            "journal_entry_id": sale,
            "voucher_number": 12,
            "voucher_series": "A",
            "date": "2026-05-12",
            "description": "Faktura 1001",
            "debit": 0,
            "credit": 250,
          }
        ],
        "next_cursor": None,
      }

  @pytest.mark.parametrize(
    "cursor", ["notadate|5", "2026-05-01", "2026-05-01|x", "2026-05-01|5|not-an-id|not-an-id", "2026-05-01|5|00000000-0000-4000-8000-000000000001"]
  )
  async def test_returns_400_for_a_malformed_cursor(self, client: httpx.AsyncClient, books: Books, cursor: str) -> None:
    assert (await client.get(sources("10"), params={**MAY, "cursor": cursor})).status_code == 400

  async def test_lists_in_chronological_order(self, client: httpx.AsyncClient, books: Books) -> None:
    for day, amount in (("2026-05-20", 500), ("2026-05-02", 100), ("2026-05-11", 250)):
      await books.verifikat(day, ("1930", amount, 0), ("2611", 0, amount))
    assert await accounts(client, "10") == [("2026-05-02", 0, 100), ("2026-05-11", 0, 250), ("2026-05-20", 0, 500)]

  async def test_leaves_out_what_the_figure_leaves_out(self, client: httpx.AsyncClient, books: Books) -> None:
    """A momsredovisning clears the account without being declared; the next month is another period."""
    await books.verifikat("2026-05-12", ("1930", 250, 0), ("2611", 0, 250))
    await books.verifikat("2026-05-31", ("2611", 250, 0), ("2650", 0, 250), source_type="vat_settlement")
    await books.verifikat("2026-06-01", ("1930", 70, 0), ("2611", 0, 70))
    assert await accounts(client, "10") == [("2026-05-12", 0, 250)]
    declared = (await client.get(VAT, params=MAY)).json()["data"]["rutor"]["ruta10"]
    assert declared == 250

  async def test_a_page_of_500_with_a_cursor_at_its_last_line(self, client: httpx.AsyncClient, books: Books) -> None:
    entry = await books.verifikat("2026-05-02")
    await books.session.execute(
      text("""
        INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, currency)
        SELECT CAST('00000000-0000-4000-8000-' || lpad(i::text, 12, '0') AS uuid), CAST(:e AS uuid), '2611', 0, i, 'SEK' FROM generate_series(1, 501) i
      """),
      {"e": entry},
    )
    first = (await client.get(sources("10"), params=MAY)).json()["data"]
    assert [line["credit"] for line in first["lines"]] == list(range(1, 501))
    assert first["next_cursor"] == f"2026-05-02|1|{entry}|00000000-0000-4000-8000-000000000500"
    rest = (await client.get(sources("10"), params={**MAY, "cursor": first["next_cursor"]})).json()["data"]
    assert ([line["credit"] for line in rest["lines"]], rest["next_cursor"]) == ([501], None)
    # An older two-part cursor resumes after its whole voucher number.
    older = (await client.get(sources("10"), params={**MAY, "cursor": "2026-05-02|1"})).json()["data"]
    assert older["lines"] == []
    # Exactly 500 lines left: no page follows.
    exactly = (await client.get(sources("10"), params={**MAY, "cursor": f"2026-05-02|1|{entry}|{_LINE_ID}"})).json()["data"]
    assert (len(exactly["lines"]), exactly["next_cursor"]) == (500, None)

  async def test_a_failed_read_is_an_error_not_an_empty_list(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = OperationalError("SELECT", {}, Exception("canceling statement due to statement timeout"))
    monkeypatch.setattr(vat_endpoints, "get_vat_ruta_source_lines", AsyncMock(side_effect=failed))
    assert (await client.get(sources("10"), params=MAY)).status_code >= 500


class TestRutaSourcesOfTheCompanysOwnAccounts:
  async def test_drills_into_its_own_revenue_accounts(self, client: httpx.AsyncClient, books: Books) -> None:
    """#1261: the konto feeds the ruta 05 total, so the list must hold it too, beside the static mapping."""
    await books.insert_chart("3013", "Eget intäktskonto", rate="0.06")
    await books.verifikat("2026-05-03", ("1930", 106, 0), ("3013", 0, 100), ("2631", 0, 6))
    await books.verifikat("2026-05-04", ("1930", 125, 0), ("3001", 0, 100), ("2611", 0, 25))
    assert await accounts(client, "05") == [("2026-05-03", 0, 100), ("2026-05-04", 0, 100)]
    # A ruta 05 account stays out of ruta 10.
    assert await accounts(client, "10") == [("2026-05-04", 0, 25)]

  async def test_drills_into_an_account_whose_number_and_name_give_its_rate(self, client: httpx.AsyncClient, books: Books) -> None:
    """#1289"""
    await books.insert_chart("3011", "Försäljning tjänster inom Sverige, 25 % moms")
    await books.verifikat("2026-05-03", ("1930", 100, 0), ("3011", 0, 100))
    assert await accounts(client, "05") == [("2026-05-03", 0, 100)]

  async def test_drills_into_a_custom_eu_purchase_account(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.insert_chart("4056", "Inköp varor 25% EU", rate="0.25", treatment="reverse_charge_eu_goods")
    await books.verifikat("2026-05-03", ("4056", 100, 0), ("1930", 0, 100))
    assert await accounts(client, "20") == [("2026-05-03", 100, 0)]

  async def test_an_account_with_its_own_treatment_leaves_its_bas_ruta(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.insert_chart("4515", "Inköp av varor från EU", rate="0.25", treatment="reverse_charge_eu_services")
    await books.verifikat("2026-05-03", ("4515", 100, 0), ("1930", 0, 100))
    assert (await accounts(client, "20"), await accounts(client, "21")) == ([], [("2026-05-03", 100, 0)])


class TestRutaSourcesPeriod:
  """Helårsmoms is filed per räkenskapsår (SFL 26 kap 10-11 §§), whose first year may run up to 18 months (BFL 3 kap 3 §)."""

  DAYS = ("2025-07-03", "2025-12-31", "2026-01-01", "2026-04-01", "2026-05-31", "2026-06-30", "2026-12-31")

  async def first_day_and_last(self, client: httpx.AsyncClient, books: Books, params: dict[str, str]) -> tuple[str, str]:
    for day in self.DAYS:
      await books.verifikat(day, ("1930", 100, 0), ("3001", 0, 100))
    res = await client.get(sources("05"), params=params)
    assert res.status_code == 200
    days = [line["date"] for line in res.json()["data"]["lines"]]
    return days[0], days[-1]

  async def extended_first_year(self, books: Books) -> None:
    await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :p"), {"p": books.period_id})
    await books.insert("fiscal_periods", id=books.period_id, name="2025/2026", period_start="2025-07-03", period_end="2026-12-31")

  async def test_a_year_is_the_rakenskapsar_the_declaration_resolves(self, client: httpx.AsyncClient, books: Books) -> None:
    await self.extended_first_year(books)
    assert await self.first_day_and_last(client, books, YEAR) == ("2025-07-03", "2026-12-31")
    resolved = await vat_declaration.resolve_period_dates(books.session, books.company_id, "yearly", 2026, 1)
    assert (resolved["start"], resolved["end"], resolved["source"]) == ("2025-07-03", "2026-12-31", "fiscal_period")

  async def test_an_explicit_fiscal_period_id_selects_that_year(self, client: httpx.AsyncClient, books: Books) -> None:
    await self.extended_first_year(books)
    params = {**YEAR, "year": "2025", "fiscal_period_id": str(books.period_id)}
    assert await self.first_day_and_last(client, books, params) == ("2025-07-03", "2026-12-31")

  async def test_a_calendar_year_company_reads_january_to_december(self, client: httpx.AsyncClient, books: Books) -> None:
    assert await self.first_day_and_last(client, books, YEAR) == ("2026-01-01", "2026-12-31")

  async def test_falls_back_to_the_calendar_year_without_a_fiscal_period(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("DELETE FROM fiscal_periods WHERE company_id = :c"), {"c": books.company_id})
    assert await self.first_day_and_last(client, books, YEAR) == ("2026-01-01", "2026-12-31")

  @pytest.mark.parametrize(
    ("period_type", "period", "days"), [("monthly", "5", ("2026-05-31", "2026-05-31")), ("quarterly", "2", ("2026-04-01", "2026-06-30"))]
  )
  async def test_a_month_and_a_quarter_stay_on_the_calendar(
    self, client: httpx.AsyncClient, books: Books, period_type: str, period: str, days: tuple[str, str]
  ) -> None:
    await self.extended_first_year(books)
    params = {"periodType": period_type, "year": "2026", "period": period, "fiscal_period_id": str(books.period_id)}
    assert await self.first_day_and_last(client, books, params) == days

  async def test_returns_400_for_an_unknown_period_type_or_a_number_that_is_none(self, client: httpx.AsyncClient, books: Books) -> None:
    for wrong in ({"periodType": "weekly"}, {"year": "x"}, {"period": "x"}):
      assert (await client.get(sources("05"), params={**MAY, **wrong})).status_code == 400

  async def test_a_fiscal_period_id_alone_selects_the_year_by_its_bounds(self, client: httpx.AsyncClient, books: Books) -> None:
    await self.extended_first_year(books)
    assert await self.first_day_and_last(client, books, {"fiscal_period_id": str(books.period_id)}) == ("2025-07-03", "2026-12-31")

  async def test_returns_404_when_it_matches_no_year(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(sources("05"), params={"fiscal_period_id": str(uuid4())})
    assert (res.status_code, res.json()["error"]) == (404, "Period saknas")


class TestSettlementProposal:
  """The proposal itself is reports.api.08's; the route is tested over a given one, as the TS did."""

  PROPOSAL_DATA: dict[str, Any] = {
    "period_label": "Kvartal 1 2026",
    "lines": [
      {"account_number": "2611", "debit_amount": 2500.75, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 0, "credit_amount": 1000.5},
      {"account_number": "2650", "debit_amount": 0, "credit_amount": 1500, "line_description": "Moms att betala"},
      {"account_number": "3740", "debit_amount": 0, "credit_amount": 0.25, "line_description": "Öres- och kronutjämning"},
    ],
    "filed_net": 1500,
    "is_empty": False,
  }

  @pytest.fixture
  def build(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    made = AsyncMock(return_value=self.PROPOSAL_DATA)
    monkeypatch.setattr(vat_settlement, "build_vat_settlement_proposal", made)
    return made

  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, build: AsyncMock) -> None:
    assert (await anonymous.get(PROPOSAL, params=Q1)).status_code == 401
    build.assert_not_awaited()

  @pytest.mark.parametrize(
    ("params", "code"),
    [
      ({}, "VAT_REPORT_MISSING_PARAMS"),
      ({**Q1, "periodType": "weekly"}, "VAT_REPORT_INVALID_PERIOD_TYPE"),
      ({**Q1, "year": "1999"}, "VAT_REPORT_INVALID_YEAR"),
      ({**Q1, "period": "5"}, "VAT_REPORT_INVALID_PERIOD"),
      ({**YEAR, "period": "2"}, "VAT_REPORT_INVALID_PERIOD"),
      ({**Q1, "period": "x"}, "VAT_REPORT_INVALID_PERIOD"),
    ],
  )
  async def test_returns_400_for_a_period_it_cannot_use(
    self, client: httpx.AsyncClient, books: Books, build: AsyncMock, params: dict[str, str], code: str
  ) -> None:
    res = await client.get(PROPOSAL, params=params)
    assert (res.status_code, res.json()["error"]["code"]) == (400, code)
    build.assert_not_awaited()

  async def test_returns_the_proposal(self, client: httpx.AsyncClient, books: Books, build: AsyncMock) -> None:
    res = await client.get(PROPOSAL, params=Q1)
    assert (res.status_code, res.json()["data"]) == (200, self.PROPOSAL_DATA)
    build.assert_awaited_once()
    assert build.await_args is not None
    assert build.await_args.args[1:] == (books.company_id, "quarterly", 2026, 1)
    assert build.await_args.kwargs == {"fiscal_period_id": None}

  async def test_forwards_the_fiscal_period_of_yearly_vat(self, client: httpx.AsyncClient, books: Books, build: AsyncMock) -> None:
    assert (await client.get(PROPOSAL, params={**YEAR, "fiscal_period_id": "fp-1"})).status_code == 200
    assert build.await_args is not None
    assert (build.await_args.args[2:], build.await_args.kwargs) == (("yearly", 2026, 1), {"fiscal_period_id": "fp-1"})

  async def test_returns_500_when_the_builder_fails(self, client: httpx.AsyncClient, books: Books, build: AsyncMock) -> None:
    build.side_effect = RuntimeError("boom")
    res = await client.get(PROPOSAL, params=Q1)
    assert (res.status_code, res.json()["error"]["code"]) == (500, "VAT_REPORT_GENERATION_FAILED")


class TestVatDeclarationXlsx:
  async def test_returns_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(XLSX, params=MAY)).status_code == 401

  @pytest.mark.parametrize(
    ("params", "message"),
    [
      ({}, "periodType, year, and period are required"),
      ({**MAY, "periodType": "weekly"}, "Invalid periodType"),
      ({**MAY, "period": "x"}, "Invalid year or period"),
    ],
  )
  async def test_returns_400_for_a_period_it_cannot_use(self, client: httpx.AsyncClient, books: Books, params: dict[str, str], message: str) -> None:
    res = await client.get(XLSX, params=params)
    assert (res.status_code, res.json()["error"]) == (400, message)

  async def test_writes_every_ruta_with_its_amount(self, client: httpx.AsyncClient, books: Books, ledger_leases: list[str]) -> None:
    await books.verifikat("2026-05-12", ("1510", "1250.75", 0), ("3001", 0, "1000.60"), ("2611", 0, "250.15"))
    res = await client.get(XLSX, params=MAY)
    assert res.status_code == 200
    assert 'filename="momsdeklaration-testbolaget-ab-20260531.xlsx"' in res.headers["content-disposition"]
    workbook = load_workbook(BytesIO(res.content))
    assert workbook.sheetnames == ["Moms Maj 2026"]
    header, *rows = ([cell.value for cell in row] for row in workbook.active.iter_rows())
    assert header == ["Ruta", "Beskrivning", "Belopp"]
    amounts = {row[0]: row[2] for row in rows}
    assert (amounts["Ruta 05"], amounts["Ruta 10"], amounts["Ruta 49"]) == (1000.6, 250.15, 250.15)
    declared = (await client.get(VAT, params=MAY)).json()["data"]["rutor"]
    assert amounts == {f"Ruta {ruta.removeprefix('ruta')}": amount for ruta, amount in declared.items()}
    assert next(row[1] for row in rows if row[0] == "Ruta 10") == "Utgående moms 25%"
    assert all(row[1] and not row[1].startswith("ruta") for row in rows)
    assert ledger_leases == ["report_export"]

  async def test_an_error_answers_in_swedish(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vat_declaration, "calculate_vat_declaration", AsyncMock(side_effect=RuntimeError("boom")))
    assert (await client.get(XLSX, params=MAY)).status_code == 500
