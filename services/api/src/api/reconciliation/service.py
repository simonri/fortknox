"""Reconciliation's service surface for other modules: the ported functions they call, re-exported from their modules
(attachments_store, gl_lines, residual_kinds, skattekonto_latest for the skatteverket sync and the notices), and the
stub of the one RPC another module still waits on (PLAN 4.10).
The account-keyed reads (listReconciliationAccounts, getAccountStatus) are api.reconciliation.accounts."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.reconciliation.attachments_store import insert_attachment_row as insert_attachment_row
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching as get_account_gl_lines_for_matching
from api.reconciliation.residual_kinds import RESIDUAL_KINDS as RESIDUAL_KINDS
from api.reconciliation.skattekonto_latest import DEFAULT_SKATTEKONTO_TOLERANCE_SEK as DEFAULT_SKATTEKONTO_TOLERANCE_SEK
from api.reconciliation.skattekonto_latest import SKATTEKONTO_DRIFT_TOLERANCE_KEY as SKATTEKONTO_DRIFT_TOLERANCE_KEY
from api.reconciliation.skattekonto_latest import SKATTEKONTO_EXTENSION_ID as SKATTEKONTO_EXTENSION_ID
from api.reconciliation.skattekonto_latest import SKATTEKONTO_RECONCILIATION_LATEST_KEY as SKATTEKONTO_RECONCILIATION_LATEST_KEY
from api.reconciliation.skattekonto_latest import SkattekontoReconciliationLatest as SkattekontoReconciliationLatest
from api.reconciliation.skattekonto_latest import skattekonto_unexplained_from as skattekonto_unexplained_from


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
