"""Coverage of the invoice register (the `invoices` table) relative to the company's bookkeeping,
src/lib/reports/invoice-register-coverage.ts and the RPC get_invoice_register_coverage it reads (reports.api.13; ported
early by invoicing.delta.15, whose src/lib/invoices/invoice-register-coverage.ts it replaces).

The register holds invoices issued in Fortknox and invoices registered from the books: a company migrated mid-year (SIE
import) or backfilled through manual/API verifikat can still have customer invoices that exist ONLY as journal entries.
Every surface that answers "which invoices do we have" from the register alone looks complete while silently omitting
that period; this module computes the disclosure those surfaces show.

Detection is AR-based, not import-based: an invoice booked as a verifikat DEBITS the receivable on 1510/1513, so posted
pre-boundary AR debit lines from outside the invoice engine are the signal. Credits are deliberately not counted, and
every invoice-engine source type is excluded, storno/correction included: a rättelse of an engine entry may be re-dated
before the boundary. Kontantmetod invoice history booked straight against 1930 stays undetected (accepted, as in the TS).
"""

from typing import TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.dates import today_iso_stockholm


class InvoiceRegisterCoverage(TypedDict):
  # Where register-backed answers start being complete: the earliest invoice_date of a real, non-draft invoice that is
  # not registered from the books (unlinked, or with lines). A register without one is complete from no date yet, so the
  # boundary is today. None when the lookup failed: None always means "unknown", never "complete".
  covers_from: str | None
  # True when posted non-invoice-engine verifikat carry AR debit lines dated before covers_from. False only when the
  # probe RAN and found nothing.
  has_pre_register_invoices: bool


NO_INVOICE_REGISTER_COVERAGE: InvoiceRegisterCoverage = {"covers_from": None, "has_pre_register_invoices": False}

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

# The receivables an invoice verifikat debits (SE pack: 1510, and 1513 for a ROT/RUT invoice's Skatteverket share).
AR_ACCOUNTS = (
  resolve_account_role(PINNED_JURISDICTION, "accounts_receivable"),
  resolve_account_role(PINNED_JURISDICTION, "rot_rut_receivable"),
)


class _Coverage(InvoiceRegisterCoverage):
  pre_register_in_period: bool


# The boundary walk stops at the first complete invoice (OFFSET 0 keeps the line check out of the sorted scan).
_COVERS_FROM = text("""
  SELECT coalesce((
    SELECT d.invoice_date
    FROM (
      SELECT i.id, i.invoice_date, i.journal_entry_id
      FROM invoices i
      WHERE i.company_id = CAST(:c AS uuid) AND i.status <> 'draft' AND i.document_type = 'invoice'
      ORDER BY i.invoice_date
      OFFSET 0
    ) d
    WHERE d.journal_entry_id IS NULL OR EXISTS (SELECT 1 FROM invoice_items it WHERE it.invoice_id = d.id)
    LIMIT 1
  ), CAST(CAST(:today AS text) AS date))::text
""")


# A NULL source_type is no evidence, as NOT (NULL = ANY(...)) was in the RPC.
def _probe(in_period: bool) -> str:
  period = " AND e.fiscal_period_id = CAST(:p AS uuid)" if in_period else ""
  return f"""
  SELECT EXISTS (
    SELECT 1 FROM journal_entries e
    WHERE e.company_id = CAST(:c AS uuid) AND e.status = 'posted' AND e.entry_date < CAST(CAST(:d AS text) AS date)
      AND NOT (e.source_type = ANY (CAST(:engine AS text[]))){period}
      AND EXISTS (
        SELECT 1 FROM journal_entry_lines l
        WHERE l.journal_entry_id = e.id AND l.account_number = ANY (CAST(:ar AS text[])) AND l.debit_amount > 0
      )
  )
"""


async def _read_coverage(session: AsyncSession, company_id: UUID | str, today: str, fiscal_period_id: UUID | str | None = None) -> _Coverage | None:
  """get_invoice_register_coverage. None when the read failed: unknown, never "complete"."""
  try:
    async with session.begin_nested():
      covers_from = (await session.execute(_COVERS_FROM, {"c": str(company_id), "today": today})).scalar_one()
      values = {"c": str(company_id), "d": covers_from, "engine": list(INVOICE_ENGINE_SOURCE_TYPES), "ar": list(AR_ACCOUNTS)}
      has_pre = bool((await session.execute(text(_probe(False)), values)).scalar_one())
      in_period = False
      if has_pre and fiscal_period_id is not None:
        in_period = bool((await session.execute(text(_probe(True)), {**values, "p": str(fiscal_period_id)})).scalar_one())
  except DBAPIError:
    return None
  return {"covers_from": covers_from, "has_pre_register_invoices": has_pre, "pre_register_in_period": in_period}


async def fetch_invoice_register_coverage(session: AsyncSession, company_id: UUID | str, *, today: str | None = None) -> InvoiceRegisterCoverage:
  """Where the register is complete from, and whether AR debits predate it."""
  coverage = await _read_coverage(session, company_id, today or today_iso_stockholm())
  if coverage is None:
    return NO_INVOICE_REGISTER_COVERAGE
  return {"covers_from": coverage["covers_from"], "has_pre_register_invoices": coverage["has_pre_register_invoices"]}


async def has_pre_register_ar_in_period(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> bool:
  """Period-scoped variant for the 1510/1513 reconciliation: does pre-boundary non-engine AR debit activity exist inside
  the period? False on any lookup failure (no explanation is the safe degrade)."""
  coverage = await _read_coverage(session, company_id, today_iso_stockholm(), fiscal_period_id)
  return coverage is not None and coverage["pre_register_in_period"]
