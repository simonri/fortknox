"""`.from(table).insert(values).select().single()` for the invoice routes (invoicing.api.02): one INSERT ... RETURNING *
whose parameters are bound as text and cast to each column's own type, so a row built from JSON-shaped values (ISO
dates, uuid strings, jsonb dicts, JS-double amounts) inserts the way PostgREST coerced it."""

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.money import from_double

_COLUMN_TYPES: dict[str, dict[str, str]] = {}


async def _column_types(session: AsyncSession, table: str) -> dict[str, str]:
  if table not in _COLUMN_TYPES:
    rows = await session.execute(
      text("""
        SELECT attname, format_type(atttypid, atttypmod) AS type FROM pg_attribute
        WHERE attrelid = CAST(:t AS regclass) AND attnum > 0 AND NOT attisdropped
      """),
      {"t": f"public.{table}"},
    )
    _COLUMN_TYPES[table] = {r.attname: r.type for r in rows}
  return _COLUMN_TYPES[table]


def _as_text(value: Any) -> str | None:
  if value is None:
    return None
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, dict | list):
    return json.dumps(value)
  if isinstance(value, float):
    return str(from_double(value))
  if isinstance(value, Decimal | int | UUID):
    return str(value)
  if isinstance(value, datetime | date):
    return value.isoformat()
  return str(value)


async def insert_returning(session: AsyncSession, table: str, values: dict[str, Any]) -> dict[str, Any]:
  """Insert one row and return it as PostgREST's JSON. A database error propagates."""
  types = await _column_types(session, table)
  columns = list(values)
  placeholders = ", ".join(f"CAST(CAST(:{c} AS text) AS {types[c]})" for c in columns)
  row = (
    (await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) RETURNING *"), {c: _as_text(values[c]) for c in columns}))
    .mappings()
    .one()
  )
  return pg_row(row)
