"""src/lib/invoices/active-credit-note.ts (ported early by invoicing.delta.03)."""

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.invoice_document_refusal import has_active_credit_note


async def invoice_has_active_credit_note(session: AsyncSession, company_id: Any, invoice_id: Any) -> bool:
  """Whether an active credit note stands against this invoice, read here so a door cannot forget an embed. What counts
  as active is has_active_credit_note's. Raises on a failed read: an unread credit note is not an absent one."""
  async with session.begin_nested():
    rows = await session.execute(
      text("SELECT status::text AS status, creation_complete FROM invoices WHERE company_id = CAST(:c AS uuid) AND credited_invoice_id = CAST(:i AS uuid)"),
      {"c": str(company_id), "i": str(invoice_id)},
    )
  return has_active_credit_note({"credit_notes": [dict(row) for row in rows.mappings()]})
