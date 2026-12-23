"""src/lib/invoices/invoice-payable.ts (ported early by invoicing.delta.03)."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.invoices import active_credit_note
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES
from api.invoices.payment_date import future_payment_date_refusal


async def invoice_payable_refusal(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], payment_date: str) -> dict[str, Any] | None:
  """Whether a payment may be recorded on this customer document on this date, the one answer of every door ({code,
  details?}, or None when it may). settle_invoice_payment asks first, so no door can skip it; a door with a dry run or a
  staging step asks too, and so does one that runs a guard of its own in front of the booking.

  - a kreditfaktura is paid back, not paid (each door has its refund path);
  - a quote is an offer, not a claim: convert it first;
  - a följesedel has no payment lifecycle: it carries no amount owed;
  - only a sent, overdue or part-paid document is open. A proforma stays payable: a prepayment record with no verifikat;
  - a payment is dated the day the money moved (payment_date);
  - an active credit note, a draft included, takes the invoice out of payment."""
  if is_credit_note_document(invoice):
    return {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "credit_note"}}
  if invoice.get("document_type") == "quote":
    return {"code": "INVOICE_QUOTE_NOT_PAYABLE"}
  if invoice.get("document_type") == "delivery_note":
    return {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "delivery_note"}}
  if invoice.get("status") not in MATCHABLE_INVOICE_STATUSES:
    return {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"currentStatus": invoice.get("status")}}
  future_date = future_payment_date_refusal(payment_date)
  if future_date:
    return future_date
  if await active_credit_note.invoice_has_active_credit_note(session, company_id, invoice["id"]):
    return {"code": "INVOICE_PAID_NOT_PAYABLE", "details": {"reason": "active_credit_note"}}
  return None
