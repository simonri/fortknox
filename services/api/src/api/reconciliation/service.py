"""Reconciliation services. Stubs for the parts other modules need before reconciliation is ported (PLAN 4.10)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.reconciliation.attachments_store import insert_attachment_row as insert_attachment_row
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching as get_account_gl_lines_for_matching


async def match_batch_allocate(session: AsyncSession, transaction_id: UUID | str, allocations: list[dict[str, Any]], company_id: UUID | str) -> dict[str, Any]:
  """The `match_batch_allocate(p_transaction_id, p_allocations, p_company_id)` RPC (db_objects: reconciliation,
  python_service; SECURITY DEFINER, migration 20260929015251 for the series and description): book one bank
  transaction against N customer OR N supplier invoices as one verifikat, as the session's acting user.
  `allocations` items are {kind: 'customer_invoice', invoice_id, amount} or {kind: 'supplier_invoice',
  supplier_invoice_id, amount}. Returns {ok: True, journal_entry_id, voucher_series, voucher_number, ...} or {ok: False,
  code, ...}. The series is company_settings.default_voucher_series_per_source_type for invoice_paid /
  supplier_invoice_paid as resolve_default_series_for_source answers (A without a row, a key or a valid letter). One
  invoice is described like the single-invoice routes ("Utbetalning leverantörsfaktura <number>, <supplier>",
  "Inbetalning kundfaktura <displayed number>[, <customer>]"); two or more "Samlingsbetalning <date>" /
  "Samlingsinbetalning <date>"."""
  raise PortStub("function:match_batch_allocate")


RESIDUAL_KINDS: dict[str, dict[str, str]] = {
  "bank_fee": {"account": "6570", "label_sv": "Bankavgift", "label_en": "Bank fee", "direction": "out"},
  "interest_expense": {"account": "8410", "label_sv": "Räntekostnad", "label_en": "Interest expense", "direction": "out"},
  "interest_income": {"account": "8310", "label_sv": "Ränteintäkt", "label_en": "Interest income", "direction": "in"},
  "rounding": {"account": "3740", "label_sv": "Öresavrundning", "label_en": "Rounding", "direction": "any"},
}
"""src/lib/reconciliation/residual.ts RESIDUAL_KINDS: per residual kind of a bank match, its BAS account, Swedish and
English label and the direction it applies to. Owner-value stub (RULINGS 2026-11-15 ruling 1) for bookkeeping.api.07's
early port of supplier-payment-lines.ts (the 6570 bank fee), pinned by
tests/parity/bookkeeping/test_parity_api07.py (test_residual_kinds_match_ts); reconciliation replaces it with the
port."""
