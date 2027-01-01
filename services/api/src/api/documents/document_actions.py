"""What a user can do to the company's document archive (document_attachments) outside the upload and link flows
(port of src/lib/documents/document-actions.ts): list it, read one document's metadata, and delete an unlinked one.
One implementation behind the dashboard route (DELETE /documents/{id}), the v1 operations and any MCP tool
(lib/operations/documents.ts), so every door applies the same rule:

  - a document linked to a verifikat (journal_entry_id or journal_entry_line_id set, whatever the entry's status;
    can_delete_document) is räkenskapsinformation under BFL 7 kap 2 § and is never deleted; the DB trigger
    block_document_deletion() is the backstop, deleteDocument() the application check. Correcting one means a new
    version, never a delete.
  - a document another registered record holds (a supplier invoice or an utlägg with it as underlag, a booked inbox
    item with it as its file or received Peppol XML, a bank transaction) is refused too, each with its own code
    (document_delete_refusal, api.documents.deletion).

Reads return metadata, never the file bytes (GET .../download). The page text, the reading, the links and the
arrivals come only when asked for (include, lib/documents/read/document-detail.ts).

A dry run reads and checks; it writes nothing.

Outcomes are the TS OperationOutcome objects as dicts: `{ok: True, data}`, `{ok: True, dryRun: True, preview}`, or
`{ok: False, code, details?, messageSv?, error?}`. Each statement runs through `repository.fetch` (a savepoint), so a
failed read answers its failure the way PostgREST's `{error}` did and the caller's transaction carries on.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, TypedDict

from api.bookkeeping import service as bookkeeping
from api.common.dates import _iso_from_days
from api.common.invariants.uuid import is_uuid
from api.common.pdf.number_text import js_date_parse_ms
from api.documents import repository
from api.documents.deletion import can_delete_document, document_delete_refusal, inbox_items_left_empty, read_document_delete_pins
from api.documents.locked_period import fill_type_from_classification, where_effective_type
from api.documents.operation_context import OperationContext
from api.public_v1 import service as public_v1

type Outcome = dict[str, Any]

NOT_FOUND: Outcome = {"ok": False, "code": "DOC_NOT_FOUND"}


def failed(error: Any) -> Outcome:
  return {"ok": False, "code": "UNKNOWN_ERROR", "error": error}


# The columns of DocumentRow.
_COLUMNS = (
  "id, file_name, mime_type, file_size_bytes, sha256_hash, version, is_current_version, upload_source, journal_entry_id, journal_entry_line_id,"
  + " created_at, doc_type"
)


def to_public(row: dict[str, Any]) -> dict[str, Any]:
  """DocumentPublic."""
  return {
    "document_id": row["id"],
    "file_name": row["file_name"],
    "mime_type": row.get("mime_type"),
    "file_size_bytes": row.get("file_size_bytes"),
    "sha256_hash": row["sha256_hash"],
    "version": row["version"],
    "is_current_version": row.get("is_current_version") is True,
    "upload_source": row.get("upload_source"),
    "linked": row.get("journal_entry_id") is not None,
    "journal_entry_id": row.get("journal_entry_id"),
    "journal_entry_line_id": row.get("journal_entry_line_id"),
    "created_at": row["created_at"],
    # The type readers show (api.documents.locked_period); None while it has none.
    "doc_type": row.get("doc_type"),
  }


# read/document-detail.ts readDocumentDetail(session, company_id, document, options): the opt-in parts of one document's
# read (documents.api.05). Injected by the caller, as the TS did: it reads Arkiv's pages and flag, which the ledger
# kernel may not import.
type ReadDocumentDetail = Callable[[Any, str, dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]


class DocumentDetailRequest(TypedDict, total=False):
  """The opt-in parts of one document's read (lib/documents/read/document-detail.ts). read_detail is required whenever
  include names a part."""

  include: Sequence[str]
  from_page: int
  max_chars: int
  read_detail: ReadDocumentDetail


class ListDocumentsFilters(TypedDict, total=False):
  linked: Literal["true", "false"]
  journal_entry_id: str
  uploaded_from: str
  uploaded_to: str
  current_only: Literal["true", "false"]
  # Only the documents of these types, by the type readers show (where_effective_type); None: only the ones with none.
  # Absent: all.
  types: Sequence[str] | None
  cursor: str
  limit: int


def next_day(day: str) -> str:
  """The day after a YYYY-MM-DD date, for an exclusive upper bound: `new Date(`${day}T00:00:00Z`)` plus one UTC day,
  `toISOString().slice(0, 10)`. V8's parse rolls an impossible day over ('2026-02-30' gives '2026-03-03'); a date it
  does not parse, or a result past the time value range, raises (ValueError) where `toISOString()` threw."""
  ms = js_date_parse_ms(f"{day}T00:00:00Z")
  if ms is None:
    raise ValueError("Invalid time value")
  ms += 86_400_000
  if abs(ms) > 8_640_000_000_000_000:
    raise ValueError("Invalid time value")
  return _iso_from_days(ms // 86_400_000)


def cursor_row(row: dict[str, Any]) -> dict[str, str]:
  """The (created_at, id) boundary as PostgREST handed it to encodeDefaultCursor: ISO text (microseconds kept, so the
  keyset predicate lands on the same row) and the id's string."""
  created_at = row["created_at"]
  return {"created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at), "id": str(row["id"])}


def keyset_before(decoded: dict[str, str] | None, params: dict[str, Any]) -> str:
  """`.or(created_at.lt.<ts>,and(created_at.eq.<ts>,id.lt.<id>))`: the rows after the cursor, newest first."""
  if decoded is None:
    return ""
  params["cursor_ts"] = decoded["ts"]
  params["cursor_id"] = decoded["id"]
  ts = "CAST(CAST(:cursor_ts AS text) AS timestamptz)"
  return f" AND (created_at < {ts} OR (created_at = {ts} AND id < CAST(CAST(:cursor_id AS text) AS uuid)))"


async def list_documents_page(ctx: OperationContext, filters: ListDocumentsFilters) -> Outcome:
  """One page of documents, newest upload first, keyset on (created_at, id) descending. Current versions only unless
  current_only=false (the dashboard list's default). A cursor that does not decode starts over."""
  limit = filters.get("limit")
  limit = 50 if limit is None else limit
  decoded = public_v1.decode_default_cursor(filters.get("cursor"))
  params: dict[str, Any] = {"c": ctx.company_id, "n": limit + 1}
  where = "company_id = :c"
  if filters.get("current_only") != "false":
    where += " AND is_current_version = true"
  if filters.get("linked") == "true":
    where += " AND journal_entry_id IS NOT NULL"
  if filters.get("linked") == "false":
    where += " AND journal_entry_id IS NULL"
  if filters.get("journal_entry_id"):
    where += " AND journal_entry_id = CAST(CAST(:je AS text) AS uuid)"
    params["je"] = filters["journal_entry_id"]
  if filters.get("uploaded_from"):
    where += " AND created_at >= CAST(CAST(:from_ts AS text) AS timestamptz)"
    params["from_ts"] = f"{filters['uploaded_from']}T00:00:00Z"
  if filters.get("uploaded_to"):
    where += " AND created_at < CAST(CAST(:to_ts AS text) AS timestamptz)"
    params["to_ts"] = f"{next_day(filters['uploaded_to'])}T00:00:00Z"
  if "types" in filters:
    types = filters["types"]
    where += where_effective_type(None if types is None else list(types), params)
  where += keyset_before(decoded, params)
  fetched = await repository.fetch(ctx.session, f"SELECT {_COLUMNS} FROM document_attachments WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :n", params)
  if fetched.error is not None:
    return failed(fetched.error)
  rows = fetched.rows
  page = rows[:limit]
  last = page[-1] if page else None
  # A booked document typed after its period closed keeps the type on its classification. Strict: a page whose type
  # failed to read would contradict its own doc_type filter.
  try:
    await fill_type_from_classification(ctx.session, page, strict=True)
  except Exception as e:
    return failed(e)
  return {
    "ok": True,
    "data": {
      "documents": [to_public(r) for r in page],
      "next_cursor": public_v1.encode_default_cursor(cursor_row(last)) if len(rows) > limit and last is not None else None,
    },
  }


async def get_document_metadata(ctx: OperationContext, document_id: str, request: DocumentDetailRequest | None = None) -> Outcome:
  """One document's metadata, with what holds it: the bank transactions it is pinned to and the inbox item it arrived
  through. Enough to decide whether it may be deleted or detached without fetching the file. The parts `request`
  includes are read by its read_detail and spread over the answer."""
  request = request or {}
  if not is_uuid(document_id):
    return NOT_FOUND
  fetched = await repository.fetch(
    ctx.session,
    f"""
      SELECT {_COLUMNS}, original_id, superseded_by_id, digitization_date, page_count, pages_read_at, read_error,
        admission_state, extracted_data, extracted_at, extraction_model
      FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :c
    """,
    {"id": document_id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return failed(fetched.error)
  row = fetched.first
  if row is None:
    return NOT_FOUND
  # The type the list shows, read the same way (the reading below names it too).
  try:
    await fill_type_from_classification(ctx.session, [row], strict=True)
  except Exception as e:
    return failed(e)

  txs = await repository.fetch(
    ctx.session, "SELECT id FROM transactions WHERE company_id = :c AND document_id = CAST(:id AS uuid)", {"id": document_id, "c": ctx.company_id}
  )
  inbox = await repository.fetch(
    ctx.session,
    "SELECT id FROM invoice_inbox_items WHERE company_id = :c AND document_id = CAST(:id AS uuid) LIMIT 1",
    {"id": document_id, "c": ctx.company_id},
  )
  if txs.error is not None:
    return failed(txs.error)
  if inbox.error is not None:
    return failed(inbox.error)

  detail: dict[str, Any] = {}
  include = request.get("include")
  read_detail = request.get("read_detail")
  if include and read_detail is not None:
    try:
      detail = await read_detail(
        ctx.session,
        ctx.company_id,
        {
          "id": row["id"],
          "original_id": row.get("original_id"),
          "mime_type": row.get("mime_type"),
          "page_count": row.get("page_count"),
          "pages_read_at": row.get("pages_read_at"),
          "read_error": row.get("read_error"),
          "doc_type": row.get("doc_type"),
          "admission_state": row.get("admission_state"),
          "extracted_data": row.get("extracted_data"),
          "extracted_at": row.get("extracted_at"),
          "extraction_model": row.get("extraction_model"),
          "journal_entry_id": row.get("journal_entry_id"),
          "journal_entry_line_id": row.get("journal_entry_line_id"),
        },
        {
          "include": include,
          "from_page": request.get("from_page"),
          "max_chars": request.get("max_chars"),
          "to_request": bookkeeping.to_same_origin_storage_request,
          "hints": {"file": "the file (GET /documents/{id}/download)"},
        },
      )
    except Exception as e:
      return failed(e)

  return {
    "ok": True,
    "data": {
      **to_public(row),
      "original_id": row.get("original_id"),
      "superseded_by_id": row.get("superseded_by_id"),
      "digitization_date": row.get("digitization_date"),
      "transaction_ids": [t["id"] for t in txs.rows],
      "inbox_item_id": inbox.rows[0]["id"] if inbox.rows else None,
      **detail,
    },
  }


async def remove_document(ctx: OperationContext, document_id: str, *, dry_run: bool = False) -> Outcome:
  """Delete a document nothing holds. The rule is deleteDocument()'s (the dashboard's), document_delete_refusal() in
  api.documents.deletion: a link to a verifikat or one of its lines answers DOC_DELETE_LINKED with the BFL 7 kap 2 §
  explanation; the underlag of a registered supplier invoice or utlägg, the file or received Peppol XML of a booked
  inbox item and a bank transaction's underlag each answer their own code. The dry run reads the same row and pins and
  applies the same rule, and names the inbox items that go with the document (inbox_items_left_empty) so the approver
  sees them."""
  if dry_run:
    # A failed read answers 404, as deleteDocument() does on the commit path.
    fetched = await repository.fetch(
      ctx.session,
      """
        SELECT id, file_name, journal_entry_id, journal_entry_line_id
        FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
      """,
      {"id": document_id, "c": ctx.company_id},
    )
    row = fetched.first
    if fetched.error is not None or row is None:
      return NOT_FOUND
    if not can_delete_document(row):
      return {
        "ok": False,
        "code": "DOC_DELETE_LINKED",
        "details": {"journal_entry_id": row["journal_entry_id"], "journal_entry_line_id": row["journal_entry_line_id"]},
      }
    try:
      pins = await read_document_delete_pins(ctx.session, ctx.company_id, document_id)
    except Exception as e:
      return failed(e)
    refusal = document_delete_refusal(row, pins)
    if refusal is not None:
      return {"ok": False, "code": refusal.code, "details": {"blocked_by": refusal.block}}
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "document_id": row["id"],
        "file_name": row["file_name"],
        "would_delete": True,
        "inbox_item_ids_deleted_too": inbox_items_left_empty(document_id, pins.inbox_items),
      },
    }

  try:
    result = await bookkeeping.delete_document(ctx.session, ctx.company_id, document_id)
  except Exception as e:
    ctx.log.error("document delete failed", e)  # noqa: TRY400 - console.error, as the TS logged it
    return failed(e)
  if not result.get("ok"):
    if result.get("reason") == "not_found":
      return NOT_FOUND
    return {"ok": False, "code": result.get("code"), "messageSv": result.get("message"), "details": {"blocked_by": result.get("block")}}
  document = result["document"]
  return {"ok": True, "data": {"id": document["id"], "file_name": document["file_name"], "deleted": True}}
