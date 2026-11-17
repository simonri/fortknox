"""Shared seams for bookkeeping.api.05's engine tests (cancelDraftEntry, the asset commits, the opening-balance
replacement, voucher atomicity, the rest of engine.test.ts).

Accounted's tests mocked the Supabase client and asserted the calls it saw. Here the engine runs against the real
database; where a TS test made a call fail or race, the Python test makes the same call fail through one of these:
`Emitted` records the event bus, `pg_failure` builds the DBAPIError a refused statement raises, and `Statements`
counts what reached the database (the TS's "never touches the database").
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import pytest
from api.events import bus
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Emitted:
  """The events emitted through api.events.bus.event_bus, as (type, payload) pairs."""

  events: list[tuple[str, Any]] = field(default_factory=list)

  def of(self, event_type: str) -> list[Any]:
    return [payload for kind, payload in self.events if kind == event_type]


def record_events(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  emitted = Emitted()

  async def emit(event: Any, *, session: AsyncSession | None = None) -> None:
    emitted.events.append((event.type, event.payload))

  monkeypatch.setattr(bus.event_bus, "emit", emit)
  return emitted


class _PgError(Exception):
  def __init__(self, message: str, sqlstate: str | None) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


def pg_failure(message: str, sqlstate: str | None = None) -> DBAPIError:
  """A refused statement as the driver raises it: its message and SQLSTATE."""
  return DBAPIError("statement", {}, _PgError(message, sqlstate))


@dataclass
class Statements:
  """Every statement the session executed while installed."""

  sql: list[str] = field(default_factory=list)


def count_statements(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> Statements:
  seen = Statements()
  execute = session.execute

  async def recording(statement: Any, *args: Any, **kwargs: Any) -> Any:
    seen.sql.append(str(statement))
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", recording)
  return seen


async def seeded(session: AsyncSession, *accounts: str) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, *accounts)
  return s


async def entry_row(session: AsyncSession, entry_id: UUID | str) -> dict[str, Any]:
  return dict(
    (
      await session.execute(
        text(
          "SELECT status, voucher_number, voucher_series, source_type, commit_method, committed_actor_type, committed_actor_label"
          + " FROM journal_entries WHERE id = :id"
        ),
        {"id": str(entry_id)},
      )
    )
    .mappings()
    .one()
  )
