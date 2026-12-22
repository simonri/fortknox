"""A migrated company for the previous-system and migration-coverage tests: a completed SIE import, its verifikat and
the bank rows around the day the imported books end."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import fetch_row, insert_transaction, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy.ext.asyncio import AsyncSession


class MigratedWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period: UUID | None = None

  async def sie_import(self) -> None:
    await insert_row(
      self.session,
      "sie_imports",
      user_id=self.user.id,
      company_id=self.company,
      filename="export.se",
      file_hash="h" * 64,
      sie_type=4,
      status="completed",
      fiscal_year_start=date(2026, 1, 1),
      fiscal_year_end=date(2026, 12, 31),
    )

  async def entry(self, day: date, lines: Any = None, *, source_type: str = "import", status: str = "posted") -> UUID:
    self.period = self.period or await insert_period(self.session, self.company, self.user.id)
    # Triggers off: an imported verifikat carries the SIE batch identity, which these cases do not need to build.
    async with replica(self.session):
      entry_id, _ = await insert_entry(
        self.session,
        self.company,
        self.user.id,
        self.period,
        lines or [("1930", 100, 0), ("3001", 0, 100)],
        entry_date=day,
        source_type=source_type,
        status=status,
      )
    return entry_id

  async def tx(self, day: date, amount: str = "-100", *, company: UUID | None = None, **columns: Any) -> str:
    async with replica(self.session):
      return str(await insert_transaction(self.session, company or self.company, self.user.id, tx_date=day, amount=Decimal(amount), **columns))

  async def link(self, table: str, tx_id: str, **columns: Any) -> None:
    await insert_row(self.session, table, user_id=self.user.id, company_id=self.company, transaction_id=UUID(tx_id), **columns)

  async def ignored(self, *tx_ids: str) -> list[bool]:
    return [(await fetch_row(self.session, "transactions", UUID(i)))["is_ignored"] for i in tx_ids]
