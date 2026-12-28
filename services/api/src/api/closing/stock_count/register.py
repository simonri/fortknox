"""The register of year-end stock counts (src/lib/bokslut/stock-count/register.ts): read, make and change a draft, delete a draft.
Signing lives in signing.py, booking in booking.py. The freeze and writer-role triggers (inventory_counts_guard,
enforce_company_writer_role) hold for every write.

A count is a dict of its inventory_counts row (StockCountRecord): ids, dates and times as text, amounts as Decimal."""

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.repository import PeriodRow, fiscal_period_or_raise
from api.closing.rows import uuid_or_none
from api.closing.stock_count import repository
from api.closing.stock_count.errors import StockCountError, stock_count_error_from_db
from api.closing.stock_count.schemas import SaveStockCountSchema
from api.closing.stock_count.valuation import category_totals, stock_row_value
from api.common.zod import parse
from api.money import from_double, sum_ore, to_double


async def load_fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> PeriodRow:
  period = await fiscal_period_or_raise(session, company_id, UUID(fiscal_period_id))
  if period is None:
    raise StockCountError("STOCK_COUNT_NO_PERIOD")
  return period


async def load_stock_count_record(session: AsyncSession, company_id: UUID, count_id: str) -> dict[str, Any]:
  """STOCK_COUNT_NOT_FOUND also for an id that is no uuid."""
  id_ = uuid_or_none(count_id)
  record = await repository.count(session, company_id, id_) if id_ else None
  if record is None:
    raise StockCountError("STOCK_COUNT_NOT_FOUND")
  return record


async def load_stock_count_rows(session: AsyncSession, company_id: UUID, count_id: str) -> list[dict[str, Any]]:
  return await repository.count_rows(session, company_id, UUID(count_id))


def build_stock_count_view(record: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """StockCountView: the record with its rows, the totals per kind of stock and the total value."""
  totals = category_totals(rows)
  return {**record, "rows": list(rows), "totals": totals, "total_value": sum_ore(total["value"] for total in totals)}


@asynccontextmanager
async def write(session: AsyncSession) -> AsyncIterator[None]:
  """The writes of the block, all or none; a refusal of the database is answered as its StockCountError."""
  try:
    async with session.begin_nested():
      yield
  except DBAPIError as error:
    if refusal := stock_count_error_from_db(error):
      raise refusal from error
    raise


async def list_stock_counts(session: AsyncSession, company_id: UUID, *, fiscal_period_id: str | None = None) -> list[dict[str, Any]]:
  """The company's counts, newest first, optionally for one fiscal year, each with row_count and total_value."""
  records = await repository.counts(session, company_id, UUID(fiscal_period_id) if fiscal_period_id else None)
  totals = await repository.row_totals(session, company_id, [record["id"] for record in records])
  listed = []
  for record in records:
    row_count, value = totals.get(record["id"], (0, 0))
    listed.append({**record, "row_count": row_count, "total_value": sum_ore([value])})
  return listed


def _assert_dates(period: PeriodRow, body: SaveStockCountSchema) -> None:
  if body.count_date != period.period_end and not body.roll_forward_note:
    raise StockCountError("STOCK_COUNT_ROLL_FORWARD_REQUIRED", {"balance_date": period.period_end})


async def _assert_articles(session: AsyncSession, company_id: UUID, body: SaveStockCountSchema) -> None:
  named = list(dict.fromkeys(row.article_id for row in body.rows if row.article_id))
  known = await repository.known_articles(session, company_id, named) if named else set()
  if missing := [id_ for id_ in named if id_ not in known]:
    raise StockCountError("STOCK_COUNT_ARTICLE_NOT_FOUND", {"article_ids": missing})


def _notes(balance_date: str, body: SaveStockCountSchema) -> dict[str, Any]:
  return {
    "count_date": date.fromisoformat(body.count_date),
    "roll_forward_note": None if body.count_date == balance_date else body.roll_forward_note or None,
    "note": body.note or None,
  }


def _row_values(body: SaveStockCountSchema) -> list[dict[str, Any]]:
  return [
    {
      "position": position,
      "article_id": UUID(row.article_id) if row.article_id else None,
      "description": row.description,
      "category": row.category,
      "unit": row.unit,
      "quantity": from_double(to_double(row.quantity)),
      "unit_cost": from_double(to_double(row.unit_cost)),
      "write_down_percent": from_double(to_double(row.write_down_percent)),
      "value": stock_row_value(row.quantity, row.unit_cost, row.write_down_percent),
    }
    for position, row in enumerate(body.rows, start=1)
  ]


async def create_stock_count(session: AsyncSession, company_id: UUID, user_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """A new draft count for a fiscal year (SaveStockCountSchema), its rows valued here."""
  body = parse(SaveStockCountSchema, input_)
  period = await load_fiscal_period(session, company_id, body.fiscal_period_id)
  _assert_dates(period, body)
  await _assert_articles(session, company_id, body)
  async with write(session):
    values = {"fiscal_period_id": UUID(period.id), "balance_date": date.fromisoformat(period.period_end), **_notes(period.period_end, body)}
    record = await repository.insert_count(session, company_id, user_id, values)
    await repository.replace_rows(session, company_id, UUID(record["id"]), _row_values(body))
  return build_stock_count_view(record, await load_stock_count_rows(session, company_id, record["id"]))


def _assert_draft(record: Mapping[str, Any]) -> None:
  if record["status"] != "draft":
    raise StockCountError("STOCK_COUNT_LOCKED")
  if record["signing_request_id"]:
    raise StockCountError("STOCK_COUNT_SIGNING_PENDING")


async def update_stock_count(session: AsyncSession, company_id: UUID, count_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Change a draft: its dates and notes, and its rows replaced by the ones given."""
  body = parse(SaveStockCountSchema, input_)
  current = await load_stock_count_record(session, company_id, count_id)
  _assert_draft(current)
  if body.fiscal_period_id != current["fiscal_period_id"]:
    raise StockCountError("STOCK_COUNT_LOCKED", {"field": "fiscal_period_id"})
  period = await load_fiscal_period(session, company_id, current["fiscal_period_id"])
  _assert_dates(period, body)
  await _assert_articles(session, company_id, body)
  id_ = UUID(current["id"])
  async with write(session):
    record = await repository.update_count(session, company_id, id_, status="draft", values=_notes(current["balance_date"], body))
    if record is None:
      raise StockCountError("STOCK_COUNT_LOCKED")
    await repository.replace_rows(session, company_id, id_, _row_values(body))
  return build_stock_count_view(record, await load_stock_count_rows(session, company_id, record["id"]))


async def delete_stock_count(session: AsyncSession, company_id: UUID, count_id: str) -> None:
  """Delete a draft (a signed count is kept: the freeze trigger refuses it too)."""
  current = await load_stock_count_record(session, company_id, count_id)
  _assert_draft(current)
  async with write(session):
    await repository.delete_count(session, company_id, UUID(current["id"]))
