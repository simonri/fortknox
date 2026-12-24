"""Rows for the session-sharing tests (banking.api.04): the TS suites queued one Supabase answer per `from(table)`; here
those answers are real bank_connections, cash_accounts and companies rows of the test user's companies, and a failed
lookup is a read of that table the database refuses."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

FUTURE = datetime.now(UTC) + timedelta(days=30)


class World:
  """Companies, connections and cash rows addressed by the TS's labels ('company-a', 'conn-a', ...)."""

  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session = session
    self.user = user
    self.ids: dict[str, str] = {}

  def id(self, label: str) -> str:
    if label not in self.ids:
      self.ids[label] = str(uuid4())
    return self.ids[label]

  def label(self, value: str) -> str:
    return next((k for k, v in self.ids.items() if v == value), value)

  async def company(self, label: str, name: str | None = None, *, owner: User | None = None, active: bool = False) -> str:
    """A company of the test user (or `owner`); `name` None leaves the label as the name, '' gives it no name."""
    company_id = await make_company(self.session, owner or self.user, name=label if name is None else name, active=active)
    self.ids[label] = str(company_id)
    return str(company_id)

  async def connection(
    self, label: str, company: str, *, status: str = "active", accounts: list[dict[str, Any]] | None = None, user: User | None = None, **columns: Any
  ) -> str:
    values: dict[str, Any] = {
      "id": self.id(label),
      "user_id": (user or self.user).id,
      "company_id": self.ids[company],
      "bank_name": "Testbanken",
      "status": status,
      "accounts_data": json.dumps(accounts or []),
      **columns,
    }
    cols = ", ".join(values)
    binds = ", ".join("CAST(:accounts_data AS jsonb)" if k == "accounts_data" else f":{k}" for k in values)
    await self.session.execute(text(f"INSERT INTO bank_connections ({cols}) VALUES ({binds})"), values)
    return values["id"]

  async def cash(self, company: str, iban: str, *, enabled: bool = True, ledger_account: str | None = None, connection: str | None = None) -> None:
    count = (await self.session.execute(text("SELECT count(*) FROM cash_accounts WHERE company_id = :c"), {"c": self.ids[company]})).scalar_one()
    await self.session.execute(
      text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled, is_primary, iban, bank_connection_id, external_uid)
              VALUES (:id, :c, :l, 'SEK', :s, :e, false, :iban, :b, :x)"""),
      {
        "id": uuid4(),
        "c": self.ids[company],
        "l": ledger_account or str(1940 + count),
        "s": "enable_banking" if connection else "manual",
        "e": enabled,
        "iban": iban,
        "b": self.ids[connection] if connection else None,
        "x": f"uid-{iban}" if connection else None,
      },
    )


def account(**over: Any) -> dict[str, Any]:
  return {"uid": "uid-1", "iban": "SE1122334455667788990011", "currency": "SEK", **over}


@contextmanager
def failing_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, table: str) -> Iterator[list[str]]:
  """Every statement that reads `table` is refused by the database (the TS's queued `{ data: null, error }`); yields
  the refused statements."""
  original = session.execute
  refused: list[str] = []

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    if f"FROM {table}" in sql:
      refused.append(sql)
      raise DBAPIError(sql, None, Exception("boom"))
    return await original(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  try:
    yield refused
  finally:
    monkeypatch.setattr(session, "execute", original)


def as_uuid(value: str) -> UUID:
  return UUID(value)
