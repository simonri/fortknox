"""Port of `public.total_amount(journal_entries)` (migration 20260811100000; db_objects platform, python_service).

Accounted's PostgREST computed column: the voucher total, i.e. the sum of the entry's debit lines (equal to the credit
side on every balanced entry), 0 for an entry with no lines yet. The verifikat list selected and sorted by it
(`.order('total_amount')`). With no PostgREST it is a correlated scalar subquery that the bookkeeping journal-entry
list query selects and orders by. It reads journal_entry_lines with the caller's own session, as the SECURITY
INVOKER function did.
"""

from typing import Any

from sqlalchemy import ColumnElement, Numeric, func, literal, select

from api.models.bookkeeping import JournalEntryLine


def journal_entry_total_amount(journal_entry_id: ColumnElement[Any]) -> ColumnElement[Any]:
  """`coalesce(sum(l.debit_amount), 0)` over the lines of the entry whose id is `journal_entry_id` (a column of the
  outer query, e.g. `JournalEntry.id`)."""
  return (
    select(func.coalesce(func.sum(JournalEntryLine.debit_amount), literal(0, Numeric())))
    .where(JournalEntryLine.journal_entry_id == journal_entry_id)
    .scalar_subquery()
  )
