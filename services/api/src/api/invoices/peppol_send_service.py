"""src/lib/invoices/peppol-send-service.ts (partly ported early by invoicing.api.01): sending a customer invoice over
Peppol, and the reads around it. One implementation behind the dashboard routes and the v1/MCP operations, so every
door applies the same gates in the same order.
"""

from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.peppol_access import get_peppol_access_summary
from api.invoices.peppol_delivery import list_peppol_deliveries_for_invoice
from api.invoices.peppol_transport import get_peppol_transport_availability
from api.invoices.rows import select_invoice_columns
from api.invoices.service import OperationOutcome


async def list_invoice_peppol_deliveries(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> OperationOutcome:
  """listInvoicePeppolDeliveries: {deliveries, transport, access}, or INVOICE_NOT_FOUND / INTERNAL_ERROR."""
  try:
    async with session.begin_nested():
      invoice = await select_invoice_columns(session, invoice_id, company_id, "i.id")
  except DBAPIError:
    invoice = None
  if invoice is None:
    return OperationOutcome(ok=False, code="INVOICE_NOT_FOUND")

  try:
    deliveries = await list_peppol_deliveries_for_invoice(session, company_id, invoice_id)
    access = await get_peppol_access_summary(session, company_id)
  except Exception as e:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=e)
  return OperationOutcome(ok=True, data={"deliveries": deliveries, "transport": get_peppol_transport_availability(), "access": access})
