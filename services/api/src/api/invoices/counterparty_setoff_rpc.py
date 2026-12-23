"""The `book_counterparty_setoff(p_company_id, p_setoff_id, p_invoice_id, p_supplier_invoice_id, p_amount, p_setoff_date,
p_note, p_user_id, p_actor_type, p_actor_label, p_event_ids, p_event_mode)` RPC (db_objects: parties, python_service;
kvittning).

Stub (PLAN 4.10), needed by bookkeeping.delta.20 (api.bookkeeping.engine.commit_counterparty_setoff, its only caller);
invoicing.api.22 ports it with src/lib/invoices/counterparty-setoff/book.ts. The port posts its verifikat through
engine.commit_entry(function_commit=True), which stamps the actor of the scope and announces journal_entry.committed.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def book_counterparty_setoff(
  session: AsyncSession,
  company_id: UUID | str,
  setoff_id: UUID | str,
  invoice_id: UUID | str,
  supplier_invoice_id: UUID | str,
  amount: Any,
  setoff_date: str,
  note: str | None,
  user_id: UUID | str,
  *,
  business_events: Any = None,
) -> dict[str, Any]:
  """The set-off verifikat (Dr 244x / Cr 151x, source_id the set-off's id), both invoices' remaining amounts, a payment
  row on each side and the counterparty_setoffs row, atomically: {"ok": True, "journal_entry_id", ...}, or its refusal
  {"ok": False, "code", ...}. `amount` is in SEK; `business_events` is a SqlBusinessEventLink."""
  raise PortStub("function:book_counterparty_setoff")
