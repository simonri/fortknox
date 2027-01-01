"""Putting a deleted inbox item back (Senast borttagna), behind the dashboard's routes (/inkorg/items/removed, /inkorg/items/restore)
and the v1 operations inbox-items.list-removed and inbox-items.restore (port of src/lib/operations/inbox-restore.ts, ported early by
agent.api.08).

delete_inbox_item (api.documents.inbox_item_actions) removes the item's row and keeps its document in the archive; the decision row the
deletion writes keeps the row as it was (suggestion_log.removed_item). Nothing else is stored:

- the list is those decision rows, newest first, one per document, minus what cannot be put back any more;
- putting one back inserts the kept row again under its own id, so the primary key lets it happen once and "restored" is the item
  existing;
- its reading, its mail fields, the door it came through, the keys a redelivery is recognised by and its created_at come back as they
  were: nothing is read again, and usage counts the item in the month it always belonged to;
- it comes back open: the bank row it was matched to and Arkiv's routing are not restored, a reading that was in flight is not waited
  for, and the pointer to the WhatsApp message it came in is left out (that row may be gone, its redelivery window closed long ago).

Refused when the item is in the inbox again or its document has another item (one document, one inbox item), when the document sits on a
verifikat or is the underlag of a supplier invoice, an expense claim or a bank transaction, and when a byte-identical copy is queued or
booked. The copy goes with its document, so a document deleted from the archive has nothing left to put back. What a page may promise
before the removal is removal_can_be_put_back (api.documents.inbox_item_state).

The decision rows are read through the ORM, whose company scope answers a non-member nothing, as RLS did. The TS's fallback for a
database without the removed_item column has no counterpart: Fortknox's schema has it."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent
from api.common.invariants.uuid import is_uuid
from api.documents import repository
from api.documents.inbox_item_actions import Outcome, failed, reading_summary
from api.documents.inbox_item_state import with_document_hold
from api.documents.operation_context import OperationContext
from api.documents.queued_inbox_item import has_queued_or_booked_twin
from api.models.platform import SuggestionLog
from api.operations.access import require_company_writer

REMOVED_INBOX_ITEMS_LIMIT: Final = 20
"""How many deleted items the list shows."""

# How many of the newest deletions are read to fill the list: what was put back or taken since is skipped.
_REMOVED_SCAN: Final = 3 * REMOVED_INBOX_ITEMS_LIMIT


def _refuse(code: str, **details: Any) -> Outcome:
  return {"ok": False, "code": f"INBOX_ITEM_RESTORE_{code}", **({"details": details} if details else {})}


@dataclass(frozen=True, slots=True)
class _RemovedRef:
  """A deleted item and the document it carried."""

  item_id: str
  document_id: str


@dataclass(slots=True)
class _RestoreState:
  """What the kept documents say, and why an item cannot be put back, if so."""

  documents: dict[str, dict[str, Any]] = field(default_factory=dict)
  refusals: dict[str, Outcome] = field(default_factory=dict)


class _ReadFailed(Exception):
  """A failed read: an unknown hold never reads as "free to put back"."""

  def __init__(self, error: dict[str, Any]) -> None:
    super().__init__(error.get("message"))
    self.error = error


_DOCUMENTS = """
  SELECT d.id, d.file_name, d.sha256_hash, d.journal_entry_id, CASE WHEN e.id IS NOT NULL THEN jsonb_build_object('status', e.status) END AS entry
  FROM document_attachments d LEFT JOIN journal_entries e ON e.id = d.journal_entry_id
  WHERE d.company_id = :c AND d.id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))
"""

# What holds a document besides a verifikat, in the order it is named.
_LINKED_TO: Final = (("supplier_invoices", "supplier_invoice"), ("expense_claims", "expense_claim"), ("transactions", "bank_transaction"))


async def _rows(session: AsyncSession, sql: str, company_id: UUID, ids: Sequence[str]) -> list[dict[str, Any]]:
  fetched = await repository.fetch(session, sql, {"c": company_id, "ids": list(ids)})
  if fetched.error is not None:
    raise _ReadFailed(fetched.error)
  return fetched.rows


async def _ids(session: AsyncSession, table: str, column: str, company_id: UUID, ids: Sequence[str]) -> set[str]:
  sql = f"SELECT {column} AS id FROM {table} WHERE company_id = :c AND {column} = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))"
  return {str(row["id"]) for row in await _rows(session, sql, company_id, ids)}


async def _read_restore_state(session: AsyncSession, company_id: UUID, refs: Sequence[_RemovedRef]) -> _RestoreState:
  """Where each deleted item's document stands now, for the list (which hides what cannot be put back) and the restore (which refuses
  it): one rule, read for any number of items in six queries."""
  state = _RestoreState()
  if not refs:
    return state
  document_ids = list(dict.fromkeys(ref.document_id for ref in refs))
  documents = await _rows(session, _DOCUMENTS, company_id, document_ids)
  in_inbox = await _ids(session, "invoice_inbox_items", "id", company_id, [ref.item_id for ref in refs])
  queued = await _ids(session, "invoice_inbox_items", "document_id", company_id, document_ids)
  linked = [(await _ids(session, table, "document_id", company_id, document_ids), kind) for table, kind in _LINKED_TO]

  # The verifikat that holds the document and still books it: the inbox's one reading of that link.
  held_by: dict[str, Any] = {}
  for row in documents:
    state.documents[str(row["id"])] = row
    hold = {"journal_entry_id": row["journal_entry_id"], "entry": row["entry"]}
    held_by[str(row["id"])] = with_document_hold({"document_hold": hold})["document_journal_entry_id"]
  for ref in refs:
    # The copy goes with its document, so a missing one was deleted this instant.
    if ref.document_id not in held_by:
      state.refusals[ref.item_id] = _refuse("NOT_FOUND")
    elif ref.item_id in in_inbox or ref.document_id in queued:
      state.refusals[ref.item_id] = _refuse("IN_INBOX")
    elif held_by[ref.document_id]:
      state.refusals[ref.item_id] = _refuse("BOOKED", journal_entry_id=str(held_by[ref.document_id]))
    elif (kind := next((kind for ids, kind in linked if ref.document_id in ids), None)) is not None:
      state.refusals[ref.item_id] = _refuse("LINKED", linked_to=kind)
  return state


def _text(value: Any) -> str | None:
  return value if isinstance(value, str) and value else None


def _record(value: Any) -> dict[str, Any] | None:
  return value if isinstance(value, dict) else None


def _deletions(company_id: UUID) -> Select[Any]:
  """The decisions that kept a deleted item, newest first."""
  columns = (SuggestionLog.created_at, SuggestionLog.actor_type, SuggestionLog.resolved_by, SuggestionLog.document_id, SuggestionLog.removed_item)
  kept = (SuggestionLog.company_id == company_id, SuggestionLog.removed_item.is_not(None))
  return select(*columns).where(*kept).order_by(SuggestionLog.created_at.desc())


async def list_removed_inbox_items(ctx: OperationContext) -> Outcome:
  """listRemovedInboxItems: the deleted items that can still be put back, newest first, at most REMOVED_INBOX_ITEMS_LIMIT: one per
  document (its latest deletion), without the ones that are back in the inbox or whose document something else took since. Read from the
  newest deletions, so a company that put most of them back sees fewer than the limit. A byte-identical copy that is queued or booked is
  only found when the item is put back: the list does not read every file's hash twins."""
  # The latest deletion of each document: an older copy of the same item, or of another item on the same file, is spent.
  latest: list[tuple[_RemovedRef, Mapping[str, Any], dict[str, Any]]] = []
  seen: set[str] = set()
  for row in (await ctx.session.execute(_deletions(ctx.company_id).limit(_REMOVED_SCAN))).mappings():
    item = _record(row["removed_item"]) or {}
    if not item.get("id") or not row["document_id"]:
      continue
    ref = _RemovedRef(item_id=str(item["id"]), document_id=str(row["document_id"]))
    if seen & {ref.document_id, ref.item_id}:
      continue
    seen |= {ref.document_id, ref.item_id}
    latest.append((ref, row, item))

  try:
    state = await _read_restore_state(ctx.session, ctx.company_id, [ref for ref, _, _ in latest])
  except _ReadFailed as err:
    return failed(err.error)
  removed_items = []
  for ref, row, item in latest:
    if ref.item_id in state.refusals:
      continue
    summary = reading_summary(item.get("extracted_data"))
    removed_items.append(
      {
        "inbox_item_id": ref.item_id,
        "document_id": ref.document_id,
        "file_name": state.documents[ref.document_id]["file_name"],
        "vendor_name": summary["vendor_name"],
        "amount": summary["amount"],
        "currency": summary["currency"],
        "email_from": item.get("email_from"),
        "email_subject": item.get("email_subject"),
        "removed_at": row["created_at"],
        "removed_by": {"actor_type": row["actor_type"], "user_id": str(row["resolved_by"]) if row["resolved_by"] else None},
      }
    )
  return {"ok": True, "data": {"removed_items": removed_items[:REMOVED_INBOX_ITEMS_LIMIT]}}


_INSERT = """
  INSERT INTO invoice_inbox_items
    (id, company_id, user_id, document_id, status, source, extracted_data, extraction_skipped, matched_supplier_id, kind_hint, channel_context,
     email_from, email_subject, email_received_at, email_body_text, resend_email_id, resend_attachment_id, raw_email_payload, correlation_id,
     error_message, created_at)
  VALUES
    (CAST(CAST(:id AS text) AS uuid), :c, CAST(CAST(:user_id AS text) AS uuid), CAST(CAST(:document_id AS text) AS uuid), :status, :source,
     CAST(:extracted_data AS jsonb), :extraction_skipped, CAST(CAST(:matched_supplier_id AS text) AS uuid), :kind_hint,
     CAST(:channel_context AS jsonb), :email_from, :email_subject, CAST(CAST(:email_received_at AS text) AS timestamptz), :email_body_text,
     :resend_email_id, :resend_attachment_id, CAST(:raw_email_payload AS jsonb), CAST(CAST(:correlation_id AS text) AS uuid), :error_message,
     COALESCE(CAST(CAST(:created_at AS text) AS timestamptz), now()))
"""
_TEXT_COLUMNS: Final = (
  "kind_hint",
  "email_from",
  "email_subject",
  "email_received_at",
  "email_body_text",
  "resend_email_id",
  "resend_attachment_id",
  "correlation_id",
  "error_message",
  # As it arrived: its place in the list, and the month usage counts it in.
  "created_at",
)
_JSON_COLUMNS: Final = ("extracted_data", "channel_context", "raw_email_payload")


async def restore_inbox_item(ctx: OperationContext, inbox_item_id: UUID | str, *, dry_run: bool = False) -> Outcome:
  """restoreInboxItem: put a deleted inbox item back as it was deleted, once. The id is the item's own (the one its DELETE named).
  Answers INBOX_ITEM_RESTORE_NOT_FOUND when the company has no kept copy under that id; two calls racing past the checks meet on the
  primary key and the second answers INBOX_ITEM_RESTORE_IN_INBOX. A dry run reads and checks; it writes nothing."""
  item_id = str(inbox_item_id)
  if not is_uuid(item_id):
    return _refuse("NOT_FOUND")
  of_item = _deletions(ctx.company_id).where(SuggestionLog.removed_item["id"].astext == item_id).limit(1)
  kept = (await ctx.session.execute(of_item)).mappings().first()
  item = _record(kept["removed_item"]) if kept else None
  if kept is None or item is None or not kept["document_id"]:
    return _refuse("NOT_FOUND")
  document_id = str(kept["document_id"])

  try:
    state = await _read_restore_state(ctx.session, ctx.company_id, [_RemovedRef(item_id, document_id)])
  except _ReadFailed as err:
    return failed(err.error)
  if item_id in state.refusals:
    return state.refusals[item_id]
  document = state.documents[document_id]
  try:
    if await has_queued_or_booked_twin(ctx.session, ctx.company_id, {"id": document_id, "sha256_hash": document["sha256_hash"]}):
      return _refuse("DUPLICATE")
  except Exception as err:
    return failed(err)

  if dry_run:
    summary = reading_summary(item.get("extracted_data"))
    preview = {
      "inbox_item_id": item_id,
      "document_id": document_id,
      "inbox_item_restored": True,
      "file_name": document["file_name"],
      "supplier_name": summary["vendor_name"],
      "amount": summary["amount"],
      "currency": summary["currency"],
      "email_from": _text(item.get("email_from")),
      "email_subject": _text(item.get("email_subject")),
      "removed_at": kept["created_at"],
    }
    return {"ok": True, "dryRun": True, "preview": preview}

  # The insert policy's refusal of a viewer, whom every door has refused before this.
  if (forbidden := await require_company_writer(ctx)) is not None:
    return {"ok": False, "code": forbidden.code, "messageSv": forbidden.message_sv, "details": forbidden.details}

  # A supplier deleted since would refuse the row (its live column would have been cleared).
  matched_supplier_id = _text(item.get("matched_supplier_id"))
  if matched_supplier_id:
    supplier = await repository.fetch(
      ctx.session, "SELECT id FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": matched_supplier_id, "c": ctx.company_id}
    )
    if supplier.error is not None:
      return failed(supplier.error)
    if supplier.first is None:
      matched_supplier_id = None

  records = {name: _record(item.get(name)) for name in _JSON_COLUMNS}
  inserted = await repository.fetch(
    ctx.session,
    _INSERT,
    {
      "id": item_id,
      "c": ctx.company_id,
      "user_id": _text(item.get("user_id")) or str(ctx.user_id),
      "document_id": document_id,
      # Nothing is reading it any more: an item deleted mid-reading comes back as received.
      "status": "error" if item.get("status") == "error" else "received",
      "source": _text(item.get("source")) or "upload",
      "extraction_skipped": item.get("extraction_skipped") is True,
      "matched_supplier_id": matched_supplier_id,
      **{name: _text(item.get(name)) for name in _TEXT_COLUMNS},
      **{name: None if value is None else json.dumps(value, ensure_ascii=False) for name, value in records.items()},
    },
  )
  if inserted.error is not None:
    # Its own id (put back a moment ago) or a key a new delivery of the same mail or e-invoice holds: it is in the inbox.
    return _refuse("IN_INBOX") if inserted.error.get("code") == "23505" else failed(inserted.error)
  ctx.log.info("inbox item restored", {"inbox_item_id": item_id, "document_id": document_id, "removed_at": str(kept["created_at"])})
  # Open again: match on arrival looks in the bank for its payment.
  await agent.propose_bank_match_for_inbox_item(ctx.session, ctx.company_id, item_id, ctx.log)
  return {"ok": True, "data": {"id": item_id, "document_id": document_id, "restored": True}}
