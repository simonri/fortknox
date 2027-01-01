"""The expiry of staged operations nobody answered (the sweep of src/app/api/pending-operations/expire/cron/route.ts).

AI agents stage operations for human review; when the chat session is abandoned the proposal would otherwise linger in the
worklist forever, asking the user to Godkänn/Avvisa something whose context they no longer remember. A 30-day-old proposal has
lost its context regardless of risk level, so the sweep applies uniformly.

Rows are flipped to 'rejected' (never deleted: the table is the audit trail) with the result_data shape the commit dispatcher
uses for its own auto-rejects. The strict reason 'expired' marker is what the /pending UI keys its "Utgick automatiskt" badge
on, and the category 'expired' says that no person judged the proposal.

If you change EXPIRY_DAYS, update the user-facing copy that states the window: pending.auto_expiry_note and
pending.auto_expired_detail in the web's messages/{sv,en}.json and the static note in the assistant's ApprovalCard.
"""

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

EXPIRY_DAYS = 30


async def expire_pending_operations(session: AsyncSession, cutoff: datetime) -> int:
  """Reject every operation still pending that was staged before `cutoff`, across companies, and answer how many. A row a
  concurrent commit has claimed ('committing') or already resolved is skipped."""
  expired = await session.execute(
    text("""
      UPDATE pending_operations
         SET status = 'rejected', resolved_at = now(), rejection_category = 'expired',
             result_data = '{"auto_rejected": true, "reason": "expired"}'::jsonb
       WHERE status = 'pending' AND created_at < :cutoff
      RETURNING id
    """),
    {"cutoff": cutoff},
  )
  return len(expired.all())
