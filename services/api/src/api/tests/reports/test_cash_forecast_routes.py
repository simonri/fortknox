"""Port of src/app/api/reports/cash-forecast/__tests__/routes.test.ts: the doors, over real rows. The projection is the engine's, stood
in here (lib/forecast, reports.api.11)."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from api.reports import forecast_build
from api.tests.reconciliation.rows import failing_statements
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ROW = "11111111-1111-4111-8111-111111111111"

FORECAST = "/reports/cash-forecast"
ROWS = f"{FORECAST}/rows"
VALID = {"expected_date": "2026-11-20", "amount": 48000, "direction": "in", "category": "revenue", "confidence": "likely", "note": "Bokning vecka 47"}
PROJECTION = {"currency": "SEK", "today": "2026-10-29", "opening": {"amount": 412500, "source": "bank"}, "complete": True, "caveats": []}


@pytest.fixture(autouse=True)
def projection(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  build = AsyncMock(return_value=PROJECTION)
  monkeypatch.setattr(forecast_build, "build_cash_forecast", build)
  return build


async def expected(books: Books, day: str, **columns: Any) -> str:
  row = {"amount": 100, "direction": "in", "category": "revenue", "source": "manual", "status": "open", "confidence": "likely", "currency": "SEK"}
  return await books.insert("cash_forecast_rows", **{**row, "expected_date": day, **columns})


async def stored(books: Books) -> list[Any]:
  rows = await books.session.execute(text("SELECT * FROM cash_forecast_rows WHERE company_id = :c ORDER BY expected_date"), {"c": books.company_id})
  return list(rows)


@pytest.mark.parametrize(("method", "url"), [("GET", FORECAST), ("POST", ROWS), ("POST", f"{ROWS}/{ROW}/cancel")])
async def test_a_session_is_required(anonymous: httpx.AsyncClient, projection: AsyncMock, method: str, url: str) -> None:
  assert (await anonymous.request(method, url)).status_code == 401
  projection.assert_not_awaited()


class TestForecast:
  async def test_the_projection_and_the_open_unlinked_rows_dated_before_today(self, client: httpx.AsyncClient, books: Books, projection: AsyncMock) -> None:
    past = await expected(books, "2026-10-28", amount="48000.00")
    earlier = await expected(books, "2026-10-20")
    await expected(books, "2026-10-29")
    await expected(books, "2026-10-21", status="cancelled")
    await expected(books, "2026-10-22", company_id=uuid4())
    # A row pointing at an invoice yields to it.
    await expected(books, "2026-10-21", invoice_id=await books.invoice(await books.customer(), "F1", 100))
    await expected(books, "2026-10-21", supplier_invoice_id=str(uuid4()))

    res = await client.get(FORECAST, params={"weeks": "8"})
    assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store"), res.text
    assert res.json()["data"]["forecast"] == PROJECTION
    rows = res.json()["data"]["past_rows"]
    assert [(row["cash_forecast_row_id"], row["amount"]) for row in rows] == [(earlier, 100), (past, 48000)]
    assert set(rows[0]) == {
      *("cash_forecast_row_id", "expected_date", "amount", "direction", "currency", "category", "source", "external_source", "external_id"),
      *("confidence", "dimension_value_id", "invoice_id", "supplier_invoice_id", "status", "matched_transaction_id", "note", "created_at", "updated_at"),
    }
    [call] = projection.await_args_list
    assert (call.args[1:], call.kwargs) == ((books.company_id,), {"weeks": 8})

  @pytest.mark.parametrize("weeks", ["27", "0", "1.5"])
  async def test_400_for_a_horizon_outside_1_to_26_weeks(self, client: httpx.AsyncClient, books: Books, projection: AsyncMock, weeks: str) -> None:
    assert (await client.get(FORECAST, params={"weeks": weeks})).status_code == 400
    projection.assert_not_awaited()

  async def test_answers_its_code_when_the_projection_throws(self, client: httpx.AsyncClient, books: Books, projection: AsyncMock) -> None:
    projection.side_effect = RuntimeError("opening balance read failed")
    res = await client.get(FORECAST)
    assert (res.status_code, res.json()["error"]["code"]) == (500, "CASH_FORECAST_FAILED")


class TestAddRow:
  async def test_adds_a_manual_row_without_an_outside_key(self, client: httpx.AsyncClient, books: Books) -> None:
    res = await client.post(ROWS, json=VALID)
    assert res.status_code == 201, res.text
    [row] = await stored(books)
    answered = res.json()["data"]["row"]
    assert (answered["cash_forecast_row_id"], answered["amount"], answered["source"], answered["currency"]) == (str(row.id), 48000, "manual", "SEK")
    assert (str(row.expected_date), row.amount, row.direction, row.category, row.confidence, row.note) == (
      "2026-11-20",
      48000,
      "in",
      "revenue",
      "likely",
      VALID["note"],
    )
    assert (row.external_source, row.external_id, row.created_by, row.status) == (None, None, books.user_id, "open")

  async def test_rounds_to_the_ore_and_stores_an_empty_note_as_none(self, client: httpx.AsyncClient, books: Books) -> None:
    body = {key: value for key, value in VALID.items() if key != "confidence"}
    assert (await client.post(ROWS, json={**body, "amount": 100.005, "note": "   "})).status_code == 201
    [row] = await stored(books)
    assert (float(row.amount), row.note, row.confidence) == (100.01, None, "likely")

  @pytest.mark.parametrize("wrong", [{"amount": 0}, {"amount": -5}, {"direction": "sideways"}, {"category": "snacks"}, {"expected_date": "20 november"}])
  async def test_400_writes_nothing(self, client: httpx.AsyncClient, books: Books, wrong: dict[str, Any]) -> None:
    assert (await client.post(ROWS, json={**VALID, **wrong})).status_code == 400
    assert await stored(books) == []

  async def test_a_refused_write_answers_its_code(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.session.execute(text("ALTER TABLE cash_forecast_rows ADD CONSTRAINT refuse_all CHECK (false) NOT VALID"))
    res = await client.post(ROWS, json=VALID)
    assert (res.status_code, res.json()["error"]["code"]) == (500, "CASH_FORECAST_ROWS_WRITE_FAILED")

  async def test_403_for_a_member_who_may_not_write(self, client: httpx.AsyncClient, books: Books) -> None:
    await books.role("viewer")
    assert (await client.post(ROWS, json=VALID)).status_code == 403
    assert await stored(books) == []


class TestCancelRow:
  async def test_cancels_an_open_row_once(self, client: httpx.AsyncClient, books: Books) -> None:
    row = await expected(books, "2026-11-20")
    other = await expected(books, "2026-11-21")
    for _ in range(2):
      res = await client.post(f"{ROWS}/{row}/cancel")
      assert (res.status_code, res.json()["data"]["row"]["status"]) == (200, "cancelled")
    assert {str(r.id): r.status for r in await stored(books)} == {row: "cancelled", other: "open"}

  async def test_404_for_an_id_that_names_no_row_of_the_company(self, client: httpx.AsyncClient, books: Books) -> None:
    for row in ("nope", str(uuid4()), await expected(books, "2026-11-20", company_id=uuid4())):
      res = await client.post(f"{ROWS}/{row}/cancel")
      assert (res.status_code, res.json()["error"]["code"]) == (404, "CASH_FORECAST_ROW_NOT_FOUND")

  async def test_409_for_a_row_a_bank_transaction_realised(self, client: httpx.AsyncClient, books: Books) -> None:
    row = await expected(books, "2026-11-20", status="realised")
    res = await client.post(f"{ROWS}/{row}/cancel")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CASH_FORECAST_ROW_NOT_OPEN")
    assert [r.status for r in await stored(books)] == ["realised"]

  async def test_an_unreadable_row_answers_its_code_and_cancels_nothing(self, client: httpx.AsyncClient, books: Books) -> None:
    row = await expected(books, "2026-11-20")
    async with failing_statements(books.session, "FROM cash_forecast_rows", "permission denied for table cash_forecast_rows", "42501"):
      res = await client.post(f"{ROWS}/{row}/cancel")
    assert (res.status_code, res.json()["error"]["code"]) == (500, "CASH_FORECAST_ROWS_READ_FAILED")
    # The read failed in the database; the caller's transaction still works.
    assert [r.status for r in await stored(books)] == ["open"]
