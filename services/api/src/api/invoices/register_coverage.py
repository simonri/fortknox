"""Coverage of the invoice register relative to the company's bookkeeping (src/lib/invoices/invoice-register-coverage.ts,
ported early by invoicing.api.02).

The register only holds invoices created in Accounted: a company migrated mid-year (SIE import) or backfilled through
manual/API verifikat has real customer invoices that exist ONLY as journal entries. Detection is AR-based: posted
pre-boundary AR debit lines (1510/1513) from outside the invoice engine are the signal. Credits are deliberately not
counted, and every invoice-engine source type is excluded, storno/correction included. Kontantmetod invoice history
booked straight against 1930 stays undetected (accepted, as in the TS).

A failed lookup is "unknown", never "complete": it returns NO_INVOICE_REGISTER_COVERAGE.
"""

from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


class InvoiceRegisterCoverage(TypedDict):
  covers_from: str | None
  has_pre_register_invoices: bool


NO_INVOICE_REGISTER_COVERAGE: InvoiceRegisterCoverage = {"covers_from": None, "has_pre_register_invoices": False}

# Every source_type the invoice engine (and its correction paths) writes.
INVOICE_ENGINE_SOURCE_TYPES = (
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "credit_note",
  "reminder_fee",
  "rot_rut_payout",
  "rot_rut_reclaim",
  "rot_rut_reclassification",
  "storno",
  "correction",
)

AR_ACCOUNTS = ("1510", "1513")


async def _probe_pre_register_ar_debits(session: AsyncSession, company_id: Any, covers_from: str, fiscal_period_id: str | None = None) -> bool | None:
  """True when a posted, non-engine verifikat with an AR debit line exists before `covers_from` (optionally inside one
  fiscal period); None when the probe itself failed. A NULL source_type is excluded, as PostgREST's NOT IN was."""
  period_filter = " AND je.fiscal_period_id = CAST(:p AS uuid)" if fiscal_period_id else ""
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text(f"""
            SELECT je.id FROM journal_entries je
            WHERE je.company_id = CAST(:c AS uuid) AND je.status = 'posted' AND je.entry_date < CAST(CAST(:d AS text) AS date)
              AND je.source_type <> ALL(CAST(:engine AS text[])){period_filter}
              AND EXISTS (
                SELECT 1 FROM journal_entry_lines l
                WHERE l.journal_entry_id = je.id AND l.account_number = ANY(CAST(:ar AS text[])) AND l.debit_amount > 0
              )
            LIMIT 1
          """),
          {"c": str(company_id), "d": covers_from, "engine": list(INVOICE_ENGINE_SOURCE_TYPES), "ar": list(AR_ACCOUNTS), "p": fiscal_period_id},
        )
      ).first()
  except DBAPIError:
    return None
  return found is not None


async def fetch_invoice_register_coverage(session: AsyncSession, company_id: Any) -> InvoiceRegisterCoverage:
  """The earliest real, non-draft register invoice and whether non-engine AR debits predate it."""
  try:
    async with session.begin_nested():
      covers_from = (
        await session.execute(
          text("""
            SELECT invoice_date::text FROM invoices
            WHERE company_id = CAST(:c AS uuid) AND status <> 'draft' AND document_type = 'invoice'
            ORDER BY invoice_date ASC LIMIT 1
          """),
          {"c": str(company_id)},
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return NO_INVOICE_REGISTER_COVERAGE
  if not covers_from:
    return NO_INVOICE_REGISTER_COVERAGE

  has_pre_register = await _probe_pre_register_ar_debits(session, company_id, covers_from)
  if has_pre_register is None:
    return NO_INVOICE_REGISTER_COVERAGE
  return {"covers_from": covers_from, "has_pre_register_invoices": has_pre_register}


async def has_pre_register_ar_in_period(session: AsyncSession, company_id: Any, fiscal_period_id: str) -> bool:
  """Period-scoped variant for the 1510/1513 reconciliation; False on any lookup failure."""
  coverage = await fetch_invoice_register_coverage(session, company_id)
  if not coverage["has_pre_register_invoices"] or not coverage["covers_from"]:
    return False
  return await _probe_pre_register_ar_debits(session, company_id, coverage["covers_from"], fiscal_period_id) is True
