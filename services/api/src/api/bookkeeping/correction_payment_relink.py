"""The payment rows of a corrected verifikat follow the correction, and so do the pointers of the records the verifikat
books (port of src/lib/core/bookkeeping/correction-payment-relink.ts, bookkeeping.api.16; ported early by
bookkeeping.delta.28).

correct_entry moves the bank rows and the underlag itself. Left on the reversed original, an invoice would read as paid
by a verifikat that no longer stands (PH 227), an inbox item as open to be booked a second time, and an utlägg could be
removed with no storno of the corrected verifikat.

The rows are re-pointed, not deleted: a correction rebooks the same affärshändelse, so the payment stands, and the
amount on the row is left as it is. No source type is skipped: a pointer names the original exactly when the original
is that record's verifikat, which its source type does not say (a privately paid supplier invoice is paid by the
verifikat of its utlägg, a migrated invoice is booked by an imported one).

Best-effort: a failure (a trigger's refusal, guard_cash_transaction_anchor's above all) is logged and returned, never
raised, because the correction is already posted and correction_of_id keeps it traceable.
"""

# ruff: noqa: TRY400 - log.error is the TS console.error, logged without a traceback

from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message

log = structlog.get_logger("bookkeeping.storno")

# (table, column) of each row that says which verifikat paid what.
PAYMENT_ROW_POINTERS: tuple[tuple[str, str], ...] = (
  ("invoice_payments", "journal_entry_id"),
  ("supplier_invoice_payments", "journal_entry_id"),
  ("supplier_invoices", "payment_journal_entry_id"),
)
# The records a verifikat books: each names it in a pointer of its own.
BOOKED_RECORD_POINTERS: tuple[tuple[str, str], ...] = (
  ("invoices", "journal_entry_id"),
  ("supplier_invoices", "registration_journal_entry_id"),
  ("invoice_inbox_items", "created_journal_entry_id"),
  ("expense_claims", "journal_entry_id"),
)


async def _move_entry_pointers(
  session: AsyncSession, company_id: UUID | str, from_entry_id: str, to_entry_id: str, pointers: tuple[tuple[str, str], ...], caller: str
) -> str | None:
  """Each pointer in turn, company-scoped; the first failure is returned, every failure logged."""
  first_error: str | None = None
  for table, column in pointers:
    try:
      async with session.begin_nested():
        await session.execute(
          text(f"UPDATE {table} SET {column} = CAST(:to AS uuid) WHERE company_id = :c AND {column} = CAST(:from_ AS uuid)"),
          {"to": to_entry_id, "c": str(company_id), "from_": from_entry_id},
        )
    except DBAPIError as e:
      message = pg_error_message(e)
      log.error(f"[storno] {caller}: failed to move {table}.{column} {from_entry_id} → {to_entry_id}:", error=message)
      if first_error is None:
        first_error = message
  return first_error


async def relink_payment_rows_to_entry(session: AsyncSession, company_id: UUID | str, from_entry_id: str, to_entry_id: str) -> str | None:
  return await _move_entry_pointers(session, company_id, from_entry_id, to_entry_id, PAYMENT_ROW_POINTERS, "relinkPaymentRowsToEntry")


async def relink_booked_records_to_entry(session: AsyncSession, company_id: UUID | str, from_entry_id: str, to_entry_id: str) -> str | None:
  return await _move_entry_pointers(session, company_id, from_entry_id, to_entry_id, BOOKED_RECORD_POINTERS, "relinkBookedRecordsToEntry")
