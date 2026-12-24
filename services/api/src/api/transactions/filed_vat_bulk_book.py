"""The question before bank rows are booked into a new samlingsverifikat dated in a momsperiod whose declaration is
already filed (port of src/lib/transactions/filed-vat-bulk-book.ts, ported early by banking.delta.03).

A samlingsverifikat's lines are built from a template or typed in the dialog, and its date is the rows' own, so the
confirm-before-posting guard of a typed verifikat (api.bookkeeping.voucher_warnings_guard) never sees it. The
dashboard's door builds the lines first, with the booking's own dry run, and asks the VAT block's one check
(api.vat.voucher_filed_period_warning) about them.

The cheap question comes first: the rows' date against the filing record. Only rows dated in a filed period pay for the
dry run, and only a samlingsverifikat that moves a ruta of that period is asked about. A date the books are locked on
is not asked about either: the lock refuses the booking, and says so.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text

from api.bookkeeping.rows import pg_row
from api.cash_accounts.manage import CashAccountOperationContext as OperationContext
from api.money import to_double
from api.public_v1 import service as public_v1
from api.transactions import bulk_book
from api.vat import service as vat
from api.vat import voucher_filed_period_warning

_SELECT_DATES = text("SELECT date FROM transactions WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c")


async def filed_period_bulk_book_warning(ctx: OperationContext, body: Mapping[str, Any]) -> dict[str, Any] | None:
  """The warning the person has to confirm before the samlingsverifikat is booked, or None: the rows are linked to a
  verifikat already posted (which posts nothing), they are not dated in a filed period, the date is locked or the
  booking would be refused anyway (the booking itself then says why), or its lines move no ruta of the filed period. A
  check that cannot be made is None too, logged: it never stops a booking."""
  if body.get("existing_journal_entry_id"):
    return None
  try:
    async with ctx.session.begin_nested():
      return await _warning(ctx, body)
  except Exception as err:
    ctx.log.warning("filed VAT period check failed before a samlingsverifikat (continuing)", txCount=len(body["tx_ids"]), error=str(err))
    return None


async def _warning(ctx: OperationContext, body: Mapping[str, Any]) -> dict[str, Any] | None:
  session, company_id = ctx.session, ctx.company_id
  rows = (await session.execute(_SELECT_DATES, {"ids": [str(i) for i in body["tx_ids"]], "c": company_id})).mappings().all()
  dates = list(dict.fromkeys(pg_row(r)["date"] for r in rows))
  # A new samlingsverifikat has one date, the rows': several dates are the booking's own refusal.
  if len(dates) != 1:
    return None
  date = dates[0]

  if date not in await vat.filed_vat_periods_of_dates(session, company_id, [date]):
    return None
  # Filed and locked: the lock refuses the booking, and says so.
  if (await public_v1.check_period_lock(session, company_id, date))["locked"]:
    return None

  dry = await bulk_book.bulk_book_transactions(session, company_id, ctx.user_id, ctx.log, body, dry_run=True)
  if not dry.ok:
    # A refusal the booking repeats in its own words. A read that failed only here would let the booking through
    # unasked: that one is logged.
    if dry.code == "UNKNOWN_ERROR":
      ctx.log.warning(
        "filed VAT period check: the dry run of a samlingsverifikat failed (continuing)",
        txCount=len(body["tx_ids"]),
        error=str(dry.error) if dry.error is not None else "",
      )
    return None
  if not dry.dry_run:
    return None
  preview = dry.preview or {}
  lines = preview.get("lines")
  if preview.get("mode") != "create_new" or not isinstance(lines, list) or not lines:
    return None

  return await voucher_filed_period_warning.filed_period_voucher_warning(
    session,
    company_id,
    {
      "entry_date": date,
      "lines": [
        {
          "account_number": str(line["account_number"]),
          "debit_amount": _amount(line.get("debit_amount")),
          "credit_amount": _amount(line.get("credit_amount")),
        }
        for line in lines
      ],
    },
    "booking",
  )


def _amount(value: Any) -> Any:
  """`Number(x) || 0`, the amount kept as the Decimal the dry run built."""
  return value if value is not None and to_double(value) else 0
