"""Arrivals for inbox items filed before arrivals existed (port of src/lib/intake/backfill.ts).

Pure planning: given inbox rows (and the WhatsApp messages and documents they point at) it says which arrivals to
record and what each produced. scripts/backfill-arrivals.ts (documents.script.02) does the reading and the writing.

What a backfilled arrival can know is what the inbox row kept: a mail's sender, subject and text but not the whole
message (Resend's raw copy was never fetched), a WhatsApp caption but never the chat payload (transcripts are purged at
90 days), the archived XML of an e-invoice, the uploaded file itself. Every planned arrival carries
source_meta.backfilled = True and says what is missing.

Rows are dicts with the table's columns; a planned arrival is a dict with record_arrival's input keys plus `key` and
`outputs`, which record_arrival and link_arrival_outputs take as they are.
"""

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, NotRequired, TypedDict

from api.common.js_json import js_to_number
from api.common.zod import js_trim
from api.documents.arrivals import ArrivalActor, ArrivalOriginalRef, ArrivalOutputInput, ArrivalOutputRole, ArrivalSource


class PlannedArrival(TypedDict):
  # company|source|source_ref: the arrival's idempotency key.
  key: str
  company_id: str
  source: ArrivalSource
  source_ref: str
  received_at: str
  sender: dict[str, Any]
  subject: str | None
  message_text: str | None
  fetched_by: ArrivalActor
  source_meta: dict[str, Any]
  original_ref: NotRequired[ArrivalOriginalRef]
  outputs: list[ArrivalOutputInput]


type BackfillSkipReason = Literal[
  "email_without_resend_id",
  "whatsapp_without_message",
  "peppol_without_document_id",
  "mail_hunt_without_message_id",
  "upload_without_document",
  "unknown_source",
]


class BackfillPlan(TypedDict):
  planned: list[PlannedArrival]
  skipped: dict[BackfillSkipReason, int]


def _str(value: Any) -> str | None:
  return value if isinstance(value, str) and len(js_trim(value)) > 0 else None


def _nullish(*values: Any) -> Any:
  """`a ?? b ?? c`: the first value that is not None (the last one otherwise)."""
  return next((v for v in values if v is not None), values[-1])


def _js_number(value: Any) -> float:
  """`Number(value)` for a JSON value."""
  if value is None:
    return 0.0
  if isinstance(value, bool):
    return 1.0 if value else 0.0
  if isinstance(value, int | float):
    return float(value)
  if isinstance(value, str):
    return js_to_number(value)
  return math.nan


def _iso_from_seconds(seconds: float) -> str:
  moment = datetime.fromtimestamp(seconds, UTC)
  return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _doc_ref(doc: Mapping[str, Any] | None) -> ArrivalOriginalRef | None:
  if not doc or not doc.get("storage_path"):
    return None
  return {"path": doc["storage_path"], "sha256": doc.get("sha256_hash"), "mime": doc.get("mime_type"), "size": doc.get("file_size_bytes")}


def _item_outputs(item: Mapping[str, Any], role: ArrivalOutputRole, position: int) -> list[ArrivalOutputInput]:
  outputs: list[ArrivalOutputInput] = []
  if item.get("document_id"):
    outputs.append({"kind": "document", "id": item["document_id"], "role": role, "position": position})
  outputs.append({"kind": "inbox_item", "id": item["id"], "role": role, "position": position})
  return outputs


def plan_arrivals(items: Sequence[Mapping[str, Any]], *, whatsapp: Mapping[str, Mapping[str, Any]], documents: Mapping[str, Mapping[str, Any]]) -> BackfillPlan:
  """planArrivals: the arrivals for a page of inbox items. Items of one delivery (the attachments and body of one mail,
  the attachments of one hunted message) become one arrival; recording is idempotent, so a delivery split across two
  pages ends up as one arrival with every output linked."""
  by_key: dict[str, PlannedArrival] = {}
  skipped: dict[BackfillSkipReason, int] = {}

  def skip(reason: BackfillSkipReason) -> None:
    skipped[reason] = skipped.get(reason, 0) + 1

  # Items per arrival so far: an item's position among its delivery's outputs.
  item_count: dict[str, int] = {}

  def add(arrival: dict[str, Any], outputs: Callable[[int], list[ArrivalOutputInput]]) -> None:
    key = f"{arrival['company_id']}|{arrival['source']}|{arrival['source_ref']}"
    position = item_count.get(key, 0)
    item_count[key] = position + 1
    existing = by_key.get(key)
    if existing:
      existing["outputs"].extend(outputs(position))
      return
    planned: dict[str, Any] = {**arrival, "key": key, "outputs": outputs(position)}
    if planned.get("original_ref") is None:
      planned.pop("original_ref", None)
    by_key[key] = planned  # type: ignore[assignment]

  for item in items:
    ctx = item.get("channel_context") or {}
    source = item.get("source")
    if source == "email":
      if not item.get("resend_email_id"):
        skip("email_without_resend_id")
        continue
      is_body = item.get("resend_attachment_id") is None
      raw = item.get("raw_email_payload")
      add(
        {
          "company_id": item["company_id"],
          "source": "intake_email",
          "source_ref": item["resend_email_id"],
          "received_at": _nullish(item.get("email_received_at"), item["created_at"]),
          "sender": {"from": item.get("email_from")},
          "subject": item.get("email_subject"),
          "message_text": item.get("email_body_text"),
          "fetched_by": {"type": "webhook", "label": "resend-inbound"},
          "source_meta": {
            "backfilled": True,
            "original_missing": "backfilled_without_raw",
            "message_id": _str(raw.get("messageId") if isinstance(raw, dict) else None),
          },
        },
        partial(_item_outputs, item, "body" if is_body else "attachment"),
      )
    elif source == "whatsapp":
      message_id = item.get("whatsapp_message_id")
      message = whatsapp.get(message_id) if message_id else None
      if not message:
        skip("whatsapp_without_message")
        continue
      ref = message.get("wamid") or message["id"]
      payload = message.get("raw_payload")
      ts = _js_number(payload.get("timestamp") if isinstance(payload, dict) and "timestamp" in payload else math.nan)
      add(
        {
          "company_id": item["company_id"],
          "source": "whatsapp",
          "source_ref": ref,
          "received_at": _iso_from_seconds(ts) if math.isfinite(ts) and ts > 0 else message["created_at"],
          "sender": {"phone_link_id": message.get("phone_link_id"), "user_id": item.get("user_id")},
          "subject": None,
          # The caption survives on the item; the transcript is purged at 90 days.
          "message_text": _nullish(_str(ctx.get("caption")), message.get("body_text")),
          "fetched_by": {"type": "webhook", "label": "whatsapp-inbound"},
          "source_meta": {
            "backfilled": True,
            "whatsapp_message_id": message["id"],
            "message_type": message.get("message_type"),
            "media_mime": message.get("media_mime"),
            "original_missing": "chat_transcript_not_kept",
          },
        },
        partial(_item_outputs, item, "attachment"),
      )
    elif source == "peppol":
      provider_id = _str(ctx.get("peppol_document_id"))
      if not provider_id:
        skip("peppol_without_document_id")
        continue
      xml_id = _str(ctx.get("peppol_xml_document_id"))
      xml = documents.get(xml_id) if xml_id else None
      shown: ArrivalOutputRole = "rendering" if item.get("document_id") and xml_id and item["document_id"] != xml_id else "xml"

      def peppol_outputs(
        position: int, item: Mapping[str, Any] = item, xml_id: str | None = xml_id, shown: ArrivalOutputRole = shown
      ) -> list[ArrivalOutputInput]:
        xml_output: list[ArrivalOutputInput] = (
          [{"kind": "document", "id": xml_id, "role": "xml", "position": position}] if xml_id and xml_id != item.get("document_id") else []
        )
        return [*xml_output, *_item_outputs(item, shown, position)]

      add(
        {
          "company_id": item["company_id"],
          "source": "peppol",
          "source_ref": provider_id,
          "received_at": _nullish(item.get("email_received_at"), item["created_at"]),
          "sender": {"name": item.get("email_from"), "endpoint": _str(ctx.get("peppol_sender_endpoint"))},
          "subject": None,
          "message_text": None,
          "fetched_by": {"type": "system", "label": "peppol-inbound"},
          "source_meta": {
            "backfilled": True,
            "provider": _str(ctx.get("peppol_provider")),
            "document_type": _str(ctx.get("peppol_document_type")),
            "xml_document_id": xml_id,
          },
          "original_ref": _doc_ref(xml),
        },
        peppol_outputs,
      )
    elif source == "mail_hunt":
      hunted_id = _str(ctx.get("mail_message_id"))
      if not hunted_id:
        skip("mail_hunt_without_message_id")
        continue
      add(
        {
          "company_id": item["company_id"],
          "source": "mailbox",
          "source_ref": hunted_id,
          "received_at": _nullish(_str(ctx.get("mail_received_at")), item.get("email_received_at"), item["created_at"]),
          "sender": {"from": _nullish(_str(ctx.get("mail_from")), item.get("email_from"))},
          "subject": _nullish(_str(ctx.get("mail_subject")), item.get("email_subject")),
          "message_text": None,
          "fetched_by": {"type": "system", "label": "receipt-hunt"},
          "source_meta": {
            "backfilled": True,
            "provider": _str(ctx.get("mail_provider")),
            "mailbox": _str(ctx.get("mail_mailbox")),
            "original_missing": "hunt_keeps_no_mail_body",
          },
        },
        partial(_item_outputs, item, "attachment"),
      )
    elif source == "upload":
      doc = documents.get(item["document_id"]) if item.get("document_id") else None
      if not doc:
        skip("upload_without_document")
        continue
      # A legacy MCP upload archived with upload_source 'api'; the rest came through the Inkorg.
      upload_source: ArrivalSource = "mcp" if doc.get("upload_source") == "api" else "upload"
      add(
        {
          "company_id": item["company_id"],
          "source": upload_source,
          "source_ref": doc["id"],
          "received_at": item["created_at"],
          "sender": {},
          "subject": None,
          "message_text": None,
          "fetched_by": {"type": "user", "user_id": item["user_id"]} if item.get("user_id") else {"type": "system", "label": "backfill"},
          "source_meta": {"backfilled": True, "document_id": doc["id"], "file_name": doc.get("file_name"), "upload_source": doc.get("upload_source")},
          "original_ref": _doc_ref(doc),
        },
        partial(_item_outputs, item, "attachment"),
      )
    else:
      skip("unknown_source")

  return {"planned": list(by_key.values()), "skipped": skipped}


def document_ids_to_read(items: Sequence[Mapping[str, Any]]) -> list[str]:
  """documentIdsToRead: the document ids a page needs read, uploads and archived Peppol XML."""
  ids: dict[str, None] = {}
  for item in items:
    if item.get("source") == "upload" and item.get("document_id"):
      ids[item["document_id"]] = None
    xml_id = _str((item.get("channel_context") or {}).get("peppol_xml_document_id"))
    if item.get("source") == "peppol" and xml_id:
      ids[xml_id] = None
  return list(ids)


def whatsapp_ids_to_read(items: Sequence[Mapping[str, Any]]) -> list[str]:
  """whatsappIdsToRead: the WhatsApp message ids a page needs read."""
  return list(dict.fromkeys(i["whatsapp_message_id"] for i in items if i.get("source") == "whatsapp" and i.get("whatsapp_message_id")))
