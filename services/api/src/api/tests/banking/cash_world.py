"""Real-row stand-ins for the queued cash_accounts / bank_connections results of Accounted's cash-accounts service
tests (service.test.ts, orphaned-ledgers.test.ts). The TS named rows and connections with labels ('ca-live',
'conn-old'); a World inserts each as a real row with a fresh uuid and maps labels both ways, so the cases keep
their labels in the assertions. A connection the TS left out of its status answer is a 'pending' row (neither
active nor revoked)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

IBAN = "SE4550000000058398257466"


class World:
  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
    self.session = session
    self.company_id = company_id
    self.user_id = user_id
    self.ids: dict[str, str] = {}
    self.labels: dict[str, str] = {}
    self._uid = 0

  def id(self, label: str) -> str:
    """The uuid behind a label, minted on first use (a label the case never inserts is an unknown id)."""
    if label not in self.ids:
      value = str(uuid4())
      self.ids[label] = value
      self.labels[value] = label
    return self.ids[label]

  def label(self, value: Any) -> Any:
    return self.labels.get(str(value), value) if value is not None else None

  async def connections(self, statuses: dict[str, str]) -> None:
    """bank_connections rows: label -> status."""
    for label, status in statuses.items():
      await self._connection(label, status)

  async def _connection(self, label: str, status: str) -> str:
    connection_id = self.id(label)
    await self.session.execute(
      text("""
        INSERT INTO bank_connections (id, user_id, company_id, bank_name, status) VALUES (:id, :u, :c, 'Testbanken', :s)
        ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status
      """),
      {"id": connection_id, "u": self.user_id, "c": self.company_id, "s": status},
    )
    return connection_id

  async def rows(self, *specs: dict[str, Any]) -> None:
    """cash_accounts rows; `id` and `bank_connection_id` are labels. A connection not inserted yet is 'pending'."""
    for spec in specs:
      await self.row(**spec)

  async def row(self, **spec: Any) -> str:
    values = dict(spec)
    label = values.pop("id", None) or f"ca-{len(self.ids)}"
    connection = values.pop("bank_connection_id", None)
    connection_id = None
    if connection is not None:
      exists = (
        connection in self.ids and (await self.session.execute(text("SELECT 1 FROM bank_connections WHERE id = :id"), {"id": self.ids[connection]})).scalar()
      )
      connection_id = self.ids[connection] if exists else await self._connection(connection, "pending")
    self._uid += 1
    row: dict[str, Any] = {
      "id": self.id(label),
      "company_id": self.company_id,
      "ledger_account": values.pop("ledger_account"),
      "currency": values.pop("currency", "SEK"),
      "bank_connection_id": connection_id,
      "external_uid": values.pop("external_uid", f"uid-{self._uid}"),
      "source": "enable_banking" if connection_id else "manual",
      "enabled": values.pop("enabled", True),
      "is_primary": values.pop("is_primary", False),
      **values,
    }
    cols = ", ".join(row)
    params = ", ".join(f"CAST(CAST(:{k} AS text) AS timestamptz)" if k == "created_at" else f":{k}" for k in row)
    await self.session.execute(text(f"INSERT INTO cash_accounts ({cols}) VALUES ({params})"), row)
    return row["id"]

  async def chart(self, numbers: list[str]) -> None:
    """chart_of_accounts rows (19xx bank accounts)."""
    for number in numbers:
      await self.session.execute(
        text("""
          INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
                                         plan_type, is_active, is_system_account)
          VALUES (:u, :c, :n, :name, 1, '19', 'asset', 'debit', 'full_bas', true, false)
          ON CONFLICT (company_id, account_number) DO NOTHING
        """),
        {"u": self.user_id, "c": self.company_id, "n": number, "name": f"Bank {number}"},
      )


@asynccontextmanager
async def hidden(session: AsyncSession, table: str) -> AsyncIterator[None]:
  """The TS's queued `{ error }` on a read: the table is unreadable (renamed inside the test's transaction) while the
  block runs, then restored."""
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_hidden"))
  try:
    yield
  finally:
    try:
      async with session.begin_nested():
        await session.execute(text(f"ALTER TABLE {table}_hidden RENAME TO {table}"))
    except DBAPIError:
      pass  # an aborted transaction: the test's rollback restores the name


@asynccontextmanager
async def statements(session: AsyncSession) -> AsyncIterator[list[str]]:
  """Every SQL statement the session sends while the block runs (the TS's `calls` / `findCalls` assertions)."""
  seen: list[str] = []
  engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.get_bind().sync_engine  # type: ignore[union-attr]

  def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    seen.append(statement)

  event.listen(engine, "before_cursor_execute", record)
  try:
    yield seen
  finally:
    event.remove(engine, "before_cursor_execute", record)
