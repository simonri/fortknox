"""Rows of the year-end's tables as the TS read them from PostgREST, with the amounts kept as Decimal."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import inspect

from api.bookkeeping.rows import pg_value


def column_values(row: Any, columns: Sequence[str] | None = None) -> dict[str, Any]:
  """The model row's columns (all of them by default), ids, dates and enums as text and amounts as Decimal."""

  def value(name: str) -> Any:
    held = getattr(row, name)
    return held if isinstance(held, Decimal) else pg_value(held)

  return {name: value(name) for name in columns or [column.key for column in inspect(row).mapper.column_attrs]}


def uuid_or_none(value: str) -> UUID | None:
  """An id from a caller, None when it is no uuid: no row has it."""
  try:
    return UUID(value)
  except ValueError:
    return None
