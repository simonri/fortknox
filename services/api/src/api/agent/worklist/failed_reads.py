"""How a worklist read that failed is answered, logged and noticed (from src/lib/worklist/categories.ts).

A read answers its empty value when it fails, never an error: a broken badge must not take down the page. The reads of one answer share
one session, so each runs in a savepoint."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.logger import create_logger
from api.reconciliation.db import plain_row

log = create_logger("worklist")

# A missing column or table: the minutes between a deploy and its migration.
_SCHEMA_GAP_CODES: Final = frozenset({"42703", "42P01"})

# The categories whose read failed while the caller watches, or None when nobody does.
_failed_counts: ContextVar[list[str] | None] = ContextVar("worklist_failed_counts", default=None)


def error_reason(error: BaseException) -> dict[str, str | None]:
  """{reason, code}: what failed, as the log lines say it."""
  described = database_error_fields(error) or {"message": str(error), "code": None}
  return {"reason": described["message"], "code": described["code"]}


def log_and_zero(category: str, company_id: UUID | str, error: BaseException) -> int:
  """logAndZero: 0 for a count that could not be read, with what failed in the log. A schema gap clears itself, so it is a warning and
  not reported as a failed count: that count is correctly zero until the schema exists."""
  fields = {"companyId": str(company_id), **error_reason(error)}
  if fields["code"] in _SCHEMA_GAP_CODES:
    log.warn(f"worklist count skipped, schema not migrated yet: {category}", fields)
    return 0
  log.error(f"worklist count failed: {category}", fields)
  failed = _failed_counts.get()
  if failed is not None and category not in failed:
    failed.append(category)
  return 0


@contextmanager
def watch_count_failures() -> Iterator[list[str]]:
  """watchCountFailures: the categories whose read failed inside the block, so a caller that says "Allt är klart" on a zero total can
  say instead that not everything could be read."""
  failed: list[str] = []
  token = _failed_counts.set(failed)
  try:
    yield failed
  finally:
    _failed_counts.reset(token)


async def read_or[T](session: AsyncSession, category: str, company_id: UUID | str, empty: T, read: Callable[[], Awaitable[T]]) -> T:
  """What `read` answers, or `empty` with the failure logged under `category`."""
  try:
    async with session.begin_nested():
      return await read()
  except Exception as error:
    log_and_zero(category, company_id, error)
    return empty


async def read_rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  """The rows as plain JSON values, a numeric as Decimal. Raises on a failed read."""
  return [plain_row(row) for row in (await session.execute(text(sql), params)).mappings()]


async def count_rows(session: AsyncSession, category: str, company_id: UUID | str, source: str, **params: Any) -> int:
  """How many rows `source` (the FROM and WHERE, the company bound as :c) has; 0 when it cannot be read."""

  async def read() -> int:
    return (await session.execute(text(f"SELECT count(*) FROM {source}"), {"c": str(company_id), **params})).scalar() or 0

  return await read_or(session, category, company_id, 0, read)
