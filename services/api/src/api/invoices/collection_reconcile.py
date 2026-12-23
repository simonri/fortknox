"""The guarantee behind the payment-forward triggers of collections: the reconcile_collection_forwards RPC (migration
20261012030500_collection_bank_sweep_and_reconcile.sql), called by src/lib/collections/reconcile.ts reconcileForwardRows.

Ported ahead of reconcile.ts (invoicing.api.19) by the reconciliation gate, whose manifest row the RPC was."""

from typing import TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class ForwardReconcileSummary(TypedDict):
  created_payments: int
  created_credits: int
  reverted: int
  skipped: int


_CREATE_PAYMENTS = """
  WITH reach AS (
    SELECT c.id AS case_id, c.company_id, c.invoice_id, c.created_at
      FROM collection_cases c
     WHERE c.submission_status = 'registered'
       AND (CAST(:company_id AS uuid) IS NULL OR c.company_id = CAST(:company_id AS uuid))
       AND (c.is_open OR (c.close_reason = 'paid' AND c.closed_at > now() - interval '90 days'))
  )
  INSERT INTO collection_payment_forwards (company_id, case_id, kind, invoice_payment_id, amount, payment_date, status)
  SELECT ip.company_id, r.case_id, 'payment', ip.id, round(ip.amount, 2), ip.payment_date, 'pending'
    FROM reach r
    JOIN invoice_payments ip ON ip.invoice_id = r.invoice_id AND ip.company_id = r.company_id
   WHERE ip.source IS DISTINCT FROM 'collections'
     AND round(ip.amount, 2) > 0
     AND ip.created_at > r.created_at - interval '10 minutes'
     AND collection_forward_case_for_invoice(ip.company_id, ip.invoice_id, true) = r.case_id
     AND NOT EXISTS (
       SELECT 1 FROM collection_payment_forwards f
        WHERE f.kind = 'payment' AND f.case_id = r.case_id AND f.invoice_payment_id = ip.id
     )
  ON CONFLICT (case_id, invoice_payment_id) WHERE kind = 'payment' DO NOTHING
  RETURNING id
"""

_CREATE_CREDITS = """
  WITH reach AS (
    SELECT c.id AS case_id, c.company_id, c.invoice_id, c.created_at
      FROM collection_cases c
     WHERE c.submission_status = 'registered'
       AND c.is_open
       AND (CAST(:company_id AS uuid) IS NULL OR c.company_id = CAST(:company_id AS uuid))
  )
  INSERT INTO collection_payment_forwards (company_id, case_id, kind, credit_invoice_id, amount, payment_date, status)
  SELECT cn.company_id, r.case_id, 'credit_note', cn.id,
         round(abs(COALESCE(cn.total, 0)) - abs(COALESCE(cn.deduction_total, 0)), 2),
         COALESCE(cn.invoice_date, (now() AT TIME ZONE 'Europe/Stockholm')::date),
         'pending'
    FROM reach r
    JOIN invoices cn ON cn.credited_invoice_id = r.invoice_id AND cn.company_id = r.company_id
   WHERE COALESCE(cn.status, 'draft') NOT IN ('draft', 'cancelled')
     AND round(abs(COALESCE(cn.total, 0)) - abs(COALESCE(cn.deduction_total, 0)), 2) > 0
     AND cn.created_at > r.created_at - interval '10 minutes'
     AND NOT EXISTS (
       SELECT 1 FROM collection_payment_forwards f
        WHERE f.kind = 'credit_note' AND f.case_id = r.case_id AND f.credit_invoice_id = cn.id
     )
  ON CONFLICT (case_id, credit_invoice_id) WHERE kind = 'credit_note' DO NOTHING
  RETURNING id
"""

_REVERT_REMOVED = """
  UPDATE collection_payment_forwards f
     SET status = 'revert_pending', attempts = 0, next_attempt_at = NULL, last_error = NULL
   WHERE f.kind = 'payment'
     AND f.status = 'forwarded'
     AND f.lease_token IS NULL
     AND (CAST(:company_id AS uuid) IS NULL OR f.company_id = CAST(:company_id AS uuid))
     AND NOT EXISTS (SELECT 1 FROM invoice_payments ip WHERE ip.id = f.invoice_payment_id)
  RETURNING f.id
"""

_SKIP_UNSENT = """
  UPDATE collection_payment_forwards f
     SET status = 'skipped', next_attempt_at = NULL,
         last_error = CASE WHEN f.kind = 'payment' THEN 'payment_removed' ELSE 'credit_note_withdrawn' END
   WHERE f.status = 'pending'
     AND f.forwarded_at IS NULL
     AND f.lease_token IS NULL
     AND (CAST(:company_id AS uuid) IS NULL OR f.company_id = CAST(:company_id AS uuid))
     AND (
       (f.kind = 'payment' AND NOT EXISTS (SELECT 1 FROM invoice_payments ip WHERE ip.id = f.invoice_payment_id))
       OR (f.kind = 'credit_note' AND NOT EXISTS (
         SELECT 1 FROM invoices cn
          WHERE cn.id = f.credit_invoice_id AND COALESCE(cn.status, 'draft') NOT IN ('draft', 'cancelled')
       ))
     )
  RETURNING f.id
"""


async def reconcile_collection_forwards(session: AsyncSession, company_id: UUID | None = None) -> ForwardReconcileSummary:
  """Write the forward rows the triggers should have written, for one company or (None) for all: a pending row for each
  unreported payment on a registered case that is open or was closed as paid within 90 days, and for each issued credit
  note on an open one; revert a reported payment whose row is gone, and skip an unsent row whose payment is gone or
  whose credit note is no longer issued. Rows older than ten minutes before the case was reserved were told to the
  provider at handover and are not missing."""

  async def affected(statement: str) -> int:
    return len((await session.execute(text(statement), {"company_id": company_id})).all())

  return {
    "created_payments": await affected(_CREATE_PAYMENTS),
    "created_credits": await affected(_CREATE_CREDITS),
    "reverted": await affected(_REVERT_REMOVED),
    "skipped": await affected(_SKIP_UNSENT),
  }
