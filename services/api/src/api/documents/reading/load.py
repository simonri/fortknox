"""Load what is stored about a document and its inbox item, and resolve it into one DocumentReading (resolve.py)
(src/lib/documents/reading/load.ts). Reads only, every query scoped to the company explicitly.

  1. the inbox item: passed in by a caller that already read it, else the newest item carrying the document;
  2. the document row, all columns: a deploy that reaches this code before the model_reading migration must not fail
     the read (the suggestion log reads it the same way);
  3. then: the Peppol archive row of a Peppol item (its UBL-JSON, the Access Point's rendering of the exact XML), the
     document's current Arkiv record, and the matched supplier's card. The TS read these three at once; one session
     runs one statement at a time, so here they run in turn.

Raises on a failed query: callers that return the reading on their own read decide whether a failure fails the read.
Timestamps are read as the text PostgREST served (model_reading.py compares extracted_at as that text).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import repository
from api.documents.reading.assemble import ArkivRecord, SupplierCard
from api.documents.reading.resolve import ReadingDocumentRow, ReadingItemRow, resolve_document_reading
from api.documents.reading.types import DocumentReading
from api.events.pg_timestamptz import postgres_json_timestamptz


class ItemTarget(TypedDict):
  item: ReadingItemRow


class DocumentIdTarget(TypedDict):
  documentId: str


# `{"item": <inbox item row>}` or `{"documentId": <id>}`.
type ReadingTarget = ItemTarget | DocumentIdTarget


@dataclass(frozen=True, slots=True)
class PeppolReader:
  """The Peppol side of the reading: parse the archive row's UBL-JSON and map it as the delivery does. The invoicing
  block owns both (invoices/peppol_inbound_ubl.py parse_ubl_json_document, invoices/peppol_inbox_delivery.py
  peppol_document_to_extraction) and this block may not import it, so the caller passes it in; without it a Peppol
  item is read without its xml source."""

  parse: Callable[[Any], Any]
  to_extraction: Callable[[Any], dict[str, Any]]


_ITEM_COLUMNS = (
  "id, document_id, source, extracted_data, extraction_skipped, kind_hint, channel_context, email_from,"
  + " (to_json(email_received_at AT TIME ZONE 'UTC') #>> '{}') || '+00:00' AS email_received_at, matched_supplier_id"
)


def _fail(what: str, error: dict[str, Any]) -> RuntimeError:
  return RuntimeError(f"document reading: {what} failed: {error.get('message')}")


def _text(value: Any) -> Any:
  """A uuid as its string and a timestamp as PostgREST serialised it, for a row a caller read on its own."""
  if isinstance(value, UUID):
    return str(value)
  if isinstance(value, datetime):
    return postgres_json_timestamptz(value if value.tzinfo else value.replace(tzinfo=UTC))
  return value


def _item_row(row: dict[str, Any]) -> ReadingItemRow:
  return {k: _text(v) for k, v in row.items()}  # type: ignore[return-value]


async def _item_for_document(session: AsyncSession, company_id: Any, document_id: str) -> ReadingItemRow | None:
  fetched = await repository.fetch(
    session,
    f"""
      SELECT {_ITEM_COLUMNS} FROM invoice_inbox_items
      WHERE company_id = :c AND document_id = CAST(:d AS uuid)
      ORDER BY created_at DESC LIMIT 1
    """,
    {"c": company_id, "d": document_id},
  )
  if fetched.error is not None:
    raise _fail("inbox item read", fetched.error)
  return _item_row(fetched.first) if fetched.first else None


async def _load_document(session: AsyncSession, company_id: Any, document_id: str) -> ReadingDocumentRow | None:
  fetched = await repository.fetch(
    session,
    """
      SELECT *, to_json(extracted_at) #>> '{}' AS extracted_at_text FROM document_attachments
      WHERE id = CAST(:d AS uuid) AND company_id = :c
    """,
    {"c": company_id, "d": document_id},
  )
  if fetched.error is not None:
    raise _fail("document read", fetched.error)
  row = fetched.first
  if row is None:
    return None
  row["extracted_at"] = row.pop("extracted_at_text")
  return {k: _text(v) for k, v in row.items()}


def _is_peppol_item(item: ReadingItemRow | None) -> bool:
  if item is None:
    return False
  context = item.get("channel_context")
  return item.get("source") == "peppol" or (isinstance(context, dict) and context.get("channel") == "peppol")


async def _load_peppol(session: AsyncSession, company_id: Any, item: ReadingItemRow, reader: PeppolReader) -> Any:
  context = item.get("channel_context") or {}
  provider = context.get("peppol_provider")
  provider_document_id = context.get("peppol_document_id")
  # The provider's id is what the delivery files the item under; the back-link is set once the delivery returned.
  if provider and provider_document_id:
    fetched = await repository.fetch(
      session,
      """
        SELECT ubl_json FROM peppol_inbound_documents
        WHERE company_id = :c AND provider = :p AND provider_document_id = :pd
      """,
      {"c": company_id, "p": provider, "pd": provider_document_id},
    )
  else:
    fetched = await repository.fetch(
      session,
      "SELECT ubl_json FROM peppol_inbound_documents WHERE company_id = :c AND inbox_item_id = CAST(:i AS uuid)",
      {"c": company_id, "i": item["id"]},
    )
  if fetched.error is not None:
    raise _fail("Peppol archive read", fetched.error)
  ubl = fetched.first.get("ubl_json") if fetched.first else None
  return reader.parse(ubl) if ubl else None


async def _load_arkiv_record(session: AsyncSession, company_id: Any, document_id: str) -> ArkivRecord | None:
  fetched = await repository.fetch(
    session,
    """
      SELECT schema_type, payload FROM document_extractions
      WHERE company_id = :c AND document_id = CAST(:d AS uuid) AND is_current = true
    """,
    {"c": company_id, "d": document_id},
  )
  if fetched.error is not None:
    raise _fail("Arkiv record read", fetched.error)
  row = fetched.first
  if not row or not isinstance(row.get("schema_type"), str) or not isinstance(row.get("payload"), dict):
    return None
  return {"schema_type": row["schema_type"], "payload": row["payload"]}


async def _load_supplier(session: AsyncSession, company_id: Any, supplier_id: str) -> SupplierCard | None:
  fetched = await repository.fetch(
    session,
    "SELECT name, org_number, vat_number, bankgiro, plusgiro, iban FROM suppliers WHERE id = CAST(:s AS uuid) AND company_id = :c",
    {"c": company_id, "s": supplier_id},
  )
  if fetched.error is not None:
    raise _fail("supplier read", fetched.error)
  return fetched.first  # type: ignore[return-value]


async def load_document_reading(session: AsyncSession, company_id: Any, target: ReadingTarget, peppol_reader: PeppolReader | None = None) -> DocumentReading:
  """loadDocumentReading: the DocumentReading of `target`, `{"item": <inbox item row>}` or `{"documentId": <id>}`."""
  by_item = "item" in target
  item = _item_row(target["item"]) if by_item else await _item_for_document(session, company_id, str(target["documentId"]))  # type: ignore[typeddict-item]
  document_id = (item.get("document_id") if item else None) if by_item else str(target["documentId"])  # type: ignore[typeddict-item]
  document = await _load_document(session, company_id, document_id) if document_id else None
  peppol = await _load_peppol(session, company_id, item, peppol_reader) if item and peppol_reader and _is_peppol_item(item) else None
  arkiv = await _load_arkiv_record(session, company_id, document["id"]) if document else None
  supplier_id = item.get("matched_supplier_id") if item else None
  supplier = await _load_supplier(session, company_id, supplier_id) if supplier_id else None
  return resolve_document_reading(
    {
      "item": item,
      "document": document,
      "peppol": peppol,
      "arkiv": arkiv,
      "supplier": supplier,
      "peppol_to_extraction": peppol_reader.to_extraction if peppol_reader else None,
    }
  )


__all__ = ["DocumentIdTarget", "ItemTarget", "PeppolReader", "ReadingTarget", "load_document_reading"]
