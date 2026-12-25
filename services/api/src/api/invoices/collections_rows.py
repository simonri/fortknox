"""Reads and writes of the collections library as Accounted's PostgREST answered them: mappings with the columns' names, a uuid,
a date and a timestamptz as text; amounts stay Decimal. Writes take the same shapes."""

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Table, insert, null, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from api.bookkeeping.rows import pg_error_message, pg_value
from api.models.base import Model

type Row = dict[str, Any]


def _wire(value: Any) -> Any:
  if isinstance(value, Decimal):
    return value
  return value.value if isinstance(value, StrEnum) else pg_value(value)


def wire_row(mapping: Any) -> Row:
  return {key: _wire(value) for key, value in dict(mapping).items()}


async def read_rows(session: AsyncSession, sql: str, **params: Any) -> list[Row]:
  return [wire_row(row) for row in (await session.execute(text(sql), params)).mappings().all()]


async def read_row(session: AsyncSession, sql: str, **params: Any) -> Row | None:
  rows = await read_rows(session, sql, **params)
  return rows[0] if rows else None


def table_of(model: type[Model]) -> Table:
  return cast(Table, model.__table__)


def _typed(table: Table, values: Mapping[str, Any]) -> dict[str, Any]:
  out: dict[str, Any] = {}
  for name, value in values.items():
    kind = table.c[name].type
    if isinstance(kind, JSONB):
      out[name] = null() if value is None else value
    elif isinstance(value, str) and (python_type := getattr(kind, "python_type", None)) in (datetime, date, UUID):
      out[name] = UUID(value) if python_type is UUID else cast(Any, python_type).fromisoformat(value)
    else:
      out[name] = value
  return out


async def insert_row(session: AsyncSession, model: type[Model], values: Mapping[str, Any]) -> Row:
  table = table_of(model)
  return wire_row((await session.execute(insert(table).values(_typed(table, values)).returning(table))).mappings().one())


async def insert_once(session: AsyncSession, model: type[Model], values: Mapping[str, Any], conflict: list[str]) -> bool:
  """`.upsert(row, {onConflict, ignoreDuplicates: true})`: whether the row was new."""
  table = table_of(model)
  statement = pg_insert(table).values(_typed(table, values)).on_conflict_do_nothing(index_elements=conflict).returning(table.c.id)
  return (await session.execute(statement)).first() is not None


async def update_rows(session: AsyncSession, model: type[Model], values: Mapping[str, Any], *where: ColumnElement[bool]) -> list[Row]:
  table = table_of(model)
  return [wire_row(r) for r in (await session.execute(update(table).values(_typed(table, values)).where(*where).returning(table))).mappings().all()]


def failure_text(error: Exception) -> str:
  """An error's own words for a log line or a stored code: never the SQL and the values a database error also carries."""
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
