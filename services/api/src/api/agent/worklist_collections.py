"""The Att göra rows of collections: the collection_attention_case_ids RPC (migration 20261012030500_collection_bank_sweep_and_reconcile.sql
at the pin; db_objects: platform, python_service), for the worklist, the invoice list and the Börja step.

The SQL ran as the caller under RLS, as api.invoices.collection_reads: a signed-in caller reads only the companies it is a member of, and a
context without a user is the API's own worker."""

from typing import TypedDict, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class CollectionAttentionCase(TypedDict):
  case_id: UUID
  invoice_id: UUID
  reason: str


_ATTENTION_SQL = text("""
  WITH company AS (
    SELECT CAST(:company_id AS uuid) AS id
     WHERE app.current_user_id() IS NULL OR CAST(:company_id AS uuid) IN (SELECT public.user_company_ids())
  )
  SELECT c.id AS case_id, c.invoice_id, CASE WHEN c.submission_status = 'failed' THEN 'submission_failed' ELSE 'sync_error' END AS reason
    FROM company JOIN collection_cases c ON c.company_id = company.id JOIN invoices i ON i.id = c.invoice_id
   WHERE (c.submission_status = 'failed' AND i.status IN ('sent', 'overdue', 'partially_paid')
          AND NOT EXISTS (SELECT 1 FROM collection_cases n WHERE n.invoice_id = c.invoice_id AND n.created_at > c.created_at))
      OR (c.is_open AND c.sync_error IS NOT NULL)
  UNION ALL
  SELECT c.id, c.invoice_id, CASE WHEN f.status = 'failed' THEN 'forward_failed' ELSE 'payment_excess' END
    FROM company JOIN collection_payment_forwards f ON f.company_id = company.id JOIN collection_cases c ON c.id = f.case_id
   WHERE f.attention_resolved_at IS NULL AND (f.status = 'failed' OR (f.status IN ('forwarded', 'skipped') AND f.ignored_amount > 0))
  UNION ALL
  SELECT c.id, c.invoice_id, 'possible_payment'
    FROM company JOIN collection_cases c ON c.company_id = company.id
   WHERE c.is_open
     AND ((c.paused_by_sweep AND c.pause_reason = 'possible_payment')
          OR EXISTS (
            SELECT 1 FROM collection_sweep_hits h JOIN transactions t ON t.id = h.transaction_id AND t.company_id = h.company_id
             WHERE h.case_id = c.id AND h.status = 'open'
               AND t.invoice_id IS NULL AND t.supplier_invoice_id IS NULL AND t.journal_entry_id IS NULL
               AND NOT COALESCE(t.is_ignored, false) AND t.is_business IS DISTINCT FROM false
               AND NOT EXISTS (SELECT 1 FROM invoice_payments ip WHERE ip.transaction_id = t.id)))
  UNION ALL
  SELECT c.id, c.invoice_id, 'outstanding_mismatch'
    FROM company JOIN collection_cases c ON c.company_id = company.id
   WHERE c.is_open AND (c.outstanding_mismatch IS NOT NULL OR (c.paused_by_sweep AND c.pause_reason = 'outstanding_mismatch'))
""")


async def collection_attention_case_ids(session: AsyncSession, company_id: UUID | str) -> list[CollectionAttentionCase]:
  """The cases a person must look at, a row for each reason: submission_failed (a refused handover, until a new one or the invoice is
  settled), sync_error (an open case whose last read failed), forward_failed and payment_excess (a payment that did not reach the provider
  whole), possible_payment (the bank sweep found what looks like the payment) and outstanding_mismatch. Another company's id answers
  nothing."""
  rows = (await session.execute(_ATTENTION_SQL, {"company_id": str(company_id)})).mappings()
  return [cast(CollectionAttentionCase, dict(row)) for row in rows]
