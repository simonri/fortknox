"""src/lib/invoices/paid-events.ts and paid-at.ts (ported early by invoicing.api.01): the one door for the public
`invoice.paid` and `supplier_invoice.paid` events, whose contract is "the invoice is now fully paid".

Every settlement path calls it right after the write that moved the invoice, passing the status THAT write set. The
settling write is always guarded on a payable status, so only one write can move the invoice to 'paid' and the event
fires exactly once per transition, never for a partial payment. Best-effort: the payment has already committed, so an
emit failure is logged and returned as 'emit_failed', never raised.

The params keep the TS's camelCase keys ({newStatus, invoice, paymentAmount, paymentDate, userId, companyId}), as
the callers already ported against the stub pass them.
"""

from collections.abc import Mapping
from typing import Any, Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.events.types import InvoicePaid, SupplierInvoicePaid, event

log = structlog.get_logger("invoice-paid-events")

type PaidEventOutcome = Literal["emitted", "not_fully_paid", "emit_failed"]


def paid_at_from_date(payment_date: str) -> str:
  """paid-at.ts paidAtFromDate: the paid_at timestamp of a settlement on `payment_date`, UTC noon of that day."""
  return f"{payment_date}T12:00:00Z"


async def emit_invoice_paid_if_settled(session: AsyncSession, params: Mapping[str, Any]) -> PaidEventOutcome:
  if params["newStatus"] != "paid":
    return "not_fully_paid"
  invoice = params["invoice"]
  try:
    await event_bus.emit(
      event(
        InvoicePaid(
          invoice=invoice,
          payment_amount=params["paymentAmount"],
          payment_date=str(params["paymentDate"]),
          user_id=str(params["userId"]),
          company_id=str(params["companyId"]),
        )
      ),
      session=session,
    )
  except Exception as err:
    log.warning("invoice.paid emit failed", error=repr(err), companyId=str(params["companyId"]), invoiceId=str(invoice.get("id")))
    return "emit_failed"
  return "emitted"


async def emit_supplier_invoice_paid_if_settled(session: AsyncSession, params: Mapping[str, Any]) -> PaidEventOutcome:
  if params["newStatus"] != "paid":
    return "not_fully_paid"
  supplier_invoice = params["supplierInvoice"]
  try:
    await event_bus.emit(
      event(
        SupplierInvoicePaid(
          supplier_invoice=supplier_invoice,
          payment_amount=params["paymentAmount"],
          user_id=str(params["userId"]),
          company_id=str(params["companyId"]),
        )
      ),
      session=session,
    )
  except Exception as err:
    log.warning("supplier_invoice.paid emit failed", error=repr(err), companyId=str(params["companyId"]), supplierInvoiceId=str(supplier_invoice.get("id")))
    return "emit_failed"
  return "emitted"
