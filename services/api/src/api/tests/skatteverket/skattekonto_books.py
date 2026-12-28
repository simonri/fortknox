"""A company's skattekonto rows and the verifikat beside them, on the migrated database."""

import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.skatteverket.skattekonto_booking import bokfor_skattekonto_transaction, bokfor_skattekonto_transactions_batch
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, scalar
from api.tests.skatteverket.doors import Doors
from sqlalchemy import event
from sqlalchemy import text as sql_text

type Amount = Decimal | int | str


class SkattekontoBooks:
  """The doors' company with an open 2026; another year opens with its first verifikat."""

  def __init__(self, doors: Doors, seeded: Seeded) -> None:
    self.doors = doors
    self.session = doors.session
    self.seeded = seeded
    self.vouchers = 0
    self.periods = {2026: seeded.fiscal_period_id}

  async def execute(self, sql: str, **params: Any) -> None:
    await self.session.execute(sql_text(sql), {"c": self.seeded.company_id, **params})

  async def settings(self, **values: Any) -> None:
    for column, value in values.items():
      await self.execute(f"UPDATE company_settings SET {column} = :v WHERE company_id = :c", v=value)

  async def become(self, entity_type: str) -> None:
    await self.execute("UPDATE companies SET entity_type = :e WHERE id = :c", e=entity_type)
    await self.settings(entity_type=entity_type)

  async def rule(self, pattern: str, account: str, label: str, *, priority: int = 5, **columns: Any) -> None:
    """A rule of the company's own."""
    values = {"pattern": pattern, "counter_account": account, "label": label, "priority": priority} | columns
    await self.doors.world.insert("skattekonto_rules", company_id=self.seeded.company_id, **values)

  async def saldo(self, amount: Amount, *, at: str = "2026-12-31") -> None:
    """The saldo Skatteverket answered on the day."""
    fetched = round(datetime.fromisoformat(f"{at}T04:00:00+00:00").timestamp() * 1000)
    snapshot = {"saldo": {"saldoSkatteverket": float(amount)}, "fetchedAt": fetched}
    await self.doors.world.put_extension_value(self.doors.company_id, "skattekonto_balance_snapshot", snapshot)

  @asynccontextmanager
  async def reads(self, table: str) -> AsyncIterator[list[str]]:
    """The SELECTs on the table sent while the block runs."""
    seen: list[str] = []
    connection = (await self.session.connection()).sync_connection

    def on_execute(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      if re.match(r"\s*(SELECT|WITH)\b", statement, re.IGNORECASE) and re.search(rf"\b{table}\b", statement):
        seen.append(statement)

    event.listen(connection, "before_cursor_execute", on_execute)
    try:
      yield seen
    finally:
      event.remove(connection, "before_cursor_execute", on_execute)

  async def period(self, day: date) -> UUID:
    if day.year not in self.periods:
      first, last = date(day.year, 1, 1), date(day.year, 12, 31)
      args = (self.session, self.seeded.user_id, self.seeded.company_id)
      self.periods[day.year] = await insert_fiscal_period(*args, period_start=first, period_end=last, name=str(day.year))
    return self.periods[day.year]

  async def row(self, belopp: Amount, text: str = "Intäktsränta", *, on: str = "2026-04-04", row_id: str | None = None, **columns: Any) -> str:
    row_id = row_id or str(uuid4())
    values = {"status": "booked", "transaktionsdatum": date.fromisoformat(on), "transaktionstext": text, "belopp_skatteverket": Decimal(belopp)} | columns
    return await self.doors.world.insert("skattekonto_transactions", id=UUID(row_id), company_id=self.seeded.company_id, dedup_key=row_id, **values)

  async def verifikat(
    self, *lines: tuple[str, Amount, Amount], on: str = "2026-04-04", number: int | None = None, voucher_series: str = "B", **header: Any
  ) -> str:
    """A posted verifikat of (account, debit, credit) lines, in a series of its own so the bookings draw their numbers undisturbed."""
    self.vouchers = number or self.vouchers + 1
    posted = [Line(*line) for line in lines]
    day = date.fromisoformat(on)
    return str(
      await insert_posted_journal_entry(
        self.session,
        self.seeded,
        voucher_number=self.vouchers,
        lines=posted,
        entry_date=day,
        voucher_series=voucher_series,
        fiscal_period_id=await self.period(day),
        **header,
      )
    )

  async def linked(self, row_id: str) -> str | None:
    return await scalar(self.session, "SELECT journal_entry_id::text FROM skattekonto_transactions WHERE id = CAST(:id AS uuid)", id=row_id)

  async def entry(self, entry_id: str) -> dict[str, Any]:
    """The verifikat with its lines as (account, debit, credit)."""
    head = await self._rows("SELECT * FROM journal_entries WHERE id = CAST(:id AS uuid)", entry_id)
    lines = await self._rows("SELECT * FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) ORDER BY sort_order", entry_id)
    return {**head[0], "lines": [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]}

  async def entry_count(self) -> int:
    return await scalar(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=self.seeded.company_id)

  async def _rows(self, sql: str, entry_id: str) -> Sequence[dict[str, Any]]:
    return [dict(row) for row in (await self.session.execute(sql_text(sql), {"id": entry_id})).mappings()]


async def open_books(doors: Doors) -> SkattekontoBooks:
  company_id, user_id = UUID(doors.company_id), UUID(doors.user_id)
  return SkattekontoBooks(doors, Seeded(user_id, company_id, await insert_fiscal_period(doors.session, user_id, company_id)))


async def book(books: SkattekontoBooks, *ids: str, **options: Any) -> list[dict[str, Any]]:
  result = await bokfor_skattekonto_transactions_batch(books.session, books.seeded.company_id, books.seeded.user_id, ids, **options)
  assert result["summary"]["total"] == len(ids)
  assert result["summary"]["succeeded"] == sum(row["ok"] for row in result["results"])
  return result["results"]


async def draft(books: SkattekontoBooks, row_id: str, **options: Any) -> dict[str, Any]:
  return await bokfor_skattekonto_transaction(books.session, books.seeded.company_id, books.seeded.user_id, row_id, **options)
