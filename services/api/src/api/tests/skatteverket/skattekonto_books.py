"""A company's skattekonto rows and the verifikat beside them, on the migrated database."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, scalar
from api.tests.skatteverket.doors import Doors
from sqlalchemy import text as sql_text

type Amount = Decimal | int | str


class SkattekontoBooks:
  """The doors' company with an open 2026."""

  def __init__(self, doors: Doors, seeded: Seeded) -> None:
    self.doors = doors
    self.session = doors.session
    self.seeded = seeded
    self.vouchers = 0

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
        self.session, self.seeded, voucher_number=self.vouchers, lines=posted, entry_date=day, voucher_series=voucher_series, **header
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
