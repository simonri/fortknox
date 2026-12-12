"""Documents in the archive that are attached to nothing (port of src/lib/documents/unlinked-documents.ts, ported
early by documents.api.01).

A `document_attachments` row is reachable from eleven places: a journal entry (its own `journal_entry_id`), a bank
transaction, a receipt, an inbox item, a supplier invoice, an invoice delivery, an invoice attachment, an invoice's
underlag, an inbound Peppol document, an årsredovisning submission and a ROT/RUT payout request. A row referenced by
none of them is stored, retained for seven years under BFL, and connected to no bookkeeping at all.

The mime allow-list is the whole design: the archived PSD2 bank-API responses (`application/json`) are unlinked BY
DESIGN, and putting them on an attention surface would hand an agent thousands of items it must not action. An
allow-list of what an underlag can be keeps a new machine-payload format out by default.
"""

from dataclasses import dataclass, field
from typing import TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import repository

# Mime types a bookkeeping underlag can plausibly be: something a human could open and read as a receipt or an
# invoice. Everything else on this surface is a machine payload that is unlinked by design.
UNDERLAG_MIME_TYPES: tuple[str, ...] = ("application/pdf", "image/png", "image/jpeg", "image/heic", "image/webp", "image/tiff")

# The candidate scan is bounded. In the TS the bound was set by URL length (each candidate id went back through ten
# PostgREST `.in()` lookups); the same cap is kept, and when it is hit `capped` says so and `count` is a floor.
UNLINKED_DOCUMENT_SCAN_CAP = 300


class UnlinkedDocument(TypedDict):
  id: str
  file_name: str
  mime_type: str | None
  file_size_bytes: int | None
  upload_source: str | None
  created_at: str


@dataclass(frozen=True, slots=True)
class UnlinkedDocumentsResult:
  documents: list[UnlinkedDocument] = field(default_factory=list)
  count: int = 0
  capped: bool = False


# The ten tables that can claim a document, as (table, column). `journal_entry_id` is deliberately absent: it lives
# on the document row itself and is already excluded by the candidate filter.
REFERENCING_COLUMNS: tuple[tuple[str, str], ...] = (
  ("transactions", "document_id"),
  ("receipts", "document_id"),
  ("invoice_inbox_items", "document_id"),
  ("supplier_invoices", "document_id"),
  ("invoice_deliveries", "document_attachment_id"),
  ("invoice_attachments", "document_id"),
  # Underlag a customer invoice rests on (accounted#42): filed, not waiting for a verifikat.
  ("invoice_underlag", "document_id"),
  ("peppol_inbound_documents", "xml_document_id"),
  ("arsredovisning_submissions", "dokument_id"),
  ("rot_rut_payout_requests", "file_document_id"),
)


async def referenced_ids(session: AsyncSession, table: str, column: str, ids: list[str]) -> set[str]:
  """The candidate ids one referencing table claims. A failing lookup claims nothing, which can only ever ADD a row
  to the list; dropping the whole category on one bad table would hide real work. Like the TS's lookup, it is not
  scoped to the company: the candidate ids already are."""
  fetched = await repository.fetch(session, f"SELECT CAST({column} AS text) AS ref FROM {table} WHERE {column} = ANY(CAST(:ids AS uuid[]))", {"ids": ids})
  return {r["ref"] for r in fetched.rows if r["ref"]}


async def fetch_unlinked_documents(session: AsyncSession, company_id: UUID | str, *, limit: int | None = None) -> UnlinkedDocumentsResult:
  """Underlag-shaped documents in this company's archive that nothing references. Two passes: the column filter is
  the cheap part, and the eight reference lookups settle it for the candidates that survived. They run only when
  there are candidates, so a company with none costs exactly one query."""
  cap = limit if limit is not None else UNLINKED_DOCUMENT_SCAN_CAP
  fetched = await repository.fetch(
    session,
    """
      SELECT CAST(id AS text) AS id, file_name, mime_type, file_size_bytes, upload_source,
             (to_json(created_at AT TIME ZONE 'UTC') #>> '{}') || '+00:00' AS created_at
      FROM document_attachments
      WHERE company_id = :c AND journal_entry_id IS NULL AND is_current_version IS NOT FALSE AND mime_type = ANY(:mimes)
      ORDER BY created_at DESC
      LIMIT :n
    """,
    {"c": str(company_id), "mimes": list(UNDERLAG_MIME_TYPES), "n": cap},
  )
  # A failed read answered `{ data: null }`, which the TS read as no candidates.
  rows: list[UnlinkedDocument] = fetched.rows  # type: ignore[assignment]
  if not rows:
    return UnlinkedDocumentsResult()

  ids = [r["id"] for r in rows]
  referenced: set[str] = set()
  for table, column in REFERENCING_COLUMNS:
    referenced |= await referenced_ids(session, table, column, ids)

  documents = [r for r in rows if r["id"] not in referenced]
  return UnlinkedDocumentsResult(documents=documents, count=len(documents), capped=len(rows) >= cap)
