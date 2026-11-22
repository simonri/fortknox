"""GET /salary/tax-tables/{kommuner,lookup,status} (ports of src/app/api/salary/tax-tables/*/route.ts) and
src/app/api/salary/tax-tables/kommuner/__tests__/route.test.ts (4 cases). lookup and status had no TS test: their
cases pin the 400, the 503 / 'unavailable' answer and the source mapping.

Skatteverket is offline in every test (tests/salary/conftest.py): a 2026 table comes from the bundled fallback.
"""

import time
from typing import Any

import httpx
import pytest
from api.common.error_messages import get_error_message
from api.salary import tax_table_endpoints, tax_tables
from api.salary.tax_tables import TaxTableUnavailableError
from api.tests.salary.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

KOMMUNER = "/salary/tax-tables/kommuner"


@pytest.fixture
def kommun_rates(monkeypatch: pytest.MonkeyPatch) -> list[int]:
  """fetchKommunTaxRates mocked as the TS did; the in-process cache starts and ends empty."""
  calls: list[int] = []

  async def fetch(year: int) -> list[dict[str, Any]]:
    calls.append(year)
    return [
      {"kommun": "Östersund", "totalRate": 33.0, "tableNumber": 33},
      {"kommun": "Aronsjö", "totalRate": 32.49, "tableNumber": 32},
      {"kommun": "Stockholm", "totalRate": 29.82, "tableNumber": 30},
      {"kommun": "Ängelholm", "totalRate": 31.4, "tableNumber": 31},
      {"kommun": "Åre", "totalRate": 34.1, "tableNumber": 34},
    ]

  monkeypatch.setattr(tax_tables, "fetch_kommun_tax_rates", fetch)
  monkeypatch.setattr(tax_table_endpoints, "_kommun_cache", {})
  return calls


class TestKommuner:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: Any, kommun_rates: list[int]) -> None:
    assert (await anonymous(app, "GET", KOMMUNER, params={"year": "2030"})).status_code == 401

  async def test_returns_the_kommun_list_sorted_by_swedish_collation(self, client: httpx.AsyncClient, company: Any, kommun_rates: list[int]) -> None:
    res = await client.get(KOMMUNER, params={"year": "2031"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["year"] == 2031
    # Swedish order puts Å, Ä, Ö after Z, in that order (code point order would put Ä before Å).
    assert [k["kommun"] for k in data["kommuner"]] == ["Aronsjö", "Stockholm", "Åre", "Ängelholm", "Östersund"]
    assert data["kommuner"][1] == {"kommun": "Stockholm", "totalRate": 29.82, "tableNumber": 30}

  async def test_falls_back_to_the_current_year_for_a_non_numeric_year(self, client: httpx.AsyncClient, company: Any, kommun_rates: list[int]) -> None:
    current = time.localtime().tm_year
    res = await client.get(KOMMUNER, params={"year": "not-a-year"})
    assert res.status_code == 200
    assert res.json()["data"]["year"] == current
    assert kommun_rates == [current]

  async def test_caches_per_year(self, client: httpx.AsyncClient, company: Any, kommun_rates: list[int]) -> None:
    await client.get(KOMMUNER, params={"year": "2032"})
    await client.get(KOMMUNER, params={"year": "2032"})
    assert kommun_rates == [2032]


class TestLookup:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: Any) -> None:
    assert (await anonymous(app, "GET", "/salary/tax-tables/lookup", params={"table": "33"})).status_code == 401

  async def test_refuses_a_table_outside_29_to_42(self, client: httpx.AsyncClient, company: Any) -> None:
    for params in ({}, {"table": "28"}, {"table": "43"}, {"table": "abc"}):
      res = await client.get("/salary/tax-tables/lookup", params=params)
      assert res.status_code == 400
      assert res.json() == {"error": "Skattetabell måste vara 29-42"}

  async def test_looks_the_amount_up_in_the_fallback_when_skatteverket_is_down(self, client: httpx.AsyncClient, company: Any) -> None:
    res = await client.get("/salary/tax-tables/lookup", params={"year": "2026", "table": "33", "column": "1", "income": "30000"})
    assert res.status_code == 200
    assert res.json() == {"data": {"year": 2026, "tableNumber": 33, "column": 1, "income": 30000, "taxAmount": 5878, "source": "local_fallback"}}

  async def test_names_the_api_as_the_source_when_it_answered(self, client: httpx.AsyncClient, company: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def from_api(table_number: int, column: int, income: float, year: int) -> dict[str, Any]:
      return {"taxAmount": 6000, "source": "api"}

    monkeypatch.setattr(tax_tables, "lookup_tax_from_api", from_api)
    res = await client.get("/salary/tax-tables/lookup", params={"year": "2026", "table": "33", "income": "30000.5"})
    assert res.json()["data"] == {"year": 2026, "tableNumber": 33, "column": 1, "income": 30000.5, "taxAmount": 6000, "source": "skatteverket_api"}

  async def test_answers_503_when_neither_source_has_the_year(self, client: httpx.AsyncClient, company: Any) -> None:
    res = await client.get("/salary/tax-tables/lookup", params={"year": "1999", "table": "33", "income": "30000"})
    assert res.status_code == 503
    assert "Kunde inte hämta skattetabell 33 kolumn 1 för 1999" in res.json()["error"]

  async def test_a_non_numeric_column_matches_no_rate(self, client: httpx.AsyncClient, company: Any) -> None:
    # parseInt('abc') is NaN: the fallback rows carry an undefined amount and no rate matches the column.
    res = await client.get("/salary/tax-tables/lookup", params={"year": "2026", "table": "33", "column": "abc", "income": "30000"})
    assert res.status_code == 503
    message = "No tax table rates found for table 33, column NaN. Ensure fetchTaxTableRates succeeded before calling lookupTaxAmount."
    assert res.json() == {"error": get_error_message(TaxTableUnavailableError(message, {}))}

  async def test_a_non_numeric_year_is_reported_as_nan(self, client: httpx.AsyncClient, company: Any) -> None:
    res = await client.get("/salary/tax-tables/lookup", params={"year": "abc", "table": "33", "income": "30000"})
    assert res.status_code == 503
    assert "för NaN" in res.json()["error"]

  async def test_a_non_numeric_income_withholds_nothing(self, client: httpx.AsyncClient, company: Any) -> None:
    res = await client.get("/salary/tax-tables/lookup", params={"year": "2026", "table": "33", "income": "abc"})
    assert res.status_code == 200
    assert res.json()["data"] == {"year": 2026, "tableNumber": 33, "column": 1, "income": None, "taxAmount": 0, "source": "local_fallback"}


class TestStatus:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: Any) -> None:
    assert (await anonymous(app, "GET", "/salary/tax-tables/status")).status_code == 401

  async def test_reports_the_fallback_as_not_reachable(self, client: httpx.AsyncClient, company: Any) -> None:
    res = await client.get("/salary/tax-tables/status", params={"year": "2026"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["year"], data["source"], data["reachable"]) == (2026, "fallback", False)
    assert data["checkedAt"].endswith("Z") and len(data["checkedAt"]) == 24

  async def test_reports_unavailable_with_the_message_when_neither_source_answers(self, client: httpx.AsyncClient, company: Any) -> None:
    res = await client.get("/salary/tax-tables/status", params={"year": "1999"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["year"], data["source"], data["reachable"]) == (1999, "unavailable", False)
    assert "Ingen lokal reservdata finns för året 1999" in data["message"]

  async def test_reports_the_api_as_reachable(self, client: httpx.AsyncClient, company: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def from_api(year: int, table_number: int, column: int) -> dict[str, Any]:
      return {"rates": [], "source": "api"}

    monkeypatch.setattr(tax_tables, "fetch_tax_table_rates", from_api)
    data = (await client.get("/salary/tax-tables/status")).json()["data"]
    assert (data["year"], data["source"], data["reachable"]) == (time.localtime().tm_year, "api", True)
