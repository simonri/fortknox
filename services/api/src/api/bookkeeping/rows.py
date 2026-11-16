"""Rows as Accounted's PostgREST JSON carried them, for the bookkeeping routes that answer table rows as they are."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.events.pg_timestamptz import postgres_json_timestamptz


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
