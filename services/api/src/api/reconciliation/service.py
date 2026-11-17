"""Reconciliation services. Stubs for the parts other modules need before reconciliation is ported (PLAN 4.10)."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def run_unattended_reconciliation_sweep(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, options: dict[str, Any] | None = None
) -> dict[str, Any]:
  """src/lib/reconciliation/unattended-sweep.ts runUnattendedReconciliationSweep: one scoped reconciliation run per
  enabled cash account (options {dateFrom, dateTo, persistSuggestions, confidenceThreshold}); returns {applied,
  suggested, unmatched, errors, skippedBelowThreshold, accounts: [{accountNumber, applied, skippedBelowThreshold,
  ...}]}. Stub (PLAN 4.10) for banking.api.01's sync cron (the SIE-overlap sweep)."""
  raise PortStub("src/lib/reconciliation/unattended-sweep.ts:runUnattendedReconciliationSweep")


def to_sweep_summary(result: dict[str, Any], options: dict[str, Any] | None = None) -> dict[str, Any]:
  """src/lib/reconciliation/unattended-sweep.ts toSweepSummary: {auto_linked, suggested, unmatched, errors, date_from,
  date_to, ran_at} for bank_connections.last_sie_sweep. Stub (PLAN 4.10) for banking.api.01's sync cron."""
  raise PortStub("src/lib/reconciliation/unattended-sweep.ts:toSweepSummary")


async def get_account_gl_lines_for_matching(
  session: AsyncSession,
  company_id: UUID,
  account_number: str = "1930",
  date_from: date | None = None,
  date_to: date | None = None,
  *,
  include_matched: bool = False,
) -> list[dict[str, Any]]:
  """The `get_account_gl_lines_for_matching(...)` RPC (db_objects: reconciliation, python_service; SECURITY DEFINER
  with the 20260611120000 tenant guard): posted lines on the account for bank matching, each row with line_id,
  journal_entry_id, debit_amount, credit_amount, line_description, entry_date, voucher_number, voucher_series,
  entry_description, source_type and linked_transaction_count. A signed-in caller that is not a member of the company
  gets no rows; the trusted server path (no user) reads every company."""
  raise PortStub("function:get_account_gl_lines_for_matching")


async def insert_attachment_row(session: AsyncSession, company_id: UUID, attachment: dict[str, Any]) -> dict[str, Any]:
  """src/lib/reconciliation/attachments-store.ts insertAttachmentRow: insert an account_reconciliation_attachments row
  (account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, note,
  uploaded_by) and return it as an AttachmentRow; a failed insert raises `Kunde inte spara underlag: <message>`.

  Accounted ran it on the caller's RLS client, so the account_reconciliation_attachments_insert policy refused the
  insert unless uploaded_by is the caller (auth.uid(), here the session's app.user_id) and the caller is an owner,
  admin or member of the company: a viewer cannot attach, and nobody attaches in someone else's name. The port keeps
  that refusal (PLAN 4.2 permission checks)."""
  raise PortStub("src/lib/reconciliation/attachments-store.ts:insertAttachmentRow")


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


def scope_transactions_to_account(
  cash_account_id: str | None, currency: str, include_unassigned: bool = True, *, alias: str = ""
) -> tuple[str, dict[str, Any]]:
  """src/lib/reconciliation/bank-reconciliation.ts scopeTransactionsToAccount as an SQL condition and its parameters
  (`scope_currency`, `scope_cash_account_id`): with a cash account, `currency = cur AND (cash_account_id = X OR
  cash_account_id IS NULL)` when it claims the unassigned rows (the primary account) else `currency = cur AND
  cash_account_id = X`; without one, `currency = cur`. Raises ValueError for a currency that is not three capitals or
  a cash account id that is not UUID-shaped. Stub (PLAN 4.10) for banking.api.02's GET /transactions."""
  raise PortStub("src/lib/reconciliation/bank-reconciliation.ts:scopeTransactionsToAccount")


async def fetch_junction_linked_tx_ids(session: AsyncSession, company_id: Any, transaction_ids: list[str]) -> set[str]:
  """src/lib/reconciliation/bank-reconciliation.ts fetchJunctionLinkedTxIds: the ids among `transaction_ids` anchored
  through transaction_voucher_links (company-scoped), read in chunks of 150; a failed chunk ends the read with what it
  had. Stub (PLAN 4.10) for banking.api.02's GET /transactions?unmatched=true."""
  raise PortStub("src/lib/reconciliation/bank-reconciliation.ts:fetchJunctionLinkedTxIds")


DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD = 0.9
"""src/lib/reconciliation/bank-reconciliation.ts DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD: the floor below which an
unattended run never commits a match (the 0.75-0.89 band becomes a suggestion). Owner value (RULINGS 1) for
banking.api.03's post-backfill sweep."""


async def run_reconciliation(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  date_from: str | None = None,
  date_to: str | None = None,
  dry_run: bool = False,
  account_number: str = "1930",
  currency: str = "SEK",
  cash_account_id: str | None = None,
  include_unassigned: bool = True,
  confidence_threshold: float | None = None,
  persist_suggestions: bool = False,
) -> Any:
  """src/lib/reconciliation/bank-reconciliation.ts runReconciliation: match the account's unmatched transactions
  against its unlinked GL lines and apply those at or above `confidence_threshold` (persisting the band below as
  suggestions when asked). Returns a result with `matches`, `applied` and `skipped_below_threshold`. Stub (PLAN 4.10)
  for banking.api.03's post-backfill sweep."""
  raise PortStub("src/lib/reconciliation/bank-reconciliation.ts:runReconciliation")


async def resolve_cash_account_scope(session: AsyncSession, company_id: Any, account_number: str | None = None) -> Any:
  """src/lib/reconciliation/cash-account-scope.ts resolveCashAccountScope: the cash account a ledger account
  reconciles against, as `account_number`, `currency`, `cash_account_id`, `include_unassigned` and `found` (False when
  no cash_accounts row carries it). Stub (PLAN 4.10) for banking.api.03's post-backfill sweep."""
  raise PortStub("src/lib/reconciliation/cash-account-scope.ts:resolveCashAccountScope")
