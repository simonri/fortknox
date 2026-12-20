"""One document, one inbox item (port of src/lib/documents/queued-inbox-item.ts).

Two writers file inbox items for a new document. The door it came through (the MCP upload, the inbox's own upload and
e-mail path) files its item after it has read the document, which takes seconds to minutes. Arkiv reads and classifies
every new document on its own clock and queues a receipt or invoice that has no item yet. A document Arkiv classified
inside the door's reading window got Arkiv's item first and then the door's own: two items for one document.

The door therefore looks before it files: an item already on its document is taken over, the door writing what it
knows on it instead of inserting a second. An item that was handled meanwhile (booked, matched or converted) keeps what
it has, and the door files nothing. A failed read or write leaves the door to file its own item as before: a twin is a
cosmetic fault, a lost upload is not.
"""

import json
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.documents import repository
from api.documents.inbox_item_state import WHERE_INBOX_ITEM_FREE, is_inbox_item_taken

log = create_logger("documents/queued-inbox-item")


class DoorInboxItemFields(TypedDict):
  """What a door writes on the item it files, beside the document: its own insert's columns."""

  status: str
  source: str
  channel_context: dict[str, Any] | None
  extracted_data: dict[str, Any] | None
  extraction_skipped: bool
  matched_supplier_id: str | None
  kind_hint: str | None
  matched_transaction_id: NotRequired[str | None]
  email_from: NotRequired[str | None]
  email_subject: NotRequired[str | None]
  email_received_at: NotRequired[str | None]
  email_body_text: NotRequired[str | None]
  resend_email_id: NotRequired[str | None]
  resend_attachment_id: NotRequired[str | None]
  raw_email_payload: NotRequired[dict[str, Any] | None]
  correlation_id: NotRequired[str | None]
  whatsapp_message_id: NotRequired[str | None]


class QueuedInboxItem(TypedDict):
  id: str
  status: str
  extracted_data: dict[str, Any] | None
  matched_supplier_id: str | None
  matched_transaction_id: str | None
  # True when the door's fields landed on the item; false when it was handled already, or is the door's own.
  adopted: bool


_RETURNED = "id, status, extracted_data, matched_supplier_id, matched_transaction_id"
_JSONB = ("channel_context", "extracted_data", "raw_email_payload")
_UUIDS = ("matched_supplier_id", "matched_transaction_id")
_OPTIONAL = (
  "matched_transaction_id", "email_from", "email_subject", "email_received_at", "email_body_text", "resend_email_id",
  "resend_attachment_id", "raw_email_payload", "correlation_id", "whatsapp_message_id",
)  # fmt: skip


def _as_queued(row: dict[str, Any], adopted: bool) -> QueuedInboxItem:
  def uid(v: Any) -> str | None:
    return str(v) if v is not None else None

  return {
    "id": str(row["id"]),
    "status": row["status"],
    "extracted_data": row.get("extracted_data"),
    "matched_supplier_id": uid(row.get("matched_supplier_id")),
    "matched_transaction_id": uid(row.get("matched_transaction_id")),
    "adopted": adopted,
  }


async def adopt_queued_inbox_item(
  session: AsyncSession, company_id: UUID | str, document_id: str, fields: DoorInboxItemFields, *, own_stamp: str | None = None
) -> QueuedInboxItem | None:
  """The item already filed for `document_id`, taken over with the door's fields; None when there is none (the door
  files its own). `own_stamp` is the door's channel_context.intake_source: an item carrying it is the door's own from
  an earlier attempt of the same upload, answered as it stands so a retry never overwrites a reading a person or agent
  corrected since."""
  try:
    return await _take_over(session, company_id, document_id, fields, own_stamp)
  except PortStub:
    raise
  except Exception as err:
    log.warn("queued inbox item takeover threw; the door files its own", {"documentId": document_id, "error": str(err)})
    return None


async def _take_over(
  session: AsyncSession, company_id: UUID | str, document_id: str, fields: DoorInboxItemFields, own_stamp: str | None
) -> QueuedInboxItem | None:
  found = await repository.fetch(
    session,
    """
      SELECT id, status, extracted_data, matched_supplier_id, matched_transaction_id, created_supplier_invoice_id,
             created_journal_entry_id, channel_context
      FROM invoice_inbox_items
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid)
      ORDER BY created_at ASC
      LIMIT 1
    """,
    {"c": str(company_id), "d": document_id},
  )
  if found.error is not None:
    log.warn("queued inbox item lookup failed; the door files its own", {"documentId": document_id, "error": found.error.get("message")})
    return None
  queued = found.first
  if queued is None:
    return None
  if is_inbox_item_taken(queued):
    return _as_queued(queued, False)
  context = queued.get("channel_context")
  if own_stamp and isinstance(context, dict) and context.get("intake_source") == own_stamp:
    return _as_queued(queued, False)

  values: dict[str, Any] = {
    "status": fields["status"],
    "source": fields["source"],
    "channel_context": fields["channel_context"],
    "extracted_data": fields["extracted_data"],
    "extraction_skipped": fields["extraction_skipped"],
    "matched_supplier_id": fields["matched_supplier_id"],
    "kind_hint": fields["kind_hint"],
  }
  for column in _OPTIONAL:
    values[column] = fields.get(column)
  sets = []
  params: dict[str, Any] = {"id": str(queued["id"]), "c": str(company_id)}
  for column, value in values.items():
    if column in _JSONB:
      sets.append(f"{column} = CAST(:{column} AS jsonb)")
      params[column] = json.dumps(value) if value is not None else None
    elif column in _UUIDS:
      sets.append(f"{column} = CAST(CAST(:{column} AS text) AS uuid)")
      params[column] = value
    elif column == "email_received_at":
      sets.append(f"{column} = CAST(CAST(:{column} AS text) AS timestamptz)")
      params[column] = value
    else:
      sets.append(f"{column} = :{column}")
      params[column] = value
  # Guarded on the open-item predicate, as every write that settles an item: a booking or a match that lands between
  # the read above and this write wins, and the door files nothing.
  updated = await repository.fetch(
    session,
    f"""
      UPDATE invoice_inbox_items SET {", ".join(sets)}
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid){WHERE_INBOX_ITEM_FREE}
      RETURNING {_RETURNED}
    """,
    params,
  )
  if updated.error is not None:
    log.warn(
      "queued inbox item takeover failed; the door files its own",
      {"documentId": document_id, "itemId": str(queued["id"]), "error": updated.error.get("message")},
    )
    return None
  row = updated.first
  return _as_queued(row, True) if row is not None else _as_queued(queued, False)


async def has_queued_or_booked_twin(session: AsyncSession, company_id: UUID | str, doc: dict[str, Any]) -> bool:
  """True when another document of the company carries the same content hash and is booked on a verifikat, or has an
  inbox item of its own (open or consumed). Documents without a hash are never treated as copies. Asked by every
  writer that files an item for a document that has none (Arkiv's routing, putting a removed item back): a
  byte-identical copy beside one that is queued or booked is a double-booking risk."""
  sha = doc.get("sha256_hash")
  if not sha:
    return False
  twins = await repository.fetch(
    session,
    """
      SELECT id, journal_entry_id FROM document_attachments
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND sha256_hash = :h AND id <> CAST(CAST(:id AS text) AS uuid)
      LIMIT 20
    """,
    {"c": str(company_id), "h": sha, "id": str(doc["id"])},
  )
  if twins.error is not None:
    raise RuntimeError(f"duplicate lookup failed: {twins.error.get('message')}")
  if not twins.rows:
    return False
  if any(t["journal_entry_id"] for t in twins.rows):
    return True
  items = await repository.fetch(
    session,
    "SELECT id FROM invoice_inbox_items WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND document_id = ANY(:ids) LIMIT 1",
    {"c": str(company_id), "ids": [t["id"] for t in twins.rows]},
  )
  if items.error is not None:
    raise RuntimeError(f"duplicate lookup failed: {items.error.get('message')}")
  return len(items.rows) > 0
