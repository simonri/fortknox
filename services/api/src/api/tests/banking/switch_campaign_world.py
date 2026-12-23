"""Rows and stand-ins the switch campaign's suites share: companies by the TS's names ('co-1') and their bank_connections."""

from typing import Any
from uuid import UUID

from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.test_open_banking_sync import uid
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class Log:
  """The structlog logger the cron and the mails are given."""

  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []
    self.warnings: list[tuple[str, dict[str, Any]]] = []

  def error(self, message: str, /, **fields: Any) -> None:
    self.errors.append((message, fields))

  def warning(self, message: str, /, **fields: Any) -> None:
    self.warnings.append((message, fields))

  def info(self, *_: Any, **__: Any) -> None: ...


def eb(name: str, bank: str | None, **overrides: Any) -> dict[str, Any]:
  return {"id": uid(name), "company_id": uid("co-1"), "bank_name": bank, "aggregator": "enable_banking", "status": "active", "superseded_by": None, **overrides}


def op(name: str, bank: str | None, **overrides: Any) -> dict[str, Any]:
  return eb(name, bank, **{"aggregator": "open_payments", **overrides})


async def insert_companies(session: AsyncSession, user: User, *names: str, team_id: UUID | None = None) -> None:
  async with replica(session):
    for name in names:
      await session.execute(
        text("INSERT INTO companies (id, name, entity_type, created_by, team_id) VALUES (:id, :n, 'aktiebolag', :u, :t)"),
        {"id": uid(name), "n": name, "u": user.id, "t": team_id},
      )


async def insert_connections(session: AsyncSession, user: User, *rows: dict[str, Any]) -> None:
  async with replica(session):
    for row in rows:
      await session.execute(
        text("""
          INSERT INTO bank_connections (id, company_id, user_id, provider, bank_name, status, aggregator, bic, session_id, superseded_by)
          VALUES (CAST(:id AS uuid), CAST(:company_id AS uuid), :u, :aggregator, :bank_name, :status, :aggregator,
                  CASE WHEN :aggregator = 'open_payments' THEN 'SWEDSESS' END, :id, CAST(:superseded_by AS uuid))
        """),
        {**row, "u": user.id},
      )
