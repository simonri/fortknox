"""src/lib/invoices/clear-settled-invoice-suggestions.ts (ported early by invoicing.api.01): retire the match
SUGGESTIONS that point at an invoice which has just been fully settled.

potential_invoice_id / potential_supplier_invoice_id are written once, at bank import or by the retro-match handler,
and nothing revisited them: a pointer at a now fully paid invoice blocks a fresh suggestion. Call ONLY when the
invoice is fully settled. Best-effort and non-fatal by construction: every caller has already booked a payment
verifikat, so a failed cleanup must never fail the settle.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message

log = structlog.get_logger("invoices/clear-settled-invoice-suggestions")

type SettledInvoiceKind = Literal["invoice", "supplier_invoice", "rot_rut_payout_request"]

_HINT_COLUMN_BY_KIND: dict[str, str] = {
  "invoice": "potential_invoice_id",
  "supplier_invoice": "potential_supplier_invoice_id",
  "rot_rut_payout_request": "potential_rot_rut_payout_request_id",
}


async def clear_settled_invoice_suggestions(
  session: AsyncSession, company_id: Any, kind: str, invoice_id: Any, options: Mapping[str, Any] | None = None
) -> None:
  column = _HINT_COLUMN_BY_KIND[kind]
  except_id = (options or {}).get("exceptTransactionId")
  # company_id is defense in depth; never widen: only this invoice's own pointer, never the confirmed link columns.
  extra = " AND id <> CAST(:except AS uuid)" if except_id else ""
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"UPDATE transactions SET {column} = NULL WHERE company_id = CAST(:c AS uuid) AND {column} = CAST(:inv AS uuid){extra}"),
        {"c": str(company_id), "inv": str(invoice_id), "except": str(except_id) if except_id else None},
      )
  except DBAPIError as e:
    log.warning("failed to clear settled invoice suggestions", companyId=str(company_id), kind=kind, invoiceId=str(invoice_id), reason=pg_error_message(e))


async def clear_settled_batch_allocation_suggestions(
  session: AsyncSession, company_id: Any, allocations: Sequence[Mapping[str, Any]], transaction_id: str
) -> None:
  """src/lib/invoices/clear-settled-batch-allocations.ts clearSettledBatchAllocationSuggestions: match_batch_allocate
  nulls the suggestion pointer only on the source transaction, so every other transaction keeps a pointer at an
  invoice the samlingsbetalning just closed. Retire those for each allocation settled in full; partially paid ones
  stay matchable. Shared by the match-batch route and the MCP staged-operation executor. Best effort."""
  for alloc in allocations:
    if alloc.get("status") != "paid":
      continue
    if alloc.get("kind") == "customer_invoice" and alloc.get("invoice_id"):
      await clear_settled_invoice_suggestions(session, company_id, "invoice", alloc["invoice_id"], {"exceptTransactionId": transaction_id})
    elif alloc.get("kind") == "supplier_invoice" and alloc.get("supplier_invoice_id"):
      await clear_settled_invoice_suggestions(session, company_id, "supplier_invoice", alloc["supplier_invoice_id"], {"exceptTransactionId": transaction_id})
