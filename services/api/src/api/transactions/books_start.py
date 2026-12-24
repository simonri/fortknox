"""Where a company's books in Fortknox start, for the bank feed (port of src/lib/bank-sync/books-start.ts, ported early by
banking.api.11): the first import of a new connection asks the bank from here, not for the bank's whole extended history
(Swedbank serves 760 days right after the consent). A bank row dated before the books start has no verifikat to land in here:
the books for that time are an imported SIE file or another system.

The start is:
- the day after the company's last imported verifikat (an SIE import or a provider migration, both source_type 'import'),
  else the start of its first fiscal period;
- never later than its first own verifikat (anything but an import or an opening balance): bookkeeping lags, and a company
  that books here what the imported years left open shows the books reach back that far;
- never earlier than the first fiscal period, never later than today.

An imported verifikat dated after the day it was imported (an accrual or a plan booked ahead) says nothing about how far the
books reach, so it is passed over (and when none of the newest IMPORTED_VOUCHER_SCAN qualifies, the first fiscal period counts
instead: the earlier start). A company without a fiscal period (onboarding) has no start: nothing is clamped.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.dates import add_days_iso, today_iso_stockholm

IMPORTED_VOUCHER_SCAN = 50
"""Imported verifikat read, newest first, to find one not dated ahead of its import."""


def books_start_from(*, first_period_start: str | None, last_imported_date: str | None, first_own_entry_date: str | None, today: str) -> str | None:
  """booksStartFrom: the books' start from the facts, or None when the company has no fiscal period. Pure."""
  if not first_period_start:
    return None
  start = add_days_iso(last_imported_date, 1) if last_imported_date else first_period_start
  if first_own_entry_date:
    start = min(start, first_own_entry_date)
  return min(max(start, first_period_start), today)


def clamp_to_books_start(from_date: str, books_start: str | None, floor: str) -> str:
  """clampToBooksStart: the first import's from date, never earlier than the books' start, and never moved later than `floor`
  (today minus the bank's ordinary window): the clamp only ever cuts the extended history. Without a start, unchanged."""
  if not books_start:
    return from_date
  return max(from_date, min(books_start, floor))


async def resolve_books_start(session: AsyncSession, company_id: UUID | str, *, now: float, log: Any) -> str | None:
  """resolveBooksStart: read the facts and answer the company's books' start, or None when it has no fiscal period or a read
  fails: an unanswered read never narrows a first import (rows are never lost to a failed lookup), and is logged. `now` is
  epoch ms; `log` needs warn(message, meta)."""
  today = today_iso_stockholm(datetime.fromtimestamp(now / 1000, UTC))
  read = "fiscal_periods"
  try:
    async with session.begin_nested():
      first_period: date | None = (
        await session.execute(text("SELECT min(period_start) FROM fiscal_periods WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      ).scalar_one()
      if first_period is None:
        return None
      read = "imported_vouchers"
      imported = (
        await session.execute(
          text("""SELECT entry_date, created_at FROM journal_entries
                   WHERE company_id = CAST(:c AS uuid) AND source_type = 'import' AND status = 'posted' AND entry_date <= CAST(CAST(:today AS text) AS date)
                   ORDER BY entry_date DESC LIMIT :scan"""),
          {"c": str(company_id), "today": today, "scan": IMPORTED_VOUCHER_SCAN},
        )
      ).all()
      read = "own_vouchers"
      own: date | None = (
        await session.execute(
          text("""SELECT min(entry_date) FROM journal_entries
                   WHERE company_id = CAST(:c AS uuid) AND status IN ('posted', 'reversed') AND source_type NOT IN ('import', 'opening_balance')"""),
          {"c": str(company_id)},
        )
      ).scalar_one()
  except DBAPIError as error:
    log.warn("books start not read: the first import is not clamped", {"companyId": str(company_id), "read": read, "message": pg_error_message(error)})
    return None
  last_imported = next((e.entry_date for e in imported if e.created_at is None or e.entry_date.isoformat() <= today_iso_stockholm(e.created_at)), None)
  return books_start_from(
    first_period_start=first_period.isoformat(),
    last_imported_date=last_imported.isoformat() if last_imported else None,
    first_own_entry_date=own.isoformat() if own else None,
    today=today,
  )
