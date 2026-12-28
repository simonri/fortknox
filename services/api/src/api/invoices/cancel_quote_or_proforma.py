"""Cancel (makulera) a quote or a proforma invoice: the document stays, with status 'cancelled' (port of
src/lib/invoices/cancel-quote-or-proforma.ts, ported early by invoicing.delta.01 for the invoice detail page). Neither
carries a verifikat, so nothing is reversed. A sales invoice never comes here: a draft is deleted
(drafts.delete_draft_invoice) and an issued one is credited.

The invoice.cancelled event is the audit trail: the event log records who cancelled which document and when, which a
direct row update from the browser never did.

One rule for every door: the dashboard route, v1 and the staged MCP tool (lib/operations/invoice-cancel.ts). A dry run
runs the same checks and stops before the write, so a staged cancel that could never commit is refused at staging.

A quote with live invoices converted from it (invoiced in parts or in full, crm#1196) is cancelled like any other:
those invoices are separate documents and stay as they are, and the cancelled quote can no longer be converted
(INVOICE_CONVERT_SOURCE_CANCELLED), so a part not yet invoiced is not invoiced from it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.events.bus import event_bus
from api.events.types import InvoiceCancelled, event
from api.invoices.rows import select_invoice_columns, select_one

_CANCELLABLE_DOCUMENT_TYPES = frozenset({"quote", "proforma"})

_CANCEL_SQL = """
  UPDATE invoices SET status = 'cancelled', updated_at = :now
   WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = :status
  RETURNING *
"""


@dataclass(slots=True)
class CancelQuoteOrProformaResult:
  """ok: cancelled now, or already cancelled (no second event); on a dry run `invoice` is the row as read, before any
  write. INVOICE_CANCEL_RACE: the status changed between the read and the write."""

  ok: bool
  invoice: dict[str, Any] | None = None
  already_cancelled: bool = False
  dry_run: bool = False
  code: Literal["INVOICE_NOT_FOUND", "INVOICE_CANCEL_NOT_QUOTE_OR_PROFORMA", "INVOICE_CANCEL_RACE", "DB_ERROR"] | None = None
  document_type: str | None = None
  cause: DBAPIError | None = None


async def cancel_quote_or_proforma(
  session: AsyncSession, *, company_id: Any, user_id: Any, invoice_id: str, dry_run: bool = False
) -> CancelQuoteOrProformaResult:
  company = str(company_id)
  try:
    async with session.begin_nested():
      current = await select_invoice_columns(session, invoice_id, company, "*")
  except DBAPIError as e:
    return CancelQuoteOrProformaResult(ok=False, code="DB_ERROR", cause=e)
  if current is None:
    return CancelQuoteOrProformaResult(ok=False, code="INVOICE_NOT_FOUND")

  document_type = current["document_type"] or "invoice"
  if document_type not in _CANCELLABLE_DOCUMENT_TYPES:
    return CancelQuoteOrProformaResult(ok=False, code="INVOICE_CANCEL_NOT_QUOTE_OR_PROFORMA", document_type=document_type)
  if current["status"] == "cancelled":
    return CancelQuoteOrProformaResult(ok=True, invoice=current, already_cancelled=True)
  if dry_run:
    return CancelQuoteOrProformaResult(ok=True, invoice=current, dry_run=True)

  # Compare-and-set on the status just read: a conversion or a second cancel landing in between makes this a 0-row
  # update, not an overwrite.
  try:
    async with session.begin_nested():
      updated = await select_one(session, _CANCEL_SQL, {"id": invoice_id, "c": company, "status": current["status"], "now": datetime.now(UTC)})
  except DBAPIError as e:
    return CancelQuoteOrProformaResult(ok=False, code="DB_ERROR", cause=e)
  if updated is None:
    return CancelQuoteOrProformaResult(ok=False, code="INVOICE_CANCEL_RACE")

  await event_bus.emit(event(InvoiceCancelled(invoice=updated, company_id=company, user_id=str(user_id))), session=session)
  return CancelQuoteOrProformaResult(ok=True, invoice=updated)
