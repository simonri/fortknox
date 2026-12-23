"""Which invoices stood written off (konstaterad kundförlust) at the end of a date (port of
src/lib/core/bookkeeping/written-off-as-of.ts, bookkeeping.api.17; ported early by bookkeeping.delta.27), for the readers
that rebuild the kundreskontra as it stood on a past day: the AR ledger's as-of view and the kontantmetod cut-off.

A written-off invoice carries the status 'written_off' from the day of the decision, but on an earlier day it was an open
claim like any other. So those readers fetch 'written_off' too and leave out only the invoices this answers.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def invoices_written_off_as_of(session: AsyncSession, company_id: UUID | str, as_of_date: str) -> set[str]:
  """invoicesWrittenOffAsOf: the invoices with a live konstaterad decision dated on or before the day, unless its
  annulment (the storno of its voucher) is also dated on or before the day."""
  async with session.begin_nested():
    rows = await session.execute(
      text("""
        SELECT w.invoice_id FROM invoice_write_offs w
         WHERE w.company_id = CAST(:c AS uuid) AND w.kind = 'confirmed' AND w.entry_date <= CAST(CAST(:d AS text) AS date)
           AND NOT EXISTS (
             SELECT 1 FROM invoice_write_offs a
              WHERE a.company_id = w.company_id AND a.kind = 'annulled' AND a.reverses_id = w.id
                AND a.entry_date <= CAST(CAST(:d AS text) AS date)
           )
      """),
      {"c": str(company_id), "d": as_of_date},
    )
    return {str(row) for row in rows.scalars()}
