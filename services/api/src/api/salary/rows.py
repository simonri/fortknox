"""The table reads and writes the salary routes share, in the shape the TS's supabase-js calls had: one statement in a
savepoint answering `{ data, error }` (api.accounts.ops.attempt), rows as PostgREST's JSON carried them
(api.bookkeeping.rows.pg_row).

Writes read the JSON body into the row type as PostgREST does (jsonb_populate_record), so every column takes
Postgres' own cast of the JSON value: a date string, a numeric, a jsonb bag or a uuid all land as PostgREST stored
them, and a malformed value is the database's refusal. Column names come from route code, never from the request.
"""

from collections.abc import Mapping
from datetime import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message, sqlstate
from api.bookkeeping.rows import pg_row
from api.common.js_json import js_stringify, to_js_value

__all__ = ["DbResult", "attempt", "db_message", "insert_returning", "json_rows", "sqlstate", "update_returning", "upsert_returning"]


def _time_text(value: Any) -> Any:
  """A `time` column as PostgREST's JSON carried it ('HH:MM:SS', fractional seconds when set)."""
  return value.isoformat() if isinstance(value, time) else value


def json_row(mapping: Any) -> dict[str, Any]:
  return {k: _time_text(v) for k, v in pg_row(mapping).items()}


def json_rows(result: DbResult) -> list[dict[str, Any]]:
  return [json_row(r) for r in result.rows]


def _payload(values: Mapping[str, Any]) -> str:
  return js_stringify(to_js_value(dict(values)))


def _where(filters: Mapping[str, Any], alias: str = "") -> tuple[str, dict[str, Any]]:
  """Equality filters, each value bound as text and cast to the column's own type (as PostgREST's `eq` does)."""
  clauses: list[str] = []
  params: dict[str, Any] = {}
  prefix = f"{alias}." if alias else ""
  for i, (column, value) in enumerate(filters.items()):
    key = f"w{i}"
    if value is None:
      clauses.append(f"{prefix}{column} IS NULL")
      continue
    clauses.append(
      f"{prefix}{column}::text = CAST(:{key} AS text)" if column not in _TYPED else f"{prefix}{column} = CAST(CAST(:{key} AS text) AS {_TYPED[column]})"
    )
    params[key] = str(value)
  return " AND ".join(clauses) or "true", params


# Filter columns cast to their type (so a malformed uuid is refused with 22P02, as PostgREST answered it).
_TYPED = {
  "id": "uuid",
  "company_id": "uuid",
  "user_id": "uuid",
  "employee_id": "uuid",
  "salary_run_id": "uuid",
  "salary_run_employee_id": "uuid",
}


async def insert_returning(session: AsyncSession, table: str, values: Mapping[str, Any], *, returning: str = "*") -> DbResult:
  """`.insert(values).select()`: the inserted row."""
  cols = ", ".join(values)
  picks = ", ".join(f"v.{k}" for k in values)
  return await attempt(
    session,
    f"INSERT INTO {table} ({cols}) SELECT {picks} FROM jsonb_populate_record(NULL::public.{table}, CAST(:p AS jsonb)) v RETURNING {returning}",
    {"p": _payload(values)},
  )


async def insert_many_returning(session: AsyncSession, table: str, rows: list[dict[str, Any]], *, returning: str = "*") -> DbResult:
  """`.insert(rows).select()` of several rows in one statement, in the given order (every row carries the same keys)."""
  keys = list(rows[0])
  cols = ", ".join(keys)
  picks = ", ".join(f"v.{k}" for k in keys)
  return await attempt(
    session,
    f"INSERT INTO {table} ({cols}) SELECT {picks} FROM jsonb_populate_recordset(NULL::public.{table}, CAST(:p AS jsonb)) "
    + f"WITH ORDINALITY AS v ORDER BY v.ordinality RETURNING {returning}",
    {"p": js_stringify(to_js_value(rows))},
  )


async def upsert_returning(session: AsyncSession, table: str, values: Mapping[str, Any], *, on_conflict: str, returning: str = "*") -> DbResult:
  """`.upsert(values, { onConflict })`: every given column is written on conflict."""
  cols = ", ".join(values)
  picks = ", ".join(f"v.{k}" for k in values)
  updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  return await attempt(
    session,
    f"INSERT INTO {table} ({cols}) SELECT {picks} FROM jsonb_populate_record(NULL::public.{table}, CAST(:p AS jsonb)) v "
    + f"ON CONFLICT ({on_conflict}) DO UPDATE SET {updates} RETURNING {returning}",
    {"p": _payload(values)},
  )


async def upsert_many_returning(session: AsyncSession, table: str, rows: list[dict[str, Any]], *, on_conflict: str, returning: str = "*") -> DbResult:
  """`.upsert(rows, { onConflict })` of several rows in one statement (every row carries the same keys)."""
  keys = list(rows[0])
  cols = ", ".join(keys)
  picks = ", ".join(f"v.{k}" for k in keys)
  updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in keys)
  return await attempt(
    session,
    f"INSERT INTO {table} ({cols}) SELECT {picks} FROM jsonb_populate_recordset(NULL::public.{table}, CAST(:p AS jsonb)) "
    + f"WITH ORDINALITY AS v ORDER BY v.ordinality ON CONFLICT ({on_conflict}) DO UPDATE SET {updates} RETURNING {returning}",
    {"p": js_stringify(to_js_value(rows))},
  )


async def update_returning(session: AsyncSession, table: str, values: Mapping[str, Any], filters: Mapping[str, Any], *, returning: str = "*") -> DbResult:
  """`.update(values).eq(...)...select()`: the updated rows. An empty update rewrites nothing and still answers the
  matched rows, as PostgREST's empty PATCH did."""
  where, params = _where(filters, alias="t")
  returning_cols = returning if returning == "*" else ", ".join(f"t.{c.strip()}" for c in returning.split(","))
  if not values:
    return await attempt(session, f"SELECT {'t.*' if returning == '*' else returning_cols} FROM {table} t WHERE {where}", params)
  assignments = ", ".join(f"{k} = v.{k}" for k in values)
  params["p"] = _payload(values)
  return await attempt(
    session,
    f"UPDATE {table} t SET {assignments} FROM jsonb_populate_record(NULL::public.{table}, CAST(:p AS jsonb)) v "
    + f"WHERE {where} RETURNING {'t.*' if returning == '*' else returning_cols}",
    params,
  )


async def select_rows(session: AsyncSession, table: str, filters: Mapping[str, Any], *, columns: str = "*", order: str | None = None) -> DbResult:
  where, params = _where(filters)
  return await attempt(session, f"SELECT {columns} FROM {table} WHERE {where}{f' ORDER BY {order}' if order else ''}", params)


def error_fields(error: Any) -> dict[str, Any]:
  """`{code, message}` of a driver error, as supabase-js' PostgrestError carried them."""
  return {"code": sqlstate(error), "message": db_message(error)}
