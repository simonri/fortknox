"""The stored state an ingest scenario runs over: the counterpart of Accounted's tests/ingest-fake-db.ts.

A scenario is told the way it happens (ingest, book, ingest again), and the commit and its preview run against the very
same rows. The TS kept them in memory; here they are the company's real rows. Transactions take sequential ids, as the
fake gave them, so identical stored rows are consumed in the order they were stored.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Self
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account, insert_transaction, replica
from api.tests.banking.ingest_world import IngestWorld, install, make_mapping_result
from api.transactions.dedup_preview import IngestDedupPreviewRow, preview_ingest_dedup
from api.transactions.ingest import ingest_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SEQUENTIAL_IDS = (
  "CREATE SEQUENCE pg_temp.ingest_ids",
  """CREATE FUNCTION pg_temp.next_ingest_id() RETURNS trigger LANGUAGE plpgsql AS $$
     BEGIN
       NEW.id := ('00000000-0000-4000-8000-' || lpad(nextval('pg_temp.ingest_ids')::text, 12, '0'))::uuid;
       RETURN NEW;
     END $$""",
  "CREATE TRIGGER aaa_ingest_id BEFORE INSERT ON transactions FOR EACH ROW EXECUTE FUNCTION pg_temp.next_ingest_id()",
  # Seeded rows are written with session_replication_role = replica.
  "ALTER TABLE transactions ENABLE ALWAYS TRIGGER aaa_ingest_id",
)


class StoredWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user

  @classmethod
  async def create(cls, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Self:
    # No mapping rule books, no invoice or begäran matches, no rate is found.
    install(IngestWorld(session, company, user, mapping=make_mapping_result(confidence=0, requires_review=True)), monkeypatch)
    for statement in _SEQUENTIAL_IDS:
      await session.execute(text(statement))
    return cls(session, company, user)

  async def ingest(self, rows: list[dict[str, Any]], options: dict[str, Any] | None = None) -> dict[str, Any]:
    return dict(await ingest_transactions(self.session, self.company, self.user.id, rows, options))

  async def preview(self, rows: list[dict[str, Any]], options: dict[str, Any] | None = None) -> list[IngestDedupPreviewRow]:
    return await preview_ingest_dedup(self.session, self.company, rows, options)

  async def connection(self) -> str:
    return str(await insert_bank_connection(self.session, self.company, self.user.id))

  async def cash(self, ledger_account: str, iban: str) -> UUID:
    return await insert_cash_account(self.session, self.company, ledger_account=ledger_account, iban=iban)

  async def seed(self, *, day: str, amount: float, description: str, booked: bool = False, deposit_on: str | None = None, **columns: Any) -> None:
    """A row as an earlier import or a hand entry left it. `deposit_on` books it in a posted verifikat with that bank
    leg, which binding the row to a cash account checks."""
    if booked:
      columns["journal_entry_id"] = uuid4()
    if deposit_on:
      sek = Decimal(str(amount))
      columns["journal_entry_id"] = await posted_entry(self.session, self.company, self.user, [(deposit_on, sek, 0), ("2018", 0, sek)])
    async with replica(self.session):
      await insert_transaction(
        self.session,
        self.company,
        self.user.id,
        tx_date=date.fromisoformat(day),
        amount=Decimal(str(amount)),
        description=description,
        original_description=description,
        **columns,
      )

  async def book(self, *external_ids: str) -> None:
    """Rows booked into a verifikat, as categorising them does."""
    async with replica(self.session):
      await self.session.execute(
        text("UPDATE transactions SET journal_entry_id = gen_random_uuid() WHERE company_id = :c AND external_id = ANY(CAST(:ids AS text[]))"),
        {"c": self.company, "ids": list(external_ids)},
      )

  async def stored(self) -> list[dict[str, Any]]:
    """The stored transactions, in insertion order."""
    rows = await self.session.execute(text("SELECT * FROM transactions WHERE company_id = :c ORDER BY id"), {"c": self.company})
    return [{**r, "id": str(r["id"])} for r in rows.mappings()]

  async def external_ids(self) -> list[str | None]:
    return [row["external_id"] for row in await self.stored()]

  async def by_external_id(self, external_id: str) -> dict[str, Any]:
    return next(row for row in await self.stored() if row["external_id"] == external_id)

  async def snapshot(self) -> list[str]:
    """Every column of the tables an ingest writes."""
    rows = await self.session.execute(
      text(
        """SELECT to_jsonb(t)::text FROM transactions t WHERE company_id = :c
           UNION ALL SELECT to_jsonb(a)::text FROM cash_accounts a WHERE company_id = :c ORDER BY 1"""
      ),
      {"c": self.company},
    )
    return [r[0] for r in rows]
