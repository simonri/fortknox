"""Port of src/lib/agent/pending/reject-conversation-pending.ts."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending.access import UPDATABLE


async def reject_pending_for_conversation(session: AsyncSession, company_id: UUID, conversation_id: str) -> int:
  """Reject every still-pending proposal the assistant staged in one conversation, and answer how many.

  Only `status = 'pending'` rows are touched, never a committing or committed one: that would stamp 'rejected' over a
  posted verifikat; and only those the caller may change (api.agent.pending.access)."""
  result = await session.execute(
    text(f"""
      UPDATE pending_operations
         SET status = 'rejected', resolved_at = now(), rejection_reason = 'Ej godkänd i assistenten'
       WHERE company_id = :company_id AND status = 'pending' AND agent_metadata->>'conversation_id' = :conversation_id
         AND {UPDATABLE}
      RETURNING id
    """),
    {"company_id": company_id, "conversation_id": conversation_id},
  )
  return len(result.all())
