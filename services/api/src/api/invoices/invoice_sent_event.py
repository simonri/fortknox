"""src/lib/invoices/invoice-sent-event.ts (ported early by invoicing.delta.03): `invoice.sent`, emitted the same way by
every door that issues an invoice (the dashboard and v1 sends, mark-sent, an approved agent send, Peppol and the recurring
run).

The event carries the invoice as the door holds it, at status 'sent', with the payment reference its PDF prints
(crm#1886): `payment_reference` and `payment_reference_type`, read through with_payment_reference, the projection the v1
and MCP invoice reads use. So a webhook receiver that delivers the invoice itself gets the reference with the event, and it
is the one GET /invoices/{id} answers."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.events.bus import event_bus
from api.events.types import InvoiceSent, event
from api.invoices.payment_reference_fields import with_payment_reference


async def emit_invoice_sent(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, invoice: Mapping[str, Any], settings: Mapping[str, Any], log: Any
) -> None:
  """emitInvoiceSent. `invoice` is the issued invoice with whatever the door has joined onto it; `settings` the company's
  settings row the door issued and rendered the invoice with."""
  payload: dict[str, Any] = {**invoice, "status": "sent"}
  try:
    async with session.begin_nested():
      [payload] = await with_payment_reference(session, company_id, [payload], company=settings)
  except PortStub:
    raise
  except Exception as error:
    # The invoice is issued either way, so the event still goes out, without the two fields: absent says "not read", where
    # None would say the invoice has no reference.
    log.warning("invoice.sent is emitted without payment_reference: it could not be read", error=repr(error))
  await event_bus.emit(event(InvoiceSent(invoice=payload, company_id=str(company_id), user_id=str(user_id))), session=session)
