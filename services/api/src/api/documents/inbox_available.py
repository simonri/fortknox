"""Port of src/lib/documents/inbox-available.ts: the inbox documents that can be attached as underlag to a verifikat.

The inbox item is open (no supplier invoice, no verifikat, no bank row, not in Arkiv), it has a file, and that file is
the current version, on no verifikat yet and pinned to no bank row (a booking that pinned it and never finished still
holds it). Re-pointing a linked document is forbidden (BFL 7 kap), so those are left out and the DB immutability
trigger is the backstop. `invoice_inbox_items` is a core table: without the invoice-inbox extension it is empty and
this reads nothing.
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import repository

# How many documents the picker lists.
AVAILABLE_LIMIT = 100
# How many open items are read to find them: items whose file is taken or superseded are dropped after the read, so
# reading only the first 100 would hide older available ones behind them.
ITEM_SCAN = 500
# Ids per `in` filter.
IN_CLAUSE_CHUNK = 150


@dataclass(frozen=True, slots=True)
class AvailableInboxDocsRead:
  """`{ data, error: null }`, or `{ data: null, error, stage }` naming the read that failed."""

  data: list[dict[str, Any]] | None
  error: Any = None
  stage: Literal["items", "documents", "pins"] | None = None


def _dig(value: Any, *keys: str) -> Any:
  for key in keys:
    if not isinstance(value, dict):
      return None
    value = value.get(key)
  return value


def _chunks(ids: list[str]) -> list[list[str]]:
  return [ids[i : i + IN_CLAUSE_CHUNK] for i in range(0, len(ids), IN_CLAUSE_CHUNK)]


async def read_available_inbox_docs(session: AsyncSession, company_id: UUID | str, inbox_item_id: str | None = None) -> AvailableInboxDocsRead:
  """The newest 100 available inbox documents (GET /documents/inbox-available, InboxDocumentPicker), found among the
  newest 500 open items, or the one inbox item `inbox_item_id` names when it is available (the booking screen's found
  receipt)."""
  # whereInboxItemOpen (inbox-item-state.ts): free (no supplier invoice, verifikat or bank row) and not in Arkiv.
  only_item = " AND id = CAST(CAST(:item AS text) AS uuid)" if inbox_item_id else ""
  items = await repository.fetch(
    session,
    f"""
      SELECT id, document_id, source, created_at, extracted_data FROM invoice_inbox_items
      WHERE company_id = :c AND document_id IS NOT NULL AND created_supplier_invoice_id IS NULL
        AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL AND routed_to_arkiv_at IS NULL{only_item}
      ORDER BY created_at DESC
      LIMIT :scan
    """,
    {"c": company_id, "scan": ITEM_SCAN, **({"item": inbox_item_id} if inbox_item_id else {})},
  )
  if items.error is not None:
    return AvailableInboxDocsRead(None, items.error, "items")

  rows = items.rows
  doc_ids = [str(r["document_id"]) for r in rows if r["document_id"]]
  if not doc_ids:
    return AvailableInboxDocsRead([])

  # Read in chunks: a long id list would overrun the request's URL.
  doc_by_id: dict[str, dict[str, Any]] = {}
  for ids in _chunks(doc_ids):
    docs = await repository.fetch(
      session,
      """
        SELECT id, file_name, mime_type, file_size_bytes, journal_entry_id, is_current_version FROM document_attachments
        WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NULL AND is_current_version = true
      """,
      {"c": company_id, "ids": ids},
    )
    if docs.error is not None:
      return AvailableInboxDocsRead(None, docs.error, "documents")
    for d in docs.rows:
      doc_by_id[str(d["id"])] = d

  # A document pinned to a bank row is that row's underlag already.
  for ids in _chunks(list(doc_by_id)):
    pinned = await repository.fetch(
      session,
      "SELECT document_id FROM transactions WHERE company_id = :c AND document_id = ANY(CAST(:ids AS uuid[]))",
      {"c": company_id, "ids": ids},
    )
    if pinned.error is not None:
      return AvailableInboxDocsRead(None, pinned.error, "pins")
    for row in pinned.rows:
      if row["document_id"]:
        doc_by_id.pop(str(row["document_id"]), None)

  data: list[dict[str, Any]] = []
  for row in rows:
    doc = doc_by_id.get(str(row["document_id"])) if row["document_id"] else None
    if doc is None:
      continue
    ex = row["extracted_data"]
    currency = _dig(ex, "invoice", "currency")
    data.append(
      {
        "inbox_item_id": row["id"],
        "document_id": doc["id"],
        "file_name": doc["file_name"],
        "mime_type": doc["mime_type"],
        "file_size_bytes": doc["file_size_bytes"],
        "source": row["source"],
        "created_at": row["created_at"],
        "supplier_name": _dig(ex, "supplier", "name"),
        "amount": _dig(ex, "totals", "total"),
        "currency": currency if currency is not None else "SEK",
        "invoice_date": _dig(ex, "invoice", "invoiceDate"),
      }
    )
  return AvailableInboxDocsRead(data[:AVAILABLE_LIMIT])
