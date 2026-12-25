"""Bank payments the bank did not carry out (port of src/lib/payments/orders/failed-payments.ts): rejected (it refused the payment,
often days after the signing) or failed (it refused the instruction, or the payment failed there). Both are final; nothing at the
bank pays them any more.

Open Payments has no payment webhooks. A final status arrives by polling: while a person watches the signing or later in the status
sync, when nobody is looking. Two surfaces tell the company, so a missed supplier payment is not first found when the supplier
chases it (accounted#143): the Att göra row "Betalningen till {mottagare} gick inte igenom", derived here on every read, and the mail
to the people behind the payment (order_outcome_notify), once.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES
from api.transactions.payments.order_status import PaymentOrderStatus

FAILED_PAYMENT_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = ("rejected", "failed")

_SCAN_CAP = 100
"""How many failed orders one read considers, newest first: a company with more failed payments of unpaid invoices than this has a
problem the first rows already show."""


def _created_ms(created_at: datetime) -> int:
  """`Date.parse(created_at)`: whole milliseconds, so two orders within one are no newer than each other."""
  return int(created_at.timestamp() * 1000)


async def list_invoices_after_failed_payment(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """listInvoicesAfterFailedPayment: the supplier invoices whose newest bank payment the bank rejected or that failed, and that still
  need paying (the worklist's payment_failed), most pressing due date first, each lib/worklist/types.ts's PaymentFailedDue.

  An invoice counts while its newest payment order (by created_at) ended rejected or failed and the invoice is still payable
  (PAYABLE_SUPPLIER_INVOICE_STATUSES, the betalfil's own rule). It leaves when a person makes a new payment of it (any newer order, a
  cancelled one too: a person acted), or when the invoice is paid, credited or settled any other way. Supplier invoices only: a
  skattekonto payment that did not go through is back in "Betala in till Skatteverket" already, and a salary payment is made again
  from its run; their people get the mail.

  A failed read raises, and leaves the session usable; the worklist soft-fails it."""
  async with session.begin_nested():
    failed_rows = (
      (
        await session.execute(
          text("""
            SELECT id, supplier_invoice_id, status, amount, currency, payee_name, provider_error_code, provider_status_at, created_at
              FROM payment_orders
             WHERE company_id = :c AND purpose = 'supplier_invoice' AND status = ANY(CAST(:statuses AS text[])) AND supplier_invoice_id IS NOT NULL
             ORDER BY created_at DESC LIMIT :cap
          """),
          {"c": company_id, "statuses": list(FAILED_PAYMENT_ORDER_STATUSES), "cap": _SCAN_CAP},
        )
      )
      .mappings()
      .all()
    )
    # The newest failed order of each invoice; older ones are history.
    latest_failed: dict[UUID, Any] = {}
    for row in failed_rows:
      latest_failed.setdefault(row["supplier_invoice_id"], row)
    if not latest_failed:
      return []
    ids = {"c": company_id, "ids": list(latest_failed)}
    orders = (
      await session.execute(text("SELECT supplier_invoice_id, created_at FROM payment_orders WHERE company_id = :c AND supplier_invoice_id = ANY(:ids)"), ids)
    ).all()
    invoices = (
      (
        await session.execute(
          text("SELECT id, status, supplier_invoice_number, arrival_number, due_date FROM supplier_invoices WHERE company_id = :c AND id = ANY(:ids)"), ids
        )
      )
      .mappings()
      .all()
    )

  newest_created: dict[UUID, int] = {}
  for invoice_id, created_at in orders:
    newest_created[invoice_id] = max(newest_created.get(invoice_id, 0), _created_ms(created_at))
  due: list[dict[str, Any]] = []
  for invoice in invoices:
    failed = latest_failed[invoice["id"]]
    # A newer order of the invoice is a new attempt, whatever became of it.
    if invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES or newest_created.get(invoice["id"], 0) > _created_ms(failed["created_at"]):
      continue
    due.append(
      pg_row(
        {
          "payment_order_id": failed["id"],
          "supplier_invoice_id": invoice["id"],
          "payee_name": failed["payee_name"],
          "supplier_invoice_number": invoice["supplier_invoice_number"],
          "arrival_number": invoice["arrival_number"],
          "due_date": invoice["due_date"],
          "amount": failed["amount"],
          "currency": failed["currency"],
          "status": failed["status"],
          "reason_code": failed["provider_error_code"],
          "ended_at": failed["provider_status_at"],
        }
      )
    )
  return sorted(due, key=lambda row: (row["due_date"] or "9999", row["payment_order_id"]))
