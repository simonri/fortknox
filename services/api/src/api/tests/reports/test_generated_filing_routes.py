"""The doors of the SIE file, the periodisk sammanställning and the kassaflödesanalys with their own generators behind them, over
the company of the parity recording; test_filing_routes.py replaces the generators to test what the routes do with an answer."""

import httpx
import pytest
from api.tests.reports.conftest import REPORTS, YEARS, Books, pdf_text

pytestmark = pytest.mark.asyncio

FILER = {"tax_contact_name": "Åsa Öberg", "tax_contact_phone": "+46 70 123", "tax_contact_email": "asa@example.se"}


class TestSieExport:
  async def test_the_file_opens_as_code_page_437(self, client: httpx.AsyncClient, company: Books, ledger_leases: list[str]) -> None:
    res = await client.get("/reports/sie-export", params={"period_id": YEARS["2026"], "encoding": "cp437"})
    assert (res.status_code, res.headers["content-type"]) == (200, "application/octet-stream")
    lines = res.content.decode("cp437").split("\r\n")
    assert '#FNAMN "Testbolaget AB"' in lines
    assert "#RAR 0 20260101 20261231" in lines
    assert '#OBJEKT 1 "Å1" "Åre"' in lines
    assert "sie_export" in ledger_leases


class TestPeriodiskSammanstallning:
  async def test_the_report_with_its_reconciliation(self, client: httpx.AsyncClient, company: Books) -> None:
    res = await client.get("/reports/periodisk-sammanstallning", params={"periodType": "monthly", "year": "2026", "period": "2"})
    assert (res.status_code, res.json()["data"]["reconciliation"]) == (200, REPORTS["ps_february"]["reconciliation"])

  async def test_no_file_while_a_buyer_blocks_it(self, client: httpx.AsyncClient, company: Books) -> None:
    await company.settings(**FILER)
    res = await client.get("/reports/periodisk-sammanstallning/csv", params={"periodType": "monthly", "year": "2026", "period": "2"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "PS_REPORT_CSV_BLOCKED_BY_ERRORS")

  async def test_the_file_of_a_period_without_sales_and_the_filer_it_needs(self, client: httpx.AsyncClient, company: Books) -> None:
    asked = {"periodType": "quarterly", "year": "2026", "period": "4"}
    res = await client.get("/reports/periodisk-sammanstallning/csv", params=asked)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "PS_REPORT_MISSING_FILER_INFO")
    await company.settings(**FILER)
    res = await client.get("/reports/periodisk-sammanstallning/csv", params=asked)
    assert (res.status_code, res.content.decode("latin-1")) == (200, "SKV574008;\r\n5566778899;26-4;Åsa Öberg;+46 70 123;asa@example.se\r\n")
    assert 'filename="Periodisk_sammanstallning_5566778899_26Q4.csv"' in res.headers["content-disposition"]


class TestKassaflodesanalys:
  async def test_the_statement_beside_last_years(self, client: httpx.AsyncClient, company: Books) -> None:
    data = (await client.get("/reports/kassaflodesanalys", params={"period_id": YEARS["2026"]})).json()["data"]
    assert data["statement"]["previous_status"] == REPORTS["kassaflodesanalys"]["statement"]["previous_status"]
    assert data["reconciliation"]["is_reconciled"] is True

  async def test_the_pdf_prints_the_statement(self, client: httpx.AsyncClient, company: Books) -> None:
    res = await client.get("/reports/kassaflodesanalys/pdf", params={"period_id": YEARS["2026"]})
    assert res.status_code == 200, res.text
    printed = pdf_text(res)
    for expected in ("Kassaflödesanalys", "Testbolaget AB", "556677-8899", "Den löpande verksamheten", "Likvida medel vid årets slut", "2026", "2025"):
      assert expected in printed, expected
