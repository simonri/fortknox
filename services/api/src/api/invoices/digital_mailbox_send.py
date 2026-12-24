"""An invoice sent to the customer's digital mailbox (src/lib/invoices/digital-mailbox-send.ts, invoicing.api.23).

Stubs (PLAN 4.10), needed by the invoice's digital mailbox routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def invoice_mailbox_options(session: AsyncSession, company_id: Any, invoice_id: str) -> list[dict[str, Any]] | None:
  """invoiceMailboxOptions: what each provider can do with the invoice; None when the company has no such invoice."""
  raise PortStub("src/lib/invoices/digital-mailbox-send.ts:invoiceMailboxOptions")


async def list_invoice_mailbox_dispatches(session: AsyncSession, company_id: Any, invoice_id: str) -> list[dict[str, Any]]:
  """listInvoiceMailboxDispatches: the invoice's sends to a mailbox."""
  raise PortStub("src/lib/invoices/digital-mailbox-send.ts:listInvoiceMailboxDispatches")


async def send_invoice_to_digital_mailbox(
  session: AsyncSession, company_id: Any, user_id: Any, invoice_id: str, provider: str, *, log: Any = None
) -> dict[str, Any]:
  """sendInvoiceToDigitalMailbox: `{ok: True, data: {dispatch_id, provider, provider_ref, recipient_kind, issued,
  journal_entry_id}}`, or `{ok: False, code, details?, messageSv?, messageEn?, remediation?, bookingError?}`."""
  raise PortStub("src/lib/invoices/digital-mailbox-send.ts:sendInvoiceToDigitalMailbox")
