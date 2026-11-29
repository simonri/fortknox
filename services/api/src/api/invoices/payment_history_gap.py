"""src/lib/invoices/payment-history-gap.ts (invoicing.api.07): what the Betalningar row on a customer invoice says when
the header reads paid but the AR sub-ledger (`invoice_payments`) has no row.

The header state (status, paid_amount, paid_at) and the payment rows have different writers. Every settlement path in
Accounted writes the row fail-closed (invoice_payment_row.py), so a settled invoice with no row was settled somewhere
this ledger never saw:

- a provider migration imported the invoice already paid (status, paid_amount and paid_at from the source system and
  nothing else); the payment lives in the previous system's books;
- a "Markera som betald" from before the sub-ledger existed (#2019) left a posted invoice_paid / invoice_cash_payment
  voucher with no row.

"Inga registrerade betalningar ännu" under a paid header reads as "still unpaid" (#2213); the classifier turns the data
state into the one honest line the row can carry. No provenance column is needed: the state itself is the marker.
"""

from collections.abc import Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.invoices.backfill_invoice_payment_rows import PAYMENT_VOUCHER_SOURCE_TYPES

log = structlog.get_logger("invoices/payment-history-gap")


class PaymentVoucherRef(TypedDict):
  id: str
  entry_date: str
  voucher_series: str | None
  voucher_number: int | None


type PaymentHistoryGapKind = Literal["none", "unreadable", "vouchers_without_rows", "settled_before_accounted"]

_SETTLED_STATUSES = frozenset(("paid", "partially_paid"))


def classify_payment_history_gap(
  *, status: str, payment_rows: int | None, payment_vouchers: Sequence[PaymentVoucherRef] | None, paid_at: str | None = None
) -> dict[str, Any]:
  """{kind: 'none'} when rows exist (the list is the truth) or the invoice is not settled; {kind: 'unreadable'} when a
  lookup failed (None); {kind: 'vouchers_without_rows', vouchers} when it was settled here but the row is missing;
  {kind: 'settled_before_accounted', paid_at, full} when it was paid in the previous system."""
  if status not in _SETTLED_STATUSES:
    return {"kind": "none"}
  if payment_rows is None:
    return {"kind": "unreadable"}
  if payment_rows > 0:
    return {"kind": "none"}
  if payment_vouchers is None:
    return {"kind": "unreadable"}
  if len(payment_vouchers) > 0:
    return {"kind": "vouchers_without_rows", "vouchers": list(payment_vouchers)}
  return {"kind": "settled_before_accounted", "paid_at": paid_at, "full": status == "paid"}


async def fetch_invoice_payment_vouchers(session: AsyncSession, invoice_id: UUID | str, *, company_id: UUID | str) -> list[PaymentVoucherRef] | None:
  """Posted payment vouchers the invoice engine keyed on this invoice (source_id = the invoice, source_type
  invoice_paid / invoice_cash_payment), oldest first. None when the query failed: unknown must never read as "no
  voucher". The read runs in a savepoint so a failure leaves the caller's transaction usable."""
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
              SELECT CAST(id AS text) AS id, CAST(entry_date AS text) AS entry_date, voucher_series, voucher_number
              FROM journal_entries
              WHERE company_id = CAST(:c AS uuid) AND source_id = CAST(:s AS uuid) AND source_type = ANY(:types) AND status = 'posted'
              ORDER BY entry_date ASC
            """),
            {"c": str(company_id), "s": str(invoice_id), "types": list(PAYMENT_VOUCHER_SOURCE_TYPES)},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as error:
    # The row then reads "kunde inte hämtas" instead of a provenance; the failure itself must not stay invisible (ids
    # and codes only, no PII).
    log.warning("payment voucher lookup failed", invoiceId=str(invoice_id), code=pg_error_code(error), message=pg_error_message(error))
    return None
  return [PaymentVoucherRef(**row) for row in rows]  # type: ignore[typeddict-item]
