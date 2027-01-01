"""Port of src/lib/agent/pending/reject-conversation-pending.ts."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation.db import WRITER_COMPANIES


async def reject_pending_for_conversation(session: AsyncSession, company_id: UUID, conversation_id: str) -> int:
  """Reject every still-pending proposal the assistant staged in one conversation, and answer how many.

  Only `status = 'pending'` rows are touched, never a committing or committed one: that would stamp 'rejected' over a
  posted verifikat. A signed-in user's update reached their active company's rows only, and a viewer's none (the
  pending_operations_update policy: current_active_company_id() and current_user_can_write())."""
  result = await session.execute(
    text(f"""
      UPDATE pending_operations
         SET status = 'rejected', resolved_at = now(), rejection_reason = 'Ej godkänd i assistenten'
       WHERE company_id = :company_id AND status = 'pending' AND agent_metadata->>'conversation_id' = :conversation_id
         AND (app.current_user_id() IS NULL OR (company_id = app.current_company_id() AND company_id IN ({WRITER_COMPANIES})))
      RETURNING id
    """),
    {"company_id": company_id, "conversation_id": conversation_id},
  )
  return len(result.all())
