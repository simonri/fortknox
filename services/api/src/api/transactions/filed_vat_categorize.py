"""The question before a bank row is booked by category into a momsperiod whose declaration is already filed (port of
src/lib/transactions/filed-vat-categorize.ts, ported early by banking.api.01).

A typed verifikat is asked by the confirm-before-posting guard (api.bookkeeping.voucher_warnings_guard). A category
booking has no typed lines to guard: the lines are built from the category when the row is booked. So the dashboard's
categorize door builds them first, with the booking's own dry run, and asks the VAT block's one check
(api.vat.voucher_filed_period_warning) about them: the same answer the staged proposal of this booking carries over MCP.

The cheap question comes first: the row's date against the filing record. Only a row dated in a filed period pays for the
dry run, and only a booking that moves a ruta of that period is asked about.

Inkorgen's "Bokför valda" books each underlag against its bank row through the same categorize core and asks the same
question per underlag (bulk_book_matched_inbox_items hands its own booking options in). A new samlingsverifikat is asked in
api.transactions.filed_vat_bulk_book.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.money import to_double
from api.transactions import categorize_core
from api.vat import service as vat
from api.vat import voucher_filed_period_warning


async def filed_period_categorize_warning(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  transaction_id: str,
  booking: Mapping[str, Any],
  *,
  log: Any,
  subject: str = "bank_row",
  **booking_options: Any,
) -> dict[str, Any] | None:
  """The warning the person has to confirm before the row is booked, or None: the row is not dated in a filed period, the
  booking would post nothing or be refused anyway (the booking itself then says why), or its lines move no ruta of the
  filed period. A check that cannot be made is None too, logged: it never stops a booking.

  `booking_options` are the booking's own keyword options of categorize_transaction (the dry run must build the lines the
  booking will post); `subject` is what the text speaks of."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT date FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": str(transaction_id), "c": company_id}
          )
        )
        .mappings()
        .one_or_none()
      )
      if row is None:
        return None
      date = pg_row(row)["date"]
      if date not in await vat.filed_vat_periods_of_dates(session, company_id, [date]):
        return None

      dry = await categorize_core.categorize_transaction(session, user_id, company_id, transaction_id, booking, **booking_options, dry_run=True, log=log)
      if not dry["ok"] or not dry["dryRun"] or not dry["preview"]["would_create_journal_entry"]:
        return None

      return await voucher_filed_period_warning.filed_period_voucher_warning(
        session,
        company_id,
        {
          "entry_date": date,
          "lines": [
            {
              "account_number": line["account_number"],
              "debit_amount": _amount(line.get("debit_amount")),
              "credit_amount": _amount(line.get("credit_amount")),
            }
            for line in dry["preview"]["lines"]
          ],
        },
        subject,
      )
  except Exception as err:
    log.warning("filed VAT period check failed before a category booking (continuing)", transactionId=str(transaction_id), error=str(err))
    return None


async def transactions_in_filed_vat_periods(session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[str], log: Any) -> set[str]:
  """The rows of a list that are dated in a filed momsperiod, in one read of their dates and one of the filing record: a
  door that books many rows asks filed_period_categorize_warning of these only. A read that fails is logged and names
  none: the question never stops a booking."""
  if not transaction_ids:
    return set()
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("SELECT id, date FROM transactions WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c"),
            {"ids": [str(i) for i in transaction_ids], "c": company_id},
          )
        )
        .mappings()
        .all()
      )
      dated = [pg_row(r) for r in rows]
      filed = await vat.filed_vat_periods_of_dates(session, company_id, [r["date"] for r in dated])
      return {str(r["id"]) for r in dated if r["date"] in filed}
  except Exception as err:
    log.warning("filed VAT period check failed before booking rows (continuing)", count=len(transaction_ids), error=str(err))
    return set()


def _amount(value: Any) -> Any:
  """`Number(x) || 0`, the amount kept as the Decimal the dry run built."""
  return value if value is not None and to_double(value) else 0
