"""Rows as Accounted's PostgREST JSON carried them, for the bookkeeping routes that answer table rows as they are."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from api.events.pg_timestamptz import postgres_json_timestamptz

# PostgREST's PGRST116 message for `.single()` on zero (or several) rows.
SINGLE_ROW_MESSAGE = "JSON object requested, multiple (or no) rows returned"


def pg_value(value: Any) -> Any:
  """A column value as PostgREST's JSON carried it: a uuid as text, a timestamptz as Postgres' to_json text, a date
  as 'YYYY-MM-DD', a numeric as a JSON number; jsonb and arrays recursively."""
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, datetime):
    return postgres_json_timestamptz(value)
  if isinstance(value, date):
    return value.isoformat()
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, dict):
    return {k: pg_value(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [pg_value(v) for v in value]
  return value


def pg_row(mapping: Any) -> dict[str, Any]:
  """A row (a RowMapping or dict, in its select's column order) as PostgREST's JSON object."""
  return {key: pg_value(value) for key, value in dict(mapping).items()}


def pg_error_message(e: DBAPIError) -> str:
  """The Postgres error's own message, as PostgREST's error.message carried it (no SQL text, no driver prefix)."""
  orig = e.orig
  message = getattr(orig, "message", None) or getattr(getattr(orig, "__cause__", None), "message", None)
  if isinstance(message, str):
    return message
  text_ = str(orig) if orig is not None else str(e)
  return text_.split("\n", 1)[0]


def pg_error_code(e: DBAPIError) -> str | None:
  """The SQLSTATE of a database error (PostgREST's error.code)."""
  orig = e.orig
  for candidate in (orig, getattr(orig, "__cause__", None)):
    code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
    if isinstance(code, str):
      return code
  return None


def pg_error_detail(e: BaseException) -> str | None:
  """The Postgres error's DETAIL (PostgREST's error.details), also of the driver error an RpcError was raised from."""
  if e.__cause__ is not None and not isinstance(e, DBAPIError):
    return pg_error_detail(e.__cause__)
  orig = e.orig if isinstance(e, DBAPIError) else None
  for candidate in (orig, getattr(orig, "__cause__", None)):
    detail = getattr(candidate, "detail", None)
    if isinstance(detail, str):
      return detail
  return None
