"""Bank transactions with no bookkeeping (port of src/lib/transactions/unbooked.ts).

The ONE definition behind every "is the ledger complete for this range" figure: the period-lock guard
(count_unbooked_in_period), gnubok_vat_close_check, the Accounted://attention resource and the data_status block on
the MCP report tools.

A bank row is open work when it is not ignored, not triaged as private, and anchored to no live verifikat. The database
holds that answer: the view public.open_bank_rows, on public.bank_row_anchors, which public.is_transaction_booked reads
too. A list of work or a count reads the view, whatever its page or filters; only a list that shows booked rows filters
with booked_filter, which is per row. Never ask journal_entry_id: a row booked through a voucher link or a payment keeps
it NULL, and a pointer at a reversed verifikat books nothing.

Two legs, because callers word them differently:

  untriaged:         is_business IS NULL. Never triaged.
  business_unbooked: is_business = true. Triaged, and no verifikat.

Every read runs in a savepoint and a failure raises, so a caller can fail closed: never 0 for a check that did not
run.
"""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields, error_message


class UnbookedBankTransactions(TypedDict):
  total: int
  untriaged: int
  business_unbooked: int


def _message(err: DBAPIError) -> str:
  """The PostgREST error's `message`: the server's text, without SQLAlchemy's `[SQL: ...]` suffix."""
  fields = database_error_fields(err)
  return str(fields["message"]) if fields is not None else error_message(err)


def booked_filter(alias: str = "transactions") -> str:
  """applyBookedFilter: the complement on the anchor, as a WHERE condition on `alias`: rows a live verifikat books."""
  return f"public.is_transaction_booked({alias}.id)"


def _range_sql(params: dict[str, Any], from_date: str | None, to_date: str | None) -> str:
  sql = ""
  if from_date:
    sql += " AND date >= CAST(CAST(:from_date AS text) AS date)"
    params["from_date"] = from_date
  if to_date:
    sql += " AND date <= CAST(CAST(:to_date AS text) AS date)"
    params["to_date"] = to_date
  return sql


async def _count_open_rows(session: AsyncSession, leg: str, condition: str, params: dict[str, Any]) -> int:
  try:
    async with session.begin_nested():
      count = await session.execute(text(f"SELECT count(*) FROM open_bank_rows WHERE company_id = CAST(:c AS uuid) AND {condition}"), params)
  except DBAPIError as err:
    raise RuntimeError(f"{leg} transaction count failed: {_message(err)}") from err
  return int(count.scalar_one())


async def count_unbooked_bank_transactions(
  session: AsyncSession, company_id: UUID | str, *, from_date: str | None = None, to_date: str | None = None
) -> UnbookedBankTransactions:
  """countUnbookedBankTransactions: the company's unbooked bank transactions, optionally inside the inclusive
  YYYY-MM-DD range on transactions.date, as {total, untriaged, business_unbooked}. Raises on any query failure."""
  params: dict[str, Any] = {"c": str(company_id)}
  range_sql = _range_sql(params, from_date, to_date)
  untriaged = await _count_open_rows(session, "untriaged", f"is_business IS NULL{range_sql}", params)
  business_unbooked = await _count_open_rows(session, "business", f"is_business = true{range_sql}", params)
  return {"total": untriaged + business_unbooked, "untriaged": untriaged, "business_unbooked": business_unbooked}
