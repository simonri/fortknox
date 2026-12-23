"""Row helpers for the reconciliation ports: plain SQL in place of the TS's PostgREST builder calls.

Rows come back as dicts shaped like PostgREST's JSON (a uuid as text, a date as 'YYYY-MM-DD', a timestamptz as
Postgres' to_json text) except that a numeric stays a Decimal (money is never a float in Fortknox). A read the TS ran
with an error it swallowed (`const { data } = await ...` with the error ignored) runs in a savepoint through
`guarded`, so a failing statement answers its fallback and the request's transaction goes on.
"""

from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.events.pg_timestamptz import postgres_json_timestamptz

# The writer predicate of the module's INSERT and UPDATE policies (an owner, admin or member of the company); a session
# without a user is the service role, which RLS did not filter (PLAN 4.2 permission checks, as attachments_store).
WRITER_COMPANIES = """
  SELECT cm.company_id FROM company_members cm
   WHERE cm.user_id = app.current_user_id() AND cm.role = ANY (ARRAY['owner', 'admin', 'member'])
"""


def plain_value(value: Any) -> Any:
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, datetime):
    return postgres_json_timestamptz(value)
  if isinstance(value, date):
    return value.isoformat()
  if isinstance(value, dict):
    return {k: plain_value(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [plain_value(v) for v in value]
  return value


def plain_row(mapping: Mapping[str, Any]) -> dict[str, Any]:
  return {key: plain_value(value) for key, value in dict(mapping).items()}


async def rows(session: AsyncSession, sql: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  result = await session.execute(text(sql), dict(params or {}))
  return [plain_row(row._mapping) for row in result]


async def one(session: AsyncSession, sql: str, params: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
  """`.maybeSingle()` / `.single()` read: the first row, or None."""
  found = await rows(session, sql, params)
  return found[0] if found else None


async def execute(session: AsyncSession, sql: str, params: Mapping[str, Any] | None = None) -> None:
  await session.execute(text(sql), dict(params or {}))


async def guarded[T](session: AsyncSession, run: Callable[[], Awaitable[T]], fallback: T) -> T:
  """Run `run` in a savepoint; a database error rolls the savepoint back and answers `fallback`."""
  try:
    async with session.begin_nested():
      return await run()
  except DBAPIError:
    return fallback


async def attempt[T](session: AsyncSession, run: Callable[[], Awaitable[T]]) -> tuple[T | None, DBAPIError | None]:
  """`const { data, error } = await ...`: the result, or the database error (the savepoint rolled back)."""
  try:
    async with session.begin_nested():
      return await run(), None
  except DBAPIError as err:
    return None, err


def num(value: Any) -> Decimal:
  """`Number(value) || 0` on a numeric column: None (and a non-number) is 0."""
  if value is None or isinstance(value, bool):
    return Decimal(0)
  if isinstance(value, Decimal):
    return value
  if isinstance(value, int):
    return Decimal(value)
  if isinstance(value, float):
    return Decimal(repr(value)) if value == value and value not in (float("inf"), float("-inf")) else Decimal(0)
  try:
    parsed = Decimal(str(value).strip())
  except ArithmeticError:
    return Decimal(0)
  return parsed if parsed.is_finite() else Decimal(0)
