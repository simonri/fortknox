"""The invoice inbox's `file_inbox_delivery` service for the v1 partner door (port of
src/extensions/general/invoice-inbox/lib/inbox-delivery.ts; contract: api.documents.partner_delivery)."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents.partner_delivery import InboxDeliveryInput, InboxDeliveryResult
from api.supplier_invoices import upload_and_extract as pipeline


async def file_inbox_delivery(session: AsyncSession, input: InboxDeliveryInput) -> InboxDeliveryResult:  # noqa: A002 - the contract's parameter name
  """fileInboxDelivery: file a delivered document into the Inkorg through the same pipeline as the person's upload
  (content dedupe, extraction, Arkiv): inbox source 'upload', staged extraction, the door's provenance in
  channel_context. Files only: no supplier invoice, no verifikat."""
  result = await pipeline.upload_and_extract(
    session,
    input["user_id"],
    input["company_id"],
    dict(input["file"]),
    "upload",
    {
      "from": input.get("sender_name"),
      "subject": input.get("subject"),
      "receivedAt": input.get("received_at"),
      # The sender's declared kind, with the +lev / +ver tag's semantics: it also reclassifies an unconsumed item the
      # same content already filed.
      "kindHint": input.get("kind_hint"),
    },
    None,
    # The response carries ids only, so it never waits on the model call.
    {"deferExtraction": True, "channelContext": input["channel_context"]},
  )
  return {"document_id": result["document_id"], "inbox_item_id": result["inbox_item_id"], "deduplicated": result.get("duplicate") is True}
