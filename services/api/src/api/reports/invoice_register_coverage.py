"""Coverage of the invoice register relative to the company's books (port of src/lib/reports/invoice-register-coverage.ts
and its RPC get_invoice_register_coverage, migrations 20261023094000 and 20261110100000).

The register holds invoices issued here and invoices registered from the books; a company migrated mid-year or backfilled
through manual verifikat can still have customer invoices that exist ONLY as journal entries. Every surface that answers
"which invoices do we have" from the register alone would look complete while omitting that period; this computes the
disclosure those surfaces show.

Detection is AR-based, not import-based: an invoice booked as a verifikat DEBITS 1510/1513, so posted AR debit lines from
outside the invoice engine and before the register's first invoice are the signal. Credits are deliberately not counted,
and every invoice-engine source type is excluded, storno and correction included.
"""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.dates import today_iso_stockholm

# Every source_type the invoice engine (and its correction paths) writes. Pre-boundary AR debits from these are the
# register's own bookkeeping, not evidence of register-external invoices.
INVOICE_ENGINE_SOURCE_TYPES = (
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "credit_note",
  "reminder_fee",
  "rot_rut_payout",
  "rot_rut_reclaim",
  "customer_loss",
  "counterparty_setoff",
  "rot_rut_reclassification",
  "storno",
  "correction",
)


NO_INVOICE_REGISTER_COVERAGE: dict[str, Any] = {"covers_from": None, "has_pre_register_invoices": False}

# The receivables an invoice verifikat debits (1510, and 1513 for a ROT/RUT invoice's Skatteverket share).
AR_ACCOUNTS = (
  resolve_account_role(PINNED_JURISDICTION, "accounts_receivable"),
  resolve_account_role(PINNED_JURISDICTION, "rot_rut_receivable"),
)

# The register by date, stopping at the first invoice not registered from the books (OFFSET 0 keeps the line check out of
# the sorted scan). The invoicer reads invoices (invoices_select_invoicer) but no verifikat.
_COVERS_FROM = text("""
  SELECT d.invoice_date
  FROM (
    SELECT i.id, i.invoice_date, i.journal_entry_id
    FROM invoices i
    WHERE i.company_id = CAST(:c AS uuid)
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(i.company_id) OR EXISTS (
        SELECT 1 FROM company_members m JOIN companies c ON c.id = m.company_id
        WHERE m.company_id = i.company_id AND m.user_id = app.current_user_id() AND m.role = 'invoicer' AND c.archived_at IS NULL
      ))
      AND i.status <> 'draft' AND i.document_type = 'invoice'
    ORDER BY i.invoice_date
    OFFSET 0
  ) d
  WHERE d.journal_entry_id IS NULL OR EXISTS (SELECT 1 FROM invoice_items it WHERE it.invoice_id = d.id)
  LIMIT 1
""")

_PRE_REGISTER = text("""
  SELECT EXISTS (
    SELECT 1
    FROM journal_entries e
    WHERE e.company_id = CAST(:c AS uuid)
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(e.company_id))
      AND (CAST(:fp AS uuid) IS NULL OR e.fiscal_period_id = CAST(:fp AS uuid))
      AND e.status = 'posted'
      AND e.entry_date < CAST(:covers_from AS date)
      AND NOT (e.source_type = ANY (CAST(:engine AS text[])))
      AND EXISTS (
        SELECT 1
        FROM journal_entry_lines l
        WHERE l.journal_entry_id = e.id AND l.account_number = ANY (CAST(:ar AS text[])) AND l.debit_amount > 0
      )
  )
""")


async def get_invoice_register_coverage(
  session: AsyncSession, company_id: UUID | str, today: str, fiscal_period_id: UUID | str | None = None
) -> dict[str, Any]:
  """The get_invoice_register_coverage RPC: {covers_from, has_pre_register_invoices, pre_register_in_period}. A register
  with no invoice of its own is complete from no date yet, so the boundary is `today`."""
  covers_from = (await session.execute(_COVERS_FROM, {"c": str(company_id)})).scalar_one_or_none() or date.fromisoformat(today)

  async def pre_register(period: UUID | str | None) -> bool:
    params = {
      "c": str(company_id),
      "fp": str(period) if period is not None else None,
      "covers_from": covers_from,
      "engine": list(INVOICE_ENGINE_SOURCE_TYPES),
      "ar": list(AR_ACCOUNTS),
    }
    return (await session.execute(_PRE_REGISTER, params)).scalar_one()

  has_pre = await pre_register(None)
  return {
    "covers_from": covers_from.isoformat(),
    "has_pre_register_invoices": has_pre,
    "pre_register_in_period": has_pre and fiscal_period_id is not None and await pre_register(fiscal_period_id),
  }


async def _read_coverage(session: AsyncSession, company_id: UUID | str, today: str, fiscal_period_id: UUID | str | None = None) -> dict[str, Any] | None:
  """None when the read failed: unknown, never "complete"."""
  try:
    async with session.begin_nested():
      return await get_invoice_register_coverage(session, company_id, today, fiscal_period_id)
  except SQLAlchemyError:
    return None


async def fetch_invoice_register_coverage(session: AsyncSession, company_id: UUID | str, *, today: str | None = None) -> dict[str, Any]:
  """fetchInvoiceRegisterCoverage: {covers_from, has_pre_register_invoices}. covers_from is where register-backed answers
  start being complete (None: the lookup failed, "unknown"); the flag is False only when the probe ran and found nothing."""
  coverage = await _read_coverage(session, company_id, today or today_iso_stockholm())
  if coverage is None:
    return dict(NO_INVOICE_REGISTER_COVERAGE)
  return {"covers_from": coverage["covers_from"], "has_pre_register_invoices": coverage["has_pre_register_invoices"]}


async def has_pre_register_ar_in_period(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> bool:
  """hasPreRegisterArInPeriod: whether pre-boundary non-engine AR debits exist INSIDE the fiscal period. Only then may the
  1510/1513 reconciliation offer "migrated invoices" as an explanation. False on a failed lookup: the red badge stands."""
  coverage = await _read_coverage(session, company_id, today_iso_stockholm(), fiscal_period_id)
  return coverage is not None and coverage["pre_register_in_period"]
