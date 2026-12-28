"""`.from(table).insert(values).select().single()` for the invoice routes (invoicing.api.02): one INSERT ... RETURNING *
whose parameters are bound as text and cast to each column's own type, so a row built from JSON-shaped values (ISO
dates, uuid strings, jsonb dicts, JS-double amounts) inserts the way PostgREST coerced it."""

import json
from collections.abc import Sequence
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


async def insert_rows(session: AsyncSession, table: str, rows: list[dict[str, Any]]) -> None:
  """`.from(table).insert(rows)`: one INSERT of every row (all or nothing), each value cast like insert_returning's."""
  if not rows:
    return
  types = await _column_types(session, table)
  columns = list(dict.fromkeys(c for row in rows for c in row))
  params: dict[str, Any] = {}
  tuples: list[str] = []
  for i, row in enumerate(rows):
    cells: list[str] = []
    for c in columns:
      if c in row:
        params[f"{c}_{i}"] = _as_text(row[c])
        cells.append(f"CAST(CAST(:{c}_{i} AS text) AS {types[c]})")
      else:
        cells.append("DEFAULT")
    tuples.append(f"({', '.join(cells)})")
  await session.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES {', '.join(tuples)}"), params)


async def update_returning(
  session: AsyncSession, table: str, values: dict[str, Any], where: dict[str, Any], returning: str = "*", *, where_null: Sequence[str] = ()
) -> list[dict[str, Any]]:
  """`.from(table).update(values).eq(...).is(..., null).select(returning)`: the updated rows as PostgREST's JSON. The
  `where` values are cast to their columns' types the same way; `where_null` names the `.is(column, null)` filters. A
  database error propagates."""
  types = await _column_types(session, table)
  params = {f"v_{c}": _as_text(v) for c, v in values.items()} | {f"w_{c}": _as_text(v) for c, v in where.items()}
  assignments = ", ".join(f"{c} = CAST(CAST(:v_{c} AS text) AS {types[c]})" for c in values)
  conditions = " AND ".join(f"{c} = CAST(CAST(:w_{c} AS text) AS {types[c]})" for c in where) + "".join(f" AND {c} IS NULL" for c in where_null)
  rows = (await session.execute(text(f"UPDATE {table} SET {assignments} WHERE {conditions} RETURNING {returning}"), params)).mappings().all()
  return [pg_row(r) for r in rows]
