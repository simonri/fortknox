"""The kundreskontra population in one read (port of src/lib/reports/ar-ledger-invoices.ts).

The AR ledger, its 1510/1513 reconciliation and the customer drill-down read the same invoices with their payment,
set-off and ROT/RUT payout facts attached; the rules that turn them into figures stay in reskontra_payments,
credit_note_settlement and skatteverket_share. What the population leaves out, and the order it comes in, are
get_ar_ledger_invoices' (settled credit notes, invoices written off by the as-of date and paid invoices provably settled
by it are not returned).
"""

from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.invoices.reskontra_reads import get_ar_ledger_invoices


async def fetch_ar_ledger_invoices(
  session: AsyncSession, company_id: UUID | str, *, as_of_date: str | None = None, customer_id: UUID | str | None = None
) -> list[dict[str, Any]]:
  """fetchArLedgerInvoices: the population live or as of a date; with `customer_id` one customer's invoices, each with its
  registration `voucher`. Raises on a failed read, keeping the SQLSTATE and the session usable: each caller decides what a
  failed read means for its report."""
  try:
    async with session.begin_nested():
      return await get_ar_ledger_invoices(session, company_id, as_of_date, customer_id)
  except DBAPIError as error:
    raise db_error(error, "get_ar_ledger_invoices failed") from error
