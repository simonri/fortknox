"""Where an inbox item stands, and whether it is still open: the one reading (port of
src/lib/documents/inbox-item-state.ts, ported early by documents.delta.02 for deleteInboxItem's dry run; the web copy is
apps/web/src/lib/documents/inbox-item-state.ts).

Pure: it takes a wire row or a table row alike, so the Inkorg, the Underlag workspace, MCP, v1, the counts and the doors
that refuse a second booking all answer the same. Where an item stands:
  - booked: it became a supplier invoice or a verifikat, its matched transaction is booked with this item's underlag on
    the verifikat, or, matched to nothing, a verifikat holds its document;
  - processing: the reading has not landed yet (seconds);
  - linked: matched to a bank transaction that still needs booking, or whose verifikat does not carry this underlag (a
    person decides);
  - error: the reading failed;
  - needs_action: everything else, waiting for its first decision.
"""

from typing import Any, Literal

type InkorgStage = Literal["needs_action", "processing", "linked", "booked", "error"]

# StageFields: the columns an item's stage is read from (status, matched_transaction_id, created_supplier_invoice_id,
# created_journal_entry_id, matched_transaction_journal_entry_id, underlag_status, document_journal_entry_id,
# routed_to_arkiv_at), any of them absent. Rows are dicts; a missing key reads as the TS's undefined.
type StageFields = dict[str, Any]


def is_underlag_divergent(item: StageFields) -> bool:
  """A booked matched transaction whose verifikat does not carry this item's underlag."""
  return bool(item.get("matched_transaction_journal_entry_id")) and bool(item.get("underlag_status")) and item.get("underlag_status") != "anchored"


def item_stage(item: StageFields) -> InkorgStage:
  if item.get("created_supplier_invoice_id") or item.get("created_journal_entry_id"):
    return "booked"
  if item.get("matched_transaction_journal_entry_id") and not is_underlag_divergent(item):
    return "booked"
  # Matched to a row, its document elsewhere is the mismatch a person decides on, so that stays 'linked'.
  if item.get("document_journal_entry_id") and not item.get("matched_transaction_id"):
    return "booked"
  if item.get("status") == "processing":
    return "processing"
  if item.get("matched_transaction_id"):
    return "linked"
  if item.get("status") == "error":
    return "error"
  return "needs_action"


def is_inbox_item_taken(item: StageFields) -> bool:
  """Something holds the item: a supplier invoice, a verifikat, a bank row, or a verifikat its document sits on. The
  one reading of "consumed" behind the open reading below; nothing but a storno or an unlink gives the item back."""
  return bool(item.get("matched_transaction_id")) or item_stage(item) == "booked"


def is_open_inbox_item(item: StageFields) -> bool:
  """Still waiting in the inbox for its first decision: nothing holds it and Arkiv did not take it. Rows read without
  their document (INBOX_ITEM_DOCUMENT_HOLD) answer from their own columns."""
  return not item.get("routed_to_arkiv_at") and not is_inbox_item_taken(item)


def removal_can_be_put_back(item: StageFields) -> bool:
  """Whether taking the item out of the inbox can be undone (Ångra on the toast, Senast borttagna). The removal keeps a
  copy only of an item that carries a document, and the copy is put back only while nothing holds the item: a bank row
  it is matched to has taken its document as underlag, and a verifikat that holds the document books it. What a row
  cannot show (a supplier invoice or an utlägg on the same document, a byte-identical copy filed since) the restore
  still refuses when it is asked."""
  return bool(item.get("document_id")) and not is_inbox_item_taken(item)


def is_inbox_item_unbooked(item: StageFields) -> bool:
  """Nothing books it yet, a bank row it is matched to included: it can still follow its other half, or be booked."""
  return not item.get("routed_to_arkiv_at") and item_stage(item) != "booked"


# whereInboxItemFree: is_inbox_item_taken as a condition on the item's own columns, reads and guarded writes both.
WHERE_INBOX_ITEM_FREE = " AND created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL"

# whereInboxItemOpen: is_open_inbox_item as a condition on the item's own columns. A read of the document finishes it.
WHERE_INBOX_ITEM_OPEN = WHERE_INBOX_ITEM_FREE + " AND routed_to_arkiv_at IS NULL"

# INBOX_ITEM_DOCUMENT_HOLD, selected with an item (FROM invoice_inbox_items): its document, and the status of the
# verifikat that holds it, as the embed PostgREST answered (null without a document).
INBOX_ITEM_DOCUMENT_HOLD = """
  (
    SELECT jsonb_build_object(
      'journal_entry_id', hold_doc.journal_entry_id,
      'entry', CASE WHEN hold_entry.id IS NULL THEN NULL ELSE jsonb_build_object('status', hold_entry.status) END
    )
    FROM document_attachments hold_doc
    LEFT JOIN journal_entries hold_entry ON hold_entry.id = hold_doc.journal_entry_id
    WHERE hold_doc.id = invoice_inbox_items.document_id
  ) AS document_hold
"""

# A verifikat in one of these no longer books anything: a pointer at one is stale.
SPENT_ENTRY_STATUSES: frozenset[str] = frozenset({"reversed", "cancelled"})


def _one_of(embed: Any) -> Any:
  """A to-one embed, which PostgREST answers as an object or, resolving it another way, a one-element array."""
  if isinstance(embed, list):
    return embed[0] if embed else None
  return embed


def with_document_hold(row: dict[str, Any]) -> dict[str, Any]:
  """The row as the readings above take it: document_journal_entry_id names the verifikat that holds the item's
  document and still books it. A link is permanent, so a document on a reversed verifikat stays there, but nothing books
  the purchase any more and the item is open again."""
  rest = {k: v for k, v in row.items() if k != "document_hold"}
  hold = _one_of(row.get("document_hold"))
  entry = _one_of(hold.get("entry")) if hold else None
  status = entry.get("status") if entry else None
  held = bool(hold and hold.get("journal_entry_id")) and not (status and status in SPENT_ENTRY_STATUSES)
  return {**rest, "document_journal_entry_id": (hold.get("journal_entry_id") if held and hold else None)}


def document_hold_of(row: dict[str, Any]) -> dict[str, Any]:
  """The verifikat the item's document is linked to, as stored (spent or not), and that verifikat's status."""
  hold = _one_of(row.get("document_hold"))
  entry = _one_of(hold.get("entry")) if hold else None
  return {"journal_entry_id": (hold.get("journal_entry_id") if hold else None), "status": (entry.get("status") if entry else None)}
