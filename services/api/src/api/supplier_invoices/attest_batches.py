"""The queue the batched attest request job reads: port of requeueAttestRequest of
src/lib/supplier-invoices/attest-batches.ts (ported early by purchasing.delta.02 for the attest service; the batches
themselves are purchasing.api.08's).
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt


async def requeue_attest_request(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> None:
  """Put an invoice back in the request job's queue as if it were registered now: its förattest is complete (#192), so
  the attesters are asked next, in a round of their own, and reminded as if asked for the first time. What the
  registrant was told stays told."""
  result = await attempt(
    session,
    """INSERT INTO supplier_invoice_attest_mail_state (supplier_invoice_id, company_id, queued_at)
       VALUES (CAST(:id AS uuid), CAST(:c AS uuid), clock_timestamp())
       ON CONFLICT (supplier_invoice_id) DO UPDATE
          SET company_id = excluded.company_id, queued_at = excluded.queued_at, asked_at = NULL, reminded_early_at = NULL, reminded_last_at = NULL""",
    {"id": invoice_id, "c": str(company_id)},
  )
  if result.error is not None:
    raise result.error
