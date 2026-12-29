"""The arrival of one WhatsApp media message (port of src/extensions/general/whatsapp-inbox/lib/arrival.ts).

The receipt itself is filed through the shared inbox funnel; this records the message it came in: the linked sender (masked number,
never the number itself) and a pointer to the whatsapp_messages row. No message text and no original: both are chat transcript, which
is purged after 90 days (retention.py), so neither is copied into the seven-year arrival. The caption stays in the inbox item.

Best effort: never raises, never changes what the bot does."""

import math
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_to_number
from api.common.logger import create_logger
from api.documents.arrivals import ArrivalOutputInput, link_arrival_outputs, record_arrival
from api.whatsapp.rows import Message, PhoneLink, iso_ms

log = create_logger("whatsapp-inbox/arrival")


def _received_at(row: Message) -> str:
  """When Meta says the message was sent (unix seconds), else when we received it."""
  seconds = js_to_number(str(row.raw_payload.get("timestamp"))) if isinstance(row.raw_payload, dict) else math.nan
  return iso_ms(datetime.fromtimestamp(seconds, UTC) if math.isfinite(seconds) and seconds > 0 else row.created_at)


async def record_whatsapp_arrival(
  session: AsyncSession, *, row: Message, link: PhoneLink, company_id: UUID, document_id: UUID, inbox_item_id: UUID | None = None
) -> None:
  """`document_id` is the archived receipt: the new document, or the one this duplicate matched."""
  try:
    recorded = await record_arrival(
      session,
      {
        "company_id": str(company_id),
        "source": "whatsapp",
        "source_ref": row.wamid or str(row.id),
        "received_at": _received_at(row),
        "sender": {"phone_masked": link.phone_masked, "phone_link_id": str(link.id), "user_id": str(link.user_id)},
        "message_text": None,
        "fetched_by": {"type": "webhook", "label": "whatsapp-inbound"},
        "source_meta": {
          "original_missing": "chat_transcript_not_kept",
          "whatsapp_message_id": str(row.id),
          "message_type": row.message_type,
          "media_id": row.media_id,
          "media_mime": row.media_mime,
          "media_sha256": row.media_sha256,
          "media_filename": row.media_filename,
          "conversation_id": str(row.conversation_id) if row.conversation_id else None,
        },
      },
    )
    if recorded is None:
      return
    outputs: list[ArrivalOutputInput] = [{"kind": "document", "id": str(document_id), "role": "attachment"}]
    if inbox_item_id:
      outputs.append({"kind": "inbox_item", "id": str(inbox_item_id), "role": "attachment"})
    await link_arrival_outputs(session, recorded["arrival"], outputs)
  except Exception as err:
    log.error("WhatsApp arrival failed", err, {"companyId": str(company_id), "entityId": str(row.id)})  # noqa: TRY400 (the TS log line)
