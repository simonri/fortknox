"""Which archived PDF of a customer invoice is the one the customer was emailed, and how it is read whoever asks (port of
src/lib/core/documents/delivered-invoice-document.ts, whole; ported early by bookkeeping.delta.28). In the kernel because
the underlag anchoring (customer_invoice_underlag) needs it as well as the deferred Bokför step."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices import delivery_summaries
from api.parties.rpc import RpcError


def latest_sent_delivery_document_id(deliveries: Sequence[Mapping[str, Any]]) -> str | None:
  """latestSentDeliveryDocumentId: the archived file of the newest delivery, by `sent_at`, that completed as sent and
  kept one. A later manual mark does not hide it (a mark keeps no file). Reads `sent_at`, not list order."""
  newest: tuple[str, datetime] | None = None
  for delivery in deliveries:
    if delivery["status"] != "sent" or not delivery["document_attachment_id"] or not delivery["sent_at"]:
      continue
    sent_at = datetime.fromisoformat(delivery["sent_at"])
    if newest is None or sent_at > newest[1]:
      newest = (str(delivery["document_attachment_id"]), sent_at)
  return newest[0] if newest is not None else None


@dataclass(frozen=True, slots=True)
class DeliveredInvoiceDocument:
  document_id: str | None = None
  # The last reader's refusal; None when the history was read.
  error: RpcError | None = None
  # The session reader's refusal, when the service reader was asked and refused too.
  session_error: RpcError | None = None


async def delivered_invoice_document(session: AsyncSession, company_id: UUID | str, invoice_id: str, user_id: UUID | str) -> DeliveredInvoiceDocument:
  """deliveredInvoiceDocument: the PDF the customer was emailed, read through the masked delivery history, never
  invoice_deliveries itself (that row holds the mail's exact payload). The session's reader serves every member of the
  active company. On the service role (no session user, or an API key or MCP actor whose company is not its owner's
  active one) it refuses with 42501, so the history is read through its sibling, which names the acting member and checks
  that membership itself; a signed-in session's refusal there stands."""
  try:
    return DeliveredInvoiceDocument(latest_sent_delivery_document_id(await delivery_summaries.list_invoice_delivery_summaries(session, company_id, invoice_id)))
  except RpcError as e:
    if e.code != "42501":
      return DeliveredInvoiceDocument(error=e)
    session_error = e
  try:
    rows = await delivery_summaries.list_invoice_delivery_summaries_for_service(session, company_id, user_id, invoice_id)
  except RpcError as e:
    return DeliveredInvoiceDocument(error=e, session_error=session_error)
  return DeliveredInvoiceDocument(latest_sent_delivery_document_id(rows))
