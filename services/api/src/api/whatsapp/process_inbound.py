"""The deferred worker of the WhatsApp channel (src/extensions/general/whatsapp-inbox/lib/process-inbound.ts). Stub (PLAN 4.10) until
channels.api.04 ports it: the entry point the webhook hands freshly persisted message rows to."""

from collections.abc import Sequence
from uuid import UUID

from api.common.port_stub import PortStub
from api.whatsapp.company_question import CompanyChoiceVia


def kick_inbound_processing(message_ids: Sequence[UUID], *, company_selected_via: CompanyChoiceVia | None = None) -> None:
  """Process these message rows once the webhook's transaction has committed, then finalize the burst ack of every touched
  conversation. Nothing to do for no rows."""
  if not message_ids:
    return
  raise PortStub("src/extensions/general/whatsapp-inbox/lib/process-inbound.ts:kickInboundProcessing")
