"""Document services. Stubs for the parts other modules need before documents is ported (PLAN 4.10)."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def create_document_version(
  session: AsyncSession,
  user_id: UUID,
  original_doc_id: UUID,
  storage_path: str,
  file_name: str,
  file_size_bytes: int,
  mime_type: str,
  sha256_hash: str,
) -> UUID:
  """The `create_document_version(...)` RPC (db_objects: documents, python_service): a new current version of a
  document, returning its id. Refuses (sqlstate 42501) a caller without write access to the document's company (a
  viewer, a non-member) and a storage path outside `documents/<company_id>/` (20260902093000)."""
  raise PortStub("function:create_document_version")


type JobKind = Literal["read", "classify", "extract", "derive"]


async def enqueue_document_job(session: AsyncSession, company_id: str | UUID, document_id: str | UUID, kind: JobKind) -> bool:
  """Queue one pipeline step for a document; False when a queued or running job already covers it (port of
  src/lib/documents/jobs/queue.ts enqueueDocumentJob with the `enqueue_document_job` RPC, ported early by
  documents.api.01). A done or failed job of the same kind is put back in the queue from scratch."""
  try:
    # A savepoint: a caller that catches the failure and goes on (the stale requeue, the read cron) keeps a usable
    # transaction, as each PostgREST call was its own.
    async with session.begin_nested():
      queued = (
        await session.execute(
          text("""
          WITH queued AS (
            INSERT INTO document_jobs (company_id, document_id, kind)
            VALUES (:c, :d, :k)
            ON CONFLICT (document_id, kind) DO UPDATE
              SET status = 'queued', attempts = 0, run_after = now(),
                  locked_at = NULL, locked_by = NULL, result = NULL, last_error = NULL
              WHERE document_jobs.status IN ('done', 'failed')
            RETURNING 1
          )
          SELECT EXISTS (SELECT 1 FROM queued)
        """),
          {"c": str(company_id), "d": str(document_id), "k": kind},
        )
      ).scalar_one()
  except Exception as e:
    raise RuntimeError(f"enqueue {kind} failed: {e}") from e
  return queued is True


def reader_for_mime(mime_type: str | None) -> str | None:
  """The page reader for a mime type ('pdf_text' | 'office' | 'claude_vision' | 'text' | 'html'), 'structured' for a
  structured archive (XML, JSON) that is never read into pages, None when unknown. Stub (PLAN 4.10), needed by
  events.api.01 (the document read handler)."""
  raise PortStub("src/lib/documents/read/types.ts:readerForMime")


# The pipeline pieces of documents.api.02/.03 that documents.api.01's routes and crons call. Stubs owned by this
# module (stubs/documents.csv), closed by those chunks (DECISIONS, documents.api.01).


async def remove_document(session: AsyncSession, company_id: UUID, user_id: UUID, log: Any, document_id: str) -> dict[str, Any]:
  """src/lib/documents/document-actions.ts removeDocument: the delete rule shared with the v1 operation
  documents.delete. An operation outcome: `{ok: True, data: {id}}`, `{ok: True, dryRun: True, preview}` or a failure
  for session_failure_response."""
  raise PortStub("src/lib/documents/document-actions.ts:removeDocument")


async def record_human_fields(session: AsyncSession, document_id: str, user_id: UUID, fields: dict[str, Any]) -> dict[str, Any]:
  """src/lib/documents/extract/store.ts recordHumanFields: a person settles fields of the current record.
  `{status: 'extracted', extractionId, schemaType, reviewFields}`, `{status: 'skipped', reason}` or
  `{status: 'error', reason}`."""
  raise PortStub("src/lib/documents/extract/store.ts:recordHumanFields")


def schema_for_type(schema_type: str) -> dict[str, Any]:
  """src/lib/documents/extract/schemas.ts schemaForType: the extraction schema of a type (`fields`: FieldDef[])."""
  raise PortStub("src/lib/documents/extract/schemas.ts:schemaForType")


async def run_document_job_for(session: AsyncSession, document_id: str, worker: str) -> Any:
  """src/lib/documents/jobs/queue.ts runDocumentJobFor: run this document's next due step now."""
  raise PortStub("src/lib/documents/jobs/queue.ts:runDocumentJobFor")


async def enqueue_missing_extractions(session: AsyncSession, limit: int) -> int:
  """src/lib/documents/jobs/queue.ts enqueueMissingExtractions: extract jobs for the brain rollout's admitted
  documents that never had one; how many were queued."""
  raise PortStub("src/lib/documents/jobs/queue.ts:enqueueMissingExtractions")


async def run_document_jobs(session: AsyncSession, *, limit: int, worker: str, budget_ms: int) -> dict[str, int]:
  """src/lib/documents/jobs/queue.ts runDocumentJobs: claim due jobs and run them (`{claimed, done, failed,
  returned}`)."""
  raise PortStub("src/lib/documents/jobs/queue.ts:runDocumentJobs")


async def ensure_document_read(session: AsyncSession, company_id: UUID, document_id: str) -> Any:
  """src/lib/documents/read/on-demand.ts ensureDocumentRead: read now what the history lanes left unread."""
  raise PortStub("src/lib/documents/read/on-demand.ts:ensureDocumentRead")


async def read_unread_documents(session: AsyncSession, limit: int, *, budget_ms: int, budget_pages_per_day: int, on_read: Any) -> dict[str, Any]:
  """src/lib/documents/read/store.ts readUnreadDocuments: the read backfill batch, calling `on_read(doc)` after each
  document; the counts."""
  raise PortStub("src/lib/documents/read/store.ts:readUnreadDocuments")


def is_booked(doc: dict[str, Any]) -> bool:
  """src/lib/documents/read/lanes.ts isBooked: tied to a verifikat (entry or line)."""
  raise PortStub("src/lib/documents/read/lanes.ts:isBooked")


def read_lane_for(doc: dict[str, Any]) -> str:
  """src/lib/documents/read/lanes.ts readLaneFor: 'live' | 'history_tied' | 'history_loose'."""
  raise PortStub("src/lib/documents/read/lanes.ts:readLaneFor")


# src/lib/documents/preview.ts's constants and needsPreview, and read/image.ts's HEIC_MIME_TYPES: ported early by
# documents.api.01 for the inline route (the rest of both files stays documents.api.03's).
PREVIEW_VERSION = "v1"
# A JPEG, PNG or WebP this small is served as it is: resizing would save little.
PREVIEW_MIN_BYTES = 1_000_000
_RESIZABLE = frozenset({"image/jpeg", "image/png", "image/webp"})
HEIC_MIME_TYPES: tuple[str, ...] = ("image/heic", "image/heif")


def needs_preview(mime: str, size_bytes: int | None) -> bool:
  """Whether the viewer gets a preview instead of the file: every HEIC, and a photo large enough to be worth
  shrinking. A row without a recorded size is served as it is."""
  if mime in HEIC_MIME_TYPES:
    return True
  return mime in _RESIZABLE and size_bytes is not None and size_bytes > PREVIEW_MIN_BYTES


async def ensure_preview(session: AsyncSession, doc: dict[str, Any]) -> bytes | None:
  """src/lib/documents/preview.ts ensurePreview: the kept (or newly made) JPEG preview of a photo, None when none
  can be made."""
  raise PortStub("src/lib/documents/preview.ts:ensurePreview")


async def decode_heic_to_jpeg(data: bytes) -> bytes:
  """src/lib/documents/read/image.ts decodeHeicToJpeg; raises on a file the decoder rejects."""
  raise PortStub("src/lib/documents/read/image.ts:decodeHeicToJpeg")
