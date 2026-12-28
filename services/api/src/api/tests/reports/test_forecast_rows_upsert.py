"""The batch upsert of forecast rows (upsertForecastRows, src/lib/forecast/rows.ts) over real rows. Its doors, the /api/v1 route and the MCP
tool, are public_api's and mcp's, with their tests; the statement itself is tests/integrity/test_pg_cash_forecast_rows.py's."""

from typing import Any
from uuid import uuid4

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.reports.forecast_rows import UpsertForecastRowsInput, upsert_forecast_rows
from api.tests.fixtures.pg import as_user
from api.tests.reports.conftest import Books
from pydantic import ValidationError
from sqlalchemy import text

ROW = {"external_source": "boom", "external_id": "b-1", "expected_date": "2026-11-20", "amount": 48000.255, "direction": "in", "category": "revenue"}


async def upsert(books: Books, *rows: dict[str, Any], dry_run: bool = False, **more: Any) -> OperationOutcome:
  ctx = OperationContext(session=books.session, company_id=books.company_id, user_id=books.user_id, log=structlog.get_logger())
  door = {"door": more.pop("door")} if "door" in more else {}
  return await upsert_forecast_rows(ctx, UpsertForecastRowsInput.model_validate({"rows": list(rows), **more}), dry_run=dry_run, **door)


async def stored(books: Books) -> list[Any]:
  query = text("SELECT external_id, amount, status, source, confidence, note, created_by FROM cash_forecast_rows WHERE company_id = :c ORDER BY external_id")
  return list(await books.session.execute(query, {"c": books.company_id}))


@pytest.mark.asyncio
class TestUpsertForecastRows:
  async def test_writes_new_rows_then_updates_the_open_ones_and_skips_the_closed(self, books: Books) -> None:
    first = await upsert(books, ROW, {**ROW, "external_id": "b-2", "confidence": "firm"}, source="pms")
    assert (first.ok, first.created, first.data["created"], first.data["updated"], first.data["skipped"]) == (True, True, 2, 0, [])
    shown = first.data["rows"][0]
    assert (shown["external_id"], shown["amount"], shown["currency"], shown["source"], shown["confidence"]) == ("b-1", 48000.26, "SEK", "pms", "likely")
    assert "created_by" not in shown

    await books.session.execute(
      text("UPDATE cash_forecast_rows SET status = 'cancelled' WHERE company_id = :c AND external_id = 'b-2'"), {"c": books.company_id}
    )
    second = await upsert(books, {**ROW, "amount": 100, "note": " Vecka 47 "}, {**ROW, "external_id": "b-2", "amount": 7})
    closed = first.data["rows"][1]["cash_forecast_row_id"]
    skipped = {"cash_forecast_row_id": closed, "external_source": "boom", "external_id": "b-2", "status": "cancelled"}
    assert (second.created, second.data["created"], second.data["updated"], second.data["skipped"]) == (False, 0, 1, [skipped])
    assert [r["cash_forecast_row_id"] for r in second.data["rows"]] == [shown["cash_forecast_row_id"]]
    assert [(r.external_id, float(r.amount), r.status, r.source, r.note, r.created_by) for r in await stored(books)] == [
      ("b-1", 100.0, "open", "pms", "Vecka 47", books.user_id),
      ("b-2", 48000.26, "cancelled", "pms", None, books.user_id),
    ]

  async def test_the_door_names_the_source_when_the_batch_does_not(self, books: Books) -> None:
    await upsert(books, ROW)
    await upsert(books, {**ROW, "external_id": "b-2"}, door="mcp")
    assert [r.source for r in await stored(books)] == ["api", "mcp"]

  async def test_a_dry_run_says_what_would_happen_and_writes_nothing(self, books: Books) -> None:
    await upsert(books, ROW)
    outcome = await upsert(books, {**ROW, "amount": 5}, {**ROW, "external_id": "b-2"}, dry_run=True)
    assert (outcome.dry_run, outcome.preview["would_create"], outcome.preview["would_update"], outcome.preview["skipped"]) == (True, 1, 1, [])
    assert [(r["external_id"], r["confidence"]) for r in outcome.preview["rows"]] == [("b-1", "likely"), ("b-2", "likely")]
    assert [(r.external_id, float(r.amount)) for r in await stored(books)] == [("b-1", 48000.26)]

  async def test_refuses_a_batch_that_points_at_what_is_not_the_companys(self, books: Books) -> None:
    own = await books.invoice(await books.customer(), "F1", 1250)
    other = Books(books.session, uuid4(), books.user_id, books.period_id)
    foreign = await other.invoice(await other.customer(), "F2", 1250)
    value = str(uuid4())
    refused = await upsert(books, {**ROW, "invoice_id": own}, {**ROW, "external_id": "b-2", "invoice_id": foreign, "dimension_value_id": value})
    assert (refused.ok, refused.code, refused.details) == (
      False,
      "CASH_FORECAST_ROW_REFERENCE_NOT_FOUND",
      {"invoice_id": [foreign], "dimension_value_id": [value]},
    )
    assert await stored(books) == []

  async def test_a_viewer_writes_nothing(self, books: Books) -> None:
    await books.role("viewer")
    async with as_user(books.session, books.user_id, books.company_id):
      refused = await upsert(books, ROW)
    assert (refused.ok, refused.code) == (False, "CASH_FORECAST_ROWS_WRITE_FAILED")
    assert "row-level security" in refused.details["reason"]
    assert await stored(books) == []


class TestTheBatch:
  def refusals(self, *rows: dict[str, Any]) -> list[tuple[tuple[int | str, ...], str]]:
    with pytest.raises(ValidationError) as raised:
      UpsertForecastRowsInput.model_validate({"rows": list(rows)})
    return [(e["loc"], e["msg"]) for e in raised.value.errors()]

  def test_names_each_row_once_and_one_invoice_a_row(self) -> None:
    both = {**ROW, "invoice_id": str(uuid4()), "supplier_invoice_id": str(uuid4())}
    assert self.refusals(both, ROW) == [
      (("rows", 0, "supplier_invoice_id"), "A row anticipates one invoice: send invoice_id or supplier_invoice_id, not both."),
      (("rows", 1, "external_id"), "The same external_source and external_id appear twice in the batch."),
    ]

  def test_holds_one_to_500_rows_of_positive_amounts(self) -> None:
    assert len(self.refusals()) == 1
    assert len(self.refusals(*({**ROW, "external_id": str(n)} for n in range(501)))) == 1
    assert [loc for loc, _ in self.refusals({**ROW, "amount": 0})] == [("rows", 0, "amount")]
