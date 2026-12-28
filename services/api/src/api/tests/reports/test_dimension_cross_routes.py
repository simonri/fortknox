"""Port of src/app/api/reports/dimension-cross/__tests__/route.test.ts, over a real ledger where the TS mocked the generator."""

from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.reports import dimension_cross
from api.reports.dimension_cross import DimensionCrossNotReadyError
from api.tests.reports.conftest import Books, pdf_text
from openpyxl import load_workbook
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

CROSS = "/reports/dimension-cross"
ALL = [CROSS, f"{CROSS}/lines", f"{CROSS}/xlsx", f"{CROSS}/pdf"]


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """Region across Kanal: 1 000 on (NORR, WEB), 250 on NORR alone, a 60 cost without either."""
  await books.accounts(k3001="Försäljning", k5010="Lokalhyra", k1930="Företagskonto")
  await books.session.execute(text("DELETE FROM dimensions WHERE company_id = :c"), {"c": books.company_id})
  for number, name, code, value in ((1, "Region", "NORR", "Region Norr"), (6, "Kanal", "WEB", "Webb")):
    dimension = await books.insert("dimensions", sie_dim_no=number, name=name)
    await books.insert("dimension_values", dimension_id=dimension, code=code, name=value)
  await books.verifikat("2026-02-01", ("1930", 400, 0), ("3001", 0, 400), dimensions={"1": "NORR", "6": "WEB"})
  await books.verifikat("2026-07-10", ("1930", 600, 0), ("3001", 0, 600), dimensions={"1": "NORR", "6": "WEB"})
  await books.verifikat("2026-08-10", ("1930", 250, 0), ("3001", 0, 250), dimensions={"1": "NORR"})
  await books.verifikat("2026-08-11", ("5010", 60, 0), ("1930", 0, 60))
  return books


def axes(books: Books, **more: str) -> dict[str, str]:
  return {"period_id": str(books.period_id), "dim_a": "1", "dim_b": "6", **more}


@pytest.mark.parametrize("url", ALL)
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, url: str) -> None:
  assert (await anonymous.get(url)).status_code == 401


@pytest.mark.parametrize("url", ALL)
async def test_404_when_the_period_is_not_the_companys(client: httpx.AsyncClient, books: Books, url: str) -> None:
  other = await books.insert("fiscal_periods", name="2026", period_start="2026-01-01", period_end="2026-12-31", company_id=uuid4())
  res = await client.get(url, params={**axes(books), "period_id": other})
  assert (res.status_code, res.json()) == (404, {"error": "Fiscal period not found"})


@pytest.mark.parametrize("url", ALL)
async def test_400_for_one_dimension_twice(client: httpx.AsyncClient, books: Books, url: str) -> None:
  assert (await client.get(url, params=axes(books, dim_b="1"))).status_code == 400


class TestReport:
  @pytest.mark.parametrize(
    "wrong", [{"period_id": ""}, {"dim_a": "1,is.null"}, {"account_from": "3000"}, {"account_from": "2000", "account_to": "2999"}, {"from_date": "2025-12-01"}]
  )
  async def test_400_for_a_query_that_names_no_report(self, client: httpx.AsyncClient, books: Books, wrong: dict[str, str]) -> None:
    assert (await client.get(CROSS, params=axes(books, **wrong))).status_code == 400

  async def test_the_whole_result_cell_by_cell(self, client: httpx.AsyncClient, ledger: Books) -> None:
    res = await client.get(CROSS, params=axes(ledger))
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {
      "dim_a": {"sie_dim_no": "1", "name": "Region"},
      "dim_b": {"sie_dim_no": "6", "name": "Kanal"},
      "accounts": {"from": "3000", "to": "8999"},
      "rows": [{"code": "NORR", "name": "Region Norr"}, {"code": None, "name": None}],
      "columns": [{"code": "WEB", "name": "Webb"}, {"code": None, "name": None}],
      "cells": [[1000, 250], [0, -60]],
      "row_totals": [1250, -60],
      "column_totals": [1000, 190],
      "total": 1190,
      "period": {"start": "2026-01-01", "end": "2026-12-31"},
    }

  async def test_passes_the_axes_the_range_and_the_window(self, client: httpx.AsyncClient, ledger: Books) -> None:
    window = {"account_from": "3000", "account_to": "3999", "from_date": "2026-07-01", "to_date": "2026-09-30"}
    data = (await client.get(CROSS, params={**axes(ledger), "dim_a": "6", "dim_b": "1", **window})).json()["data"]
    assert (data["dim_a"]["name"], data["dim_b"]["name"], data["total"]) == ("Kanal", "Region", 850)
    assert (data["accounts"], data["period"]) == ({"from": "3000", "to": "3999"}, {"start": "2026-07-01", "end": "2026-09-30"})

  @pytest.mark.parametrize(
    ("error", "answer"), [(DimensionCrossNotReadyError(), (503, "REPORT_NOT_READY")), (RuntimeError("boom"), (500, "REPORT_GENERATION_FAILED"))]
  )
  async def test_a_failed_generation(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch, error: Exception, answer: tuple[int, str]
  ) -> None:
    monkeypatch.setattr(dimension_cross, "generate_dimension_cross", AsyncMock(side_effect=error))
    for url in (CROSS, f"{CROSS}/xlsx", f"{CROSS}/pdf"):
      res = await client.get(url, params=axes(books))
      assert (res.status_code, res.json()["error"]["code"]) == answer
      assert "boom" not in res.text


class TestLines:
  @pytest.mark.parametrize(
    "cursor",
    [
      {"after_date": "2026-03-01"},
      {"after_date": "2026-03-01", "after_voucher": "x", "after_line": str(uuid4())},
      {"after_date": "2026-03-01", "after_voucher": "1", "after_line": "x"},
      {"after_date": "1 mars", "after_voucher": "1", "after_line": str(uuid4())},
    ],
  )
  async def test_400_for_half_a_cursor(self, client: httpx.AsyncClient, books: Books, cursor: dict[str, str]) -> None:
    res = await client.get(f"{CROSS}/lines", params=axes(books, **cursor))
    assert (res.status_code, res.json()) == (400, {"error": "after_date, after_voucher and after_line go together"})

  async def test_reads_the_cell_from_the_cursor_on(self, client: httpx.AsyncClient, ledger: Books) -> None:
    async def lines(**more: str) -> list[dict[str, Any]]:
      res = await client.get(f"{CROSS}/lines", params=axes(ledger, **more))
      assert res.status_code == 200, res.text
      return res.json()["data"]["lines"]

    cell = await lines(code_a="NORR", code_b="WEB")
    assert [line["entry_date"] for line in cell] == ["2026-02-01", "2026-07-10"]
    # A missing or blank code is the untagged row or column.
    assert [line["entry_date"] for line in await lines(code_a="NORR", code_b="")] == ["2026-08-10"]
    assert [line["account_number"] for line in await lines()] == ["5010"]
    after = {"after_date": cell[0]["entry_date"], "after_voucher": str(cell[0]["voucher_number"]), "after_line": cell[0]["line_id"]}
    assert [line["line_id"] for line in await lines(code_a="NORR", code_b="WEB", **after)] == [cell[1]["line_id"]]
    assert await lines(code_a="NORR", code_b="WEB", from_date="2026-08-01") == []


class TestExports:
  async def test_xlsx_states_the_window_and_the_measure_behind_the_ledger_lease(
    self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]
  ) -> None:
    res = await client.get(f"{CROSS}/xlsx", params=axes(ledger))
    assert res.status_code == 200, res.text
    assert ledger_leases == ["report_export"]
    assert 'filename="resultat-per-tva-dimensioner-testbolaget-ab-20261231.xlsx"' in res.headers["content-disposition"]
    [sheet] = load_workbook(BytesIO(res.content))
    assert sheet.title == "Region x Kanal"
    assert [[cell for cell in row if cell is not None] for row in sheet.iter_rows(values_only=True)] == [
      ["Region / Kanal", "WEB Webb", "(Utan dimension)", "Totalt"],
      ["Period: 2026-01-01 till 2026-12-31"],
      ["Belopp: resultatet, konto 3000-8999"],
      ["NORR Region Norr", 1000, 250, 1250],
      ["(Utan dimension)", 0, -60, -60],
      ["Totalt", 1000, 190, 1190],
    ]

  async def test_pdf_behind_the_ledger_lease_and_404_without_settings(self, client: httpx.AsyncClient, ledger: Books, ledger_leases: list[str]) -> None:
    res = await client.get(f"{CROSS}/pdf", params=axes(ledger, account_from="3000", account_to="3999"))
    assert (res.status_code, res.headers["content-type"]) == (200, "application/pdf"), res.text
    assert ledger_leases == ["report_export"]
    assert 'filename="resultat-per-tva-dimensioner-2026-01-01--2026-12-31.pdf"' in res.headers["content-disposition"]
    assert "Belopp: konto 3000-3999" in pdf_text(res)
    await ledger.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": ledger.company_id})
    missing = await client.get(f"{CROSS}/pdf", params=axes(ledger))
    assert (missing.status_code, missing.json()) == (404, {"error": "Företagsinställningar saknas"})
