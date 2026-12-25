"""Turning a mailbox hit into an underlag the user can approve: port of src/lib/receipt-hunt/ingest.ts
(purchasing.api.05, ported early by purchasing.api.01 for the receipt-hunt routes).

The hunt books nothing and links nothing by itself: it stores the receipt, records where it came from, and stages
the pairing. The document becomes räkenskapsinformation only when a human approves. The mail door enters the same
pipe as the other doors: upload_document archives the bytes (deduplicated on content) and announces them; the item
stays source 'mail_hunt', with the provenance in channel_context.
"""

import datetime as dt
import re
import uuid
from typing import Any, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping import document_service
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.documents.arrivals import link_arrival_outputs, record_arrival
from api.mail import service as mail
from api.supplier_invoices.rows import insert_rows
from api.suppliers.match import match_supplier_id, supplier_identity_from

log = structlog.get_logger("receipt-hunt-ingest")

# Largest attachment worth pulling. Receipts are small; anything larger is a report.
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

_BY_EXT = {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}


class IngestedReceipt(TypedDict):
  documentId: str
  inboxItemId: str
  fileName: str
  mailbox: str


def sniff_mime_type(data: bytes, declared: str, filename: str) -> str:
  """What the bytes actually are, rather than what the mail claims: magic bytes first, then the filename, then the
  declared type (forwarded receipts routinely arrive as application/octet-stream)."""
  head = data[:12]
  if head[:4] == b"%PDF":
    return "application/pdf"
  if head[:3] == b"\xff\xd8\xff":
    return "image/jpeg"
  if head[:8] == b"\x89PNG\r\n\x1a\n":
    return "image/png"
  if head[:4] == b"GIF8":
    return "image/gif"
  if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
    return "image/webp"
  match = re.search(r"\.([a-z0-9]+)$", filename.lower())
  if match and match.group(1) in _BY_EXT:
    return _BY_EXT[match.group(1)]
  return declared


def _now_iso() -> str:
  return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _channel_context(candidate: dict[str, Any], attachment_id: str) -> dict[str, Any]:
  """Provenance on the inbox item, in channel_context (a re-extraction overwrites extracted_data wholesale)."""
  return {
    "channel": "mail_hunt",
    "mail_message_id": candidate["messageId"],
    "mail_attachment_id": attachment_id,
    # Message + attachment: one forward can carry receipts for several purchases.
    "mail_file_key": f"{candidate['messageId']}::{attachment_id}",
    "mail_mailbox": candidate.get("mailbox"),
    "mail_provider": candidate.get("provider"),
    "mail_subject": candidate.get("subject"),
    "mail_from": candidate.get("from"),
    "mail_received_at": candidate.get("receivedAt"),
    "fetched_at": _now_iso(),
  }


async def _record_hunt_arrival(
  session: AsyncSession, company_id: str, candidate: dict[str, Any], *, position: int, document_id: str, inbox_item_id: str
) -> None:
  """The arrival of a hunted mail: one per message, each filed attachment linked to it. The hunt reads the body to extract
  fields and never keeps it, so the arrival holds the envelope (sender, subject) and no message text or original. Source
  'mailbox' names the door, not the vendor: the provider and the mailbox address go in source_meta. Best effort."""
  try:
    async with session.begin_nested():
      recorded = await record_arrival(
        session,
        {
          "company_id": str(company_id),
          "source": "mailbox",
          "source_ref": candidate["messageId"],
          "received_at": candidate.get("receivedAt") or dt.datetime.now(dt.UTC),
          "sender": {"from": candidate.get("from")},
          "subject": candidate.get("subject"),
          "fetched_by": {"type": "system", "label": "receipt-hunt"},
          "source_meta": {
            "provider": candidate.get("provider"),
            "mailbox": candidate.get("mailbox"),
            "connection_id": candidate.get("connectionId"),
            "attachment_ids": candidate.get("attachmentIds"),
            "original_missing": "hunt_keeps_no_mail_body",
          },
        },
      )
      if recorded is None:
        return
      await link_arrival_outputs(
        session,
        recorded["arrival"],
        [
          {"kind": "document", "id": document_id, "role": "attachment", "position": position},
          {"kind": "inbox_item", "id": inbox_item_id, "role": "attachment", "position": position},
        ],
      )
  except Exception as error:
    log.warning("could not record the hunted mail as an arrival", messageId=candidate["messageId"], error=str(error))


async def _history(session: AsyncSession, company_id: str, document_id: str, event_type: str, payload: dict[str, Any]) -> None:
  """Behandlingshistorik, pseudonymous ids only; best effort (a history outage must not undo a filed receipt)."""
  try:
    async with session.begin_nested():
      await append_processing_history_with_session(
        session,
        AppendEventInput(
          company_id=company_id,
          correlation_id=uuid.uuid4(),
          aggregate_type="Document",
          aggregate_id=document_id,
          event_type=event_type,  # type: ignore[arg-type]
          payload=payload,
          actor={"type": "system", "id": "receipt-hunt"},
          occurred_at=dt.datetime.now(dt.UTC),
        ),
      )
  except Exception as err:
    log.warning(f"could not append {event_type}", error=str(err))


async def ingest_mail_candidate(
  session: AsyncSession, company_id: str, user_id: str, candidate: dict[str, Any], receipt_identity: str | None = None
) -> IngestedReceipt | None:
  """Fetch the first usable attachment on a candidate and file it as an inbox item. None when there is nothing to
  store (no attachment, oversized, a duplicate already filed). Never raises for one bad message."""
  attachment_ids: list[str] = candidate.get("attachmentIds") or []
  if not attachment_ids:
    return None
  for index, attachment_id in enumerate(attachment_ids):
    file_key = f"{candidate['messageId']}::{attachment_id}"
    existing = (
      await session.execute(
        text(
          "SELECT id FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND source = 'mail_hunt' AND channel_context->>'mail_file_key' = :k LIMIT 1"
        ),
        {"c": company_id, "k": file_key},
      )
    ).first()
    if existing is not None:
      continue
    try:
      fetched = await mail.fetch_mail_attachment(company_id, candidate["connectionId"], candidate["messageId"], attachment_id)
    except Exception as error:
      log.warning("could not fetch attachment", messageId=candidate["messageId"], error=str(error))
      continue
    if not fetched:
      continue
    data: bytes = fetched["bytes"]
    if len(data) > MAX_ATTACHMENT_BYTES:
      continue

    try:
      async with session.begin_nested():
        outcome = await _file(session, company_id, user_id, candidate, attachment_id, index, fetched, receipt_identity)
      if outcome == "skip":
        continue
      return outcome
    except Exception as error:
      log.warning("could not store hunted receipt", messageId=candidate["messageId"], error=str(error))
      # Magic-byte rejection and the like: try the next attachment.
      continue
  return None


async def _file(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  candidate: dict[str, Any],
  attachment_id: str,
  index: int,
  fetched: dict[str, Any],
  receipt_identity: str | None,
) -> Any:
  data: bytes = fetched["bytes"]
  # The name the search reported beats the one the provider re-derives on fetch.
  names = candidate.get("attachmentNames") or []
  known_name = names[index] if index < len(names) else None
  file_name = known_name if known_name else fetched["filename"]
  document = await document_service.upload_document(
    session,
    user_id,
    company_id,
    {"name": file_name, "buffer": data, "type": sniff_mime_type(data, fetched.get("mimeType") or "", file_name)},
    {"upload_source": "mail_hunt", "dedupeByContent": True},
  )
  document_id = str(document["id"])

  # Content already archived for this company: skip only when an inbox item already carries the document; a document
  # that never passed the inbox gets an item, so a real affärshändelse is not left without underlag routing (BFL 5 kap).
  if document.get("deduplicated"):
    dup = (
      await session.execute(
        text("SELECT id::text FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(:d AS uuid) LIMIT 1"),
        {"c": company_id, "d": document_id},
      )
    ).scalar_one_or_none()
    if dup is not None:
      await _history(
        session,
        company_id,
        document_id,
        "DocumentDuplicateSkipped",
        {"channel": "mail_hunt", "document_id": document_id, "inbox_item_id": dup, "mail_message_id": candidate["messageId"], "reason": "duplicate_content"},
      )
      log.info("skipped duplicate attachment content", messageId=candidate["messageId"], documentId=document_id)
      # Not filed twice, but it did arrive again: "Kom även via".
      await _record_hunt_arrival(session, company_id, candidate, position=index, document_id=document_id, inbox_item_id=dup)
      return "skip"

  # upload_document announced the document, and the extraction it runs has read the amount, date and vendor: copied
  # onto the item, it lets the matcher pair the receipt on its amount.
  extracted = (
    await session.execute(text("SELECT extracted_data FROM document_attachments WHERE id = CAST(:d AS uuid)"), {"d": document_id})
  ).scalar_one_or_none()
  matched_supplier_id = await match_supplier_id(session, company_id, supplier_identity_from(extracted.get("supplier"))) if extracted else None

  context = _channel_context(candidate, attachment_id)
  if receipt_identity:
    context["receipt_identity"] = receipt_identity
  inserted = await insert_rows(
    session,
    "invoice_inbox_items",
    {
      "company_id": company_id,
      "user_id": user_id,
      "document_id": document_id,
      "source": "mail_hunt",
      "status": "received",
      "email_from": candidate.get("from"),
      "email_subject": candidate.get("subject"),
      "email_received_at": candidate.get("receivedAt"),
      "extracted_data": extracted,
      "extraction_skipped": extracted is None,
      "matched_supplier_id": matched_supplier_id,
      "channel_context": context,
    },
    returning="id",
  )
  if inserted.error is not None:
    # 23505 is the partial unique index doing its job: another run got there first.
    if pg_error_code(inserted.error) == "23505":
      return None
    raise RuntimeError(pg_error_message(inserted.error))
  inbox_item_id = str(inserted.rows[0]["id"])
  await _history(
    session,
    company_id,
    document_id,
    "DocumentIngested",
    {
      "channel": "mail_hunt",
      "document_id": document_id,
      "inbox_item_id": inbox_item_id,
      "mime_type": document.get("mime_type"),
      "size_bytes": len(data),
    },
  )
  await _record_hunt_arrival(session, company_id, candidate, position=index, document_id=document_id, inbox_item_id=inbox_item_id)
  return {"documentId": document_id, "inboxItemId": inbox_item_id, "fileName": file_name, "mailbox": candidate.get("mailbox")}
