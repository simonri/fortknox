"""Port of src/app/api/kpi/preferences/__tests__/route.test.ts, on the stored extension_data row."""

import json
from typing import Any

import httpx
import pytest
from api.reports.kpi_definitions import get_default_preferences
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

URL = "/kpi/preferences"
STORED = {"visibleKpis": ["kpi_a"], "kpiOrder": ["kpi_a", "kpi_b"], "accountOverrides": {"kpi_a": ["3001"]}}
FULL = {"visibleKpis": ["kpi_z"], "kpiOrder": ["kpi_z"], "accountOverrides": {"kpi_z": ["3010"]}, "showMonthlyTable": False}


async def store(books: Books, value: dict[str, Any]) -> None:
  await books.insert("extension_data", extension_id="core/kpi", key="preferences", value=value)


async def rows(books: Books) -> list[Any]:
  found = await books.session.execute(
    text("SELECT user_id, value FROM extension_data WHERE company_id = :c AND extension_id = 'core/kpi' AND key = 'preferences'"), {"c": books.company_id}
  )
  return list(found)


class TestGetKpiPreferences:
  async def test_answers_401_without_a_session(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(URL)).status_code == 401

  async def test_answers_the_defaults_for_a_company_without_stored_preferences(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.json()["data"] == get_default_preferences()


class TestPutKpiPreferences:
  async def test_answers_401_without_a_session(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.put(URL, json={})).status_code == 401

  async def test_answers_403_for_a_read_only_role(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.role("viewer")
    assert (await client.put(URL, json={})).status_code == 403

  async def test_refuses_an_account_override_that_is_not_4_digits(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.put(URL, json={"accountOverrides": {"some_kpi": ["abc"]}})
    assert res.status_code == 400
    assert res.json() == {"error": 'Invalid account number "abc" in some_kpi: must be 4 digits'}
    assert await rows(books) == []

  async def test_saves_and_returns_the_stored_value(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.put(URL, json={"accountOverrides": {"some_kpi": ["3001"]}})
    assert res.status_code == 200
    assert res.json()["data"]["accountOverrides"]["some_kpi"] == ["3001"]

  @pytest.mark.parametrize("body", [{"accountOverrides": {"some_kpi": "not-an-array"}}, {"showMonthlyTable": "yes"}])
  async def test_refuses_a_value_of_the_wrong_type(self, client: httpx.AsyncClient, books: Books, body: dict[str, Any]) -> None:
    await store(books, STORED)
    assert (await client.put(URL, content=json.dumps(body))).status_code == 400

  @pytest.mark.parametrize(
    ("body", "expected"),
    [
      ({"accountOverrides": {"kpi_b": ["4010"]}}, {**STORED, "accountOverrides": {"kpi_b": ["4010"]}, "showMonthlyTable": True}),
      ({}, {**STORED, "showMonthlyTable": True}),
      ({"showMonthlyTable": False}, {**STORED, "showMonthlyTable": False}),
      (FULL, FULL),
    ],
    ids=["only accountOverrides", "empty body", "showMonthlyTable false", "complete object"],
  )
  async def test_merges_what_was_sent_over_the_stored_value(
    self, client: httpx.AsyncClient, books: Books, body: dict[str, Any], expected: dict[str, Any]
  ) -> None:
    await store(books, STORED)
    res = await client.put(URL, json=body)
    assert res.status_code == 200
    assert [row.value for row in await rows(books)] == [expected]

  async def test_falls_back_to_the_defaults_for_a_row_never_written(self, client: httpx.AsyncClient, books: Books) -> None:
    assert (await client.put(URL, json={"visibleKpis": ["kpi_new"]})).status_code == 200
    assert (await rows(books))[0].value == {**get_default_preferences(), "visibleKpis": ["kpi_new"]}

  async def test_a_colleagues_row_is_updated_in_place_with_the_last_writer(self, client: httpx.AsyncClient, books: Books, other_user: Any) -> None:
    await books.insert("extension_data", user_id=other_user.id, extension_id="core/kpi", key="preferences", value=STORED)
    assert (await client.put(URL, json={"visibleKpis": ["kpi_a"]})).status_code == 200
    assert [row.user_id for row in await rows(books)] == [books.user_id]
