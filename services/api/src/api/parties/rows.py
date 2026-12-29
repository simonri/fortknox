"""The table reads and writes the register routes (customers, suppliers, articles, parties) share, in the shape the
TS's supabase-js calls had: one statement in a savepoint answering `{ data, error }` (api.accounts.ops.attempt), with
rows as PostgREST's JSON carried them (api.bookkeeping.rows.pg_row).

Ids are bound as text and cast by Postgres, so a malformed id is the database's refusal (22P02) as PostgREST answered
it. Column names come from the route code, never from the request.
"""

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, sqlstate
from api.bookkeeping.rows import pg_row

__all__ = ["DbResult", "bind", "insert_many_returning", "insert_returning", "json_rows", "select_rows", "sqlstate", "update_returning"]

# Columns that are uuids: bound as text and cast, so a bad value is refused by Postgres (22P02).
_UUID_COLUMNS = frozenset({"id", "company_id", "user_id", "party_id", "customer_id", "supplier_id", "article_id", "merged_into"})
_JSONB_COLUMNS = frozenset({"default_dimensions"})


def bind(value: Any) -> Any:
  """A JSON number as Postgres read it from PostgREST's body: a float goes to numeric through its shortest text."""
  if isinstance(value, float):
    return Decimal(repr(value))
  return value


def _placeholder(column: str, param: str) -> str:
  if column in _JSONB_COLUMNS:
    return f"CAST(:{param} AS jsonb)"
  return f"CAST(CAST(:{param} AS text) AS uuid)" if column in _UUID_COLUMNS else f":{param}"


def _bind_column(column: str, value: Any) -> Any:
  if value is None:
    return None
  if column in _JSONB_COLUMNS:
    return json.dumps(value)
  return str(value) if column in _UUID_COLUMNS else bind(value)


def _where(filters: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
  clauses: list[str] = []
  params: dict[str, Any] = {}
  for i, (column, value) in enumerate(filters.items()):
    key = f"w{i}"
    if value is None:
      clauses.append(f"{column} IS NULL")
      continue
    clauses.append(f"{column} = CAST(CAST(:{key} AS text) AS uuid)" if column in _UUID_COLUMNS else f"{column} = :{key}")
    params[key] = str(value) if column in _UUID_COLUMNS else bind(value)
  return " AND ".join(clauses) or "true", params


def json_rows(result: DbResult) -> list[dict[str, Any]]:
  return [pg_row(r) for r in result.rows]


async def select_rows(session: AsyncSession, table: str, filters: Mapping[str, Any], *, columns: str = "*", order: str | None = None) -> DbResult:
  where, params = _where(filters)
  return await attempt(session, f"SELECT {columns} FROM {table} WHERE {where}{f' ORDER BY {order}' if order else ''}", params)


async def insert_returning(session: AsyncSession, table: str, values: Mapping[str, Any]) -> DbResult:
  """`.insert(values).select().single()`: the inserted row."""
  columns = list(values)
  params = {c: _bind_column(c, v) for c, v in values.items()}
  return await attempt(
    session,
    f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(_placeholder(c, c) for c in columns)}) RETURNING *",
    params,
  )


async def update_returning(session: AsyncSession, table: str, values: Mapping[str, Any], filters: Mapping[str, Any]) -> DbResult:
  """`.update(values).eq(...)...select()`: the updated rows. An empty update rewrites nothing and still answers the
  matched rows, as PostgREST's empty PATCH did."""
  where, params = _where(filters)
  assignments = ", ".join(f"{c} = {_placeholder(c, f'v_{c}')}" for c in values) or "id = id"
  params |= {f"v_{c}": _bind_column(c, v) for c, v in values.items()}
  return await attempt(session, f"UPDATE {table} SET {assignments} WHERE {where} RETURNING *", params)


async def insert_many_returning(session: AsyncSession, table: str, rows: Sequence[Mapping[str, Any]], *, upsert: bool = False) -> DbResult:
  """`.insert(rows).select()`, or `.upsert(rows, { onConflict: 'id' }).select()`: one statement for rows with the same
  columns, answering the rows as written, in order."""
  columns = list(rows[0])
  params = {f"{c}_{i}": _bind_column(c, row[c]) for i, row in enumerate(rows) for c in columns}
  values = ", ".join(f"({', '.join(_placeholder(c, f'{c}_{i}') for c in columns)})" for i in range(len(rows)))
  conflict = f" ON CONFLICT (id) DO UPDATE SET {', '.join(f'{c} = EXCLUDED.{c}' for c in columns)}" if upsert else ""
  return await attempt(session, f"INSERT INTO {table} ({', '.join(columns)}) VALUES {values}{conflict} RETURNING *", params)
