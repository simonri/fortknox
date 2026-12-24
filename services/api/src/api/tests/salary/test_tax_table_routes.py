"""GET /salary/tax-tables/{kommuner,status} (ports of src/app/api/salary/tax-tables/*/route.ts) and their tests,
kommuner/__tests__/route.test.ts (5 cases) and status/__tests__/route.test.ts (3 cases). Three more status cases pin
the fallback, the 'unavailable' answer and the source mapping.

Skatteverket is offline in every test (tests/salary/conftest.py): a 2026 table comes from the bundled fallback.
"""

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from api.common.dates import stockholm_year_month
from api.salary import tax_table_endpoints, tax_tables
from api.tests.salary.conftest import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

KOMMUNER = "/salary/tax-tables/kommuner"
# 00:30 on 1 January 2027 in Sweden.
NEW_YEARS_NIGHT = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)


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


@pytest.fixture
def api_rates(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int, int]]:
  calls: list[tuple[int, int, int]] = []

  async def from_api(year: int, table_number: int, column: int) -> dict[str, Any]:
    calls.append((year, table_number, column))
    return {"rates": [], "source": "api"}

  monkeypatch.setattr(tax_tables, "fetch_tax_table_rates", from_api)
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
    current = stockholm_year_month()["year"]
    res = await client.get(KOMMUNER, params={"year": "not-a-year"})
    assert res.status_code == 200
    assert res.json()["data"]["year"] == current
    assert kommun_rates == [current]

  async def test_falls_back_to_the_swedish_year_on_new_years_night(
    self, client: httpx.AsyncClient, company: Any, kommun_rates: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(tax_table_endpoints, "_now", lambda: NEW_YEARS_NIGHT)
    await client.get(KOMMUNER)
    assert kommun_rates == [2027]

  async def test_caches_per_year(self, client: httpx.AsyncClient, company: Any, kommun_rates: list[int]) -> None:
    await client.get(KOMMUNER, params={"year": "2032"})
    await client.get(KOMMUNER, params={"year": "2032"})
    assert kommun_rates == [2032]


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

  @pytest.mark.parametrize("year", ["2025", None])
  async def test_answers_for_the_year_asked_for_and_reports_the_api_as_reachable(
    self, client: httpx.AsyncClient, company: Any, api_rates: list[tuple[int, int, int]], year: str | None
  ) -> None:
    data = (await client.get("/salary/tax-tables/status", params={"year": year} if year else {})).json()["data"]
    expected = int(year) if year else stockholm_year_month()["year"]
    assert (data["year"], data["source"], data["reachable"]) == (expected, "api", True)

  async def test_takes_the_swedish_year_when_none_is_given_also_on_new_years_night(
    self, client: httpx.AsyncClient, company: Any, api_rates: list[tuple[int, int, int]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(tax_table_endpoints, "_now", lambda: NEW_YEARS_NIGHT)
    await client.get("/salary/tax-tables/status")
    assert api_rates == [(2027, 30, 1)]
