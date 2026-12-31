"""What has happened to a company's documents, as one list (port of src/lib/arkiv/history.ts): arrivals, reads, types set
and changed, admissions, what the brain did, questions asked over a channel, replacements. Read from the logs that
already exist; nothing new is written for it.

Who did what comes from the log that knows: the audit trigger on document_attachments records the uploader as the actor
of every later write to the row, so a read by the pipeline would show as a person. Reads are therefore always Arkiv's,
and a type set or changed is taken from document_classifications, whose decided_by says whether the model or a person
chose it. The structured archives (bank responses, XML payloads) are files, never documents: they are kept out here as
the list keeps them out."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.documents.read.types import STRUCTURED_MIME_TYPES

type HistoryEventKind = Literal[
  "ingested", "duplicate", "read", "typed", "retyped", "admitted", "discarded", "extracted", "derived", "asked", "replaced", "deleted", "unknown"
]
type HistoryActorKind = Literal["user", "api_key", "service_account", "agent", "system", "arkiv"]


class HistoryActor(TypedDict):
  kind: HistoryActorKind
  label: str | None
  # For a key or a service account, the person it acted for (the key's owner, the sponsor).
  user_id: NotRequired[str | None]


class HistoryDocument(TypedDict):
  id: str
  file_name: str


class HistoryEvent(TypedDict):
  id: str
  at: datetime
  kind: HistoryEventKind
  actor: HistoryActor
  document: HistoryDocument | None
  detail: str | None


PROCESSING_EVENTS = ("DocumentDuplicateSkipped", "ChannelQuestionAsked", "ChannelQuestionAnswered", "TransactionDocumentReplaced")

_PROCESSING_KINDS: dict[str, HistoryEventKind] = {
  "DocumentDuplicateSkipped": "duplicate",
  "ChannelQuestionAsked": "asked",
  "ChannelQuestionAnswered": "asked",
  "TransactionDocumentReplaced": "replaced",
}
_ACTIVITY_KINDS: dict[str, HistoryEventKind] = {"extract": "extracted", "derive": "derived", "ask": "asked", "read": "read"}


def _arkiv() -> HistoryActor:
  return {"kind": "arkiv", "label": None}


def _key_kind(actor_type: str | None) -> Literal["api_key", "service_account"] | None:
  """A key's kind as the log names it: a service account's key, or a person's (an OAuth connection is one)."""
  if actor_type == "service_account":
    return "service_account"
  return "api_key" if actor_type in ("api_key", "mcp_oauth") else None


def _person_or_system(row: Mapping[str, Any]) -> HistoryActor:
  user_id = str(row["user_id"]) if row["user_id"] else None
  if key := _key_kind(row["actor_type"]):
    return {"kind": key, "label": row["actor_label"], "user_id": user_id}
  return {"kind": "user", "label": row["actor_label"]} if user_id else {"kind": "system", "label": None}


def _audit_event(row: Mapping[str, Any]) -> tuple[HistoryEventKind, HistoryActor] | None:
  """The audit rows that are events: arrived, removed, admitted or discarded, read. A type change is not one here (see
  document_classifications)."""
  if row["action"] == "INSERT":
    return "ingested", _person_or_system(row)
  if row["action"] == "DELETE":
    return "deleted", _person_or_system(row)
  if row["action"] != "UPDATE":
    return None
  before, after = row["old_state"] or {}, row["new_state"] or {}
  if before.get("admission_state") != after.get("admission_state"):
    kind = after.get("admission_state")
    if kind not in ("admitted", "discarded"):
      return None
    # The classifier admits in the same write that sets the type; a person answers admission alone.
    return kind, _arkiv() if before.get("doc_type") != after.get("doc_type") else _person_or_system(row)
  if not before.get("pages_read_at") and after.get("pages_read_at") and not after.get("read_error"):
    return "read", _arkiv()
  return None


def _mime_of(row: Mapping[str, Any]) -> str | None:
  for state in (row["new_state"], row["old_state"]):
    if (mime := (state or {}).get("mime_type")) is not None:
      return mime if isinstance(mime, str) else None
  return None


async def list_archive_history(session: AsyncSession, company_id: UUID | str, limit: int = 200) -> list[HistoryEvent]:
  """The newest `limit` events. The caller has established the company: the audit log is not a member's own to read."""
  audit = await repository.document_audit_rows(session, company_id, limit * 4)
  processing = await repository.processing_rows(session, company_id, PROCESSING_EVENTS, limit)
  activities = await repository.activity_rows(session, company_id, limit)
  classifications = await repository.classification_rows(session, company_id, limit)

  events: list[HistoryEvent] = []
  document_ids: dict[str, None] = {}
  # The trigger writes one DELETE row per stored version of the file; a person removed one document.
  deleted: set[tuple[str, datetime]] = set()

  def add(id_: str, at: datetime, kind: HistoryEventKind, actor: HistoryActor, document_id: Any, *, file_name: str = "", detail: str | None = None) -> None:
    document: HistoryDocument | None = {"id": str(document_id), "file_name": file_name} if document_id else None
    events.append({"id": id_, "at": at, "kind": kind, "actor": actor, "document": document, "detail": detail})

  for row in audit:
    if _mime_of(row) in STRUCTURED_MIME_TYPES:
      continue
    event = _audit_event(row)
    if event is None:
      continue
    kind, actor = event
    if row["record_id"]:
      document_ids[str(row["record_id"])] = None
    # A deleted row has no new state: its name is in the old one.
    name = ((row["old_state"] if row["action"] == "DELETE" else row["new_state"]) or {}).get("file_name")
    if kind == "deleted" and row["record_id"]:
      removal = (str(row["record_id"]), row["created_at"].replace(second=0, microsecond=0))
      if removal in deleted:
        continue
      deleted.add(removal)
    add(f"audit:{row['id']}", row["created_at"], kind, actor, row["record_id"], file_name=name if isinstance(name, str) else "")

  # Oldest first per document: the first type is "typed", every later one "retyped".
  typed_before: set[str] = set()
  for row in sorted(classifications, key=lambda r: r["created_at"]):
    document_id = str(row["document_id"])
    document_ids[document_id] = None
    by_person = row["decided_by"] == "human"
    add(
      f"cls:{row['id']}",
      row["created_at"],
      "retyped" if document_id in typed_before else "typed",
      {"kind": "user", "label": None} if by_person else _arkiv(),
      document_id,
      detail=row["doc_type"],
    )
    typed_before.add(document_id)

  for row in processing:
    payload_id = (row["payload"] or {}).get("document_id")
    document_id = str(row["aggregate_id"]) if row["aggregate_id"] else (payload_id if isinstance(payload_id, str) else None)
    if document_id:
      document_ids[document_id] = None
    who = row["actor"] or {}
    label = who.get("label") if who.get("label") is not None else who.get("id")
    kind_of_actor: HistoryActorKind = "user" if who.get("type") == "user" else (_key_kind(who.get("type")) or "system")
    add(f"ph:{row['event_id']}", row["occurred_at"], _PROCESSING_KINDS.get(row["event_type"], "unknown"), {"kind": kind_of_actor, "label": label}, document_id)

  for row in activities:
    if row["document_id"]:
      document_ids[str(row["document_id"])] = None
    add(f"act:{row['id']}", row["started_at"], _ACTIVITY_KINDS.get(row["kind"], "unknown"), _arkiv(), row["document_id"])

  # File names, and the mime type that says whether the row is a document at all. A removed document is gone from the
  # table: its name comes from the audit rows, and its earlier events borrow it, so the list never shows a bare id.
  names: dict[str, str] = {}
  for e in events:
    if e["document"] and e["document"]["file_name"]:
      names.setdefault(e["document"]["id"], e["document"]["file_name"])
  structured: set[str] = set()
  for d in await repository.history_documents(session, list(document_ids)):
    names[str(d["id"])] = d["file_name"]
    if d["mime_type"] in STRUCTURED_MIME_TYPES:
      structured.add(str(d["id"]))
  for e in events:
    if e["document"] and not e["document"]["file_name"]:
      e["document"]["file_name"] = names.get(e["document"]["id"], "")

  shown = [e for e in events if e["document"] is None or e["document"]["id"] not in structured]
  return sorted(shown, key=lambda e: e["at"], reverse=True)[:limit]
