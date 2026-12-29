"""The deferred worker of the WhatsApp channel (src/extensions/general/whatsapp-inbox/lib/process-inbound.ts). Stubs (PLAN 4.10) until
channels.api.04 ports it: the entry point the webhook hands freshly persisted message rows to, and the two steps it runs."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.whatsapp.company_question import CompanyChoiceVia


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
  kind: Literal["media_processed", "media_staged", "answer", "none"]
  conversation_id: UUID | None = None


async def process_inbound_message(session: AsyncSession, message_id: UUID, *, company_selected_via: CompanyChoiceVia | None = None) -> ProcessOutcome:
  """Process one inbound message end to end, media intake or text answer. Never raises."""
  raise PortStub("src/extensions/general/whatsapp-inbox/lib/process-inbound.ts:processInboundMessage")


async def finalize_burst(session: AsyncSession, conversation_id: UUID) -> None:
  """Claim and send the combined ack for everything processed in the burst. Safe to call speculatively: losers of the pending_ack claim
  do nothing."""
  raise PortStub("src/extensions/general/whatsapp-inbox/lib/process-inbound.ts:finalizeBurst")


def kick_inbound_processing(message_ids: Sequence[UUID], *, company_selected_via: CompanyChoiceVia | None = None) -> None:
  """Process these message rows once the webhook's transaction has committed, then finalize the burst ack of every touched
  conversation. Nothing to do for no rows."""
  if not message_ids:
    return
  raise PortStub("src/extensions/general/whatsapp-inbox/lib/process-inbound.ts:kickInboundProcessing")
