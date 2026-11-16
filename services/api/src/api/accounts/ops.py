"""What the ledger services share: the operation context and outcome of lib/operations/types.ts, and the database
call shape the TS services branched on.

Accounted's services ran each Supabase call as a request that answered `{ data, error }` and never threw. Here a
statement runs in a savepoint (`attempt`), so a refused statement leaves the request's transaction usable, and the
driver's error comes back as a value the service inspects by SQLSTATE (`sqlstate`), as the TS read `error.code`.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Executable, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.invoices.service import OperationOutcome
from api.logging import Logger

__all__ = ["DbResult", "LedgerOperationContext", "OperationOutcome", "attempt", "failure", "sqlstate"]


@dataclass(frozen=True, slots=True)
class LedgerOperationContext:
  """lib/operations/types.ts OperationContext: who acts, for which company. `user_id` is None for the read paths
  that take no acting user (the registry list, the import-existing scan)."""

  session: AsyncSession
  company_id: UUID
  log: Logger
  user_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class DbResult:
  """A statement's `{ data, error }`: the rows (as mappings) or the driver's error."""

  rows: list[dict[str, Any]]
  error: DBAPIError | None = None

  @property
  def first(self) -> dict[str, Any] | None:
    return self.rows[0] if self.rows else None


def sqlstate(error: BaseException | None) -> str | None:
  """The Postgres error code of a driver error (the TS's `error.code`)."""
  if error is None:
    return None
  fields = database_error_fields(error)
  return fields["code"] if fields is not None else None


def db_message(error: BaseException) -> str:
  """The server's message of a driver error, without SQLAlchemy's wrapping (the TS's `error.message`)."""
  fields = database_error_fields(error)
  return fields["message"] if fields is not None else str(error)


async def attempt(session: AsyncSession, statement: str | Executable, params: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None) -> DbResult:
  """Run one statement in a savepoint and answer its rows, or the error it raised (the transaction survives)."""
  stmt = text(statement) if isinstance(statement, str) else statement
  try:
    async with session.begin_nested():
      result = await session.execute(stmt, params or {})
      rows = [dict(row) for row in result.mappings()] if result.returns_rows else []
  except DBAPIError as e:
    return DbResult(rows=[], error=e)
  return DbResult(rows=rows)


def failure(code: str, *, details: Any = None, message_sv: str | None = None, error: BaseException | None = None) -> OperationOutcome:
  """An operation's `{ ok: false, code, details?, messageSv?, error? }`."""
  return OperationOutcome(ok=False, code=code, details=details, message_sv=message_sv, error=error)
