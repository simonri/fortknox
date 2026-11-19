"""PostgREST-shaped writes for the supplier-invoice services: `.insert(values).select()` and `.update(values).eq(...)
.select()` as one statement in a savepoint answering `{ data, error }` (api.accounts.ops.attempt).

The values travel as one JSON document read through `jsonb_populate_record(set)` on the table's row type, which is what
PostgREST did with a request body: each column takes the JSON value through its own type's input (a date string, a
uuid string, a numeric, a jsonb object), and only the listed columns are written, so the others keep their defaults.
Column names come from the service code, never from the request.
"""

import datetime as dt
import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt


def _json_default(value: Any) -> Any:
  if isinstance(value, Decimal):
    # A numeric column reads the text through numeric_in, so no digit is lost on the way.
    return str(value)
  if isinstance(value, dt.datetime | dt.date):
    return value.isoformat()
  if isinstance(value, UUID):
    return str(value)
  raise TypeError(f"not JSON serializable: {type(value).__name__}")


def to_json(value: Any) -> str:
  return json.dumps(value, default=_json_default, ensure_ascii=False)


async def insert_rows(session: AsyncSession, table: str, values: Mapping[str, Any] | Sequence[Mapping[str, Any]], *, returning: str = "*") -> DbResult:
  """`.insert(values).select(returning)`: one row or a batch (PostgREST's array insert, the union of the keys)."""
  rows = [values] if isinstance(values, Mapping) else list(values)
  columns: list[str] = []
  for row in rows:
    for column in row:
      if column not in columns:
        columns.append(column)
  cols = ", ".join(columns)
  return await attempt(
    session,
    f"INSERT INTO {table} ({cols}) SELECT {cols} FROM jsonb_populate_recordset(NULL::{table}, CAST(:rows AS jsonb)) RETURNING {returning}",
    {"rows": to_json(rows)},
  )


async def update_rows(
  session: AsyncSession, table: str, values: Mapping[str, Any], where: str, params: Mapping[str, Any] | None = None, *, returning: str = "*"
) -> DbResult:
  """`.update(values)` with the filters as SQL (`where`, over `params`), answering the updated rows."""
  columns = list(values)
  if not columns:
    return await attempt(session, f"SELECT {returning} FROM {table} WHERE {where}", params or {})
  cols = ", ".join(columns)
  src = ", ".join(f"r.{c}" for c in columns)
  return await attempt(
    session,
    f"UPDATE {table} SET ({cols}) = (SELECT {src} FROM jsonb_populate_record(NULL::{table}, CAST(:_values AS jsonb)) r) WHERE {where} RETURNING {returning}",
    {**(params or {}), "_values": to_json(dict(values))},
  )
