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
  structured archive (XML, JSON) that is never read into pages, None when unknown (src/lib/documents/read/types.ts
  readerForMime; the events module's document read handler calls it here)."""
  from api.documents.read import types

  return types.reader_for_mime(mime_type)


# The pipeline pieces of documents.api.02/.03 that documents.api.01's routes and crons call (stubs/documents.csv). The
# documents.api.02 ones are ported (document_actions.py, extract/); these entry points keep the routes' call shapes.
# The imports are inside the functions: extract.store reaches the events bus, whose handlers import this module.


async def remove_document(session: AsyncSession, company_id: UUID, user_id: UUID, log: Any, document_id: str) -> dict[str, Any]:
  """src/lib/documents/document-actions.ts removeDocument: the delete rule shared with the v1 operation
  documents.delete. An operation outcome: `{ok: True, data: {id, file_name, deleted}}`, `{ok: True, dryRun: True,
  preview}` or a failure for session_failure_response."""
  from api.documents.document_actions import remove_document as remove
  from api.documents.inbox_convert import OperationContext

  return await remove(OperationContext(session=session, company_id=company_id, user_id=user_id, log=log), document_id)


async def record_human_fields(session: AsyncSession, document_id: str, user_id: UUID, fields: dict[str, Any]) -> dict[str, Any]:
  """src/lib/documents/extract/store.ts recordHumanFields: a person settles fields of the current record.
  `{status: 'extracted', extractionId, schemaType, reviewFields}`, `{status: 'skipped', reason}` or
  `{status: 'error', reason}`."""
  from api.documents.extract.store import record_human_fields as record

  return await record(session, document_id, user_id, fields)


def schema_for_type(schema_type: str | None) -> Any:
  """src/lib/documents/extract/schemas.ts schemaForType: the extraction schema of a type (`fields`: FieldDef[])."""
  from api.documents.extract.schemas import schema_for_type as schema

  return schema(schema_type)


async def run_document_job_for(session: AsyncSession, document_id: str, worker: str) -> Any:
  """src/lib/documents/jobs/queue.ts runDocumentJobFor: run this document's next due step now (`{kind, result}`,
  `{kind, error}`, or None when nothing is due)."""
  from api.documents import job_queue

  return await job_queue.run_document_job_for(session, document_id, worker)


async def enqueue_missing_extractions(session: AsyncSession, limit: int) -> int:
  """src/lib/documents/jobs/queue.ts enqueueMissingExtractions: extract jobs for the brain rollout's admitted
  documents that never had one; how many were queued."""
  from api.documents import job_queue

  return await job_queue.enqueue_missing_extractions(session, limit)


async def run_document_jobs(session: AsyncSession, *, limit: int, worker: str, budget_ms: int, commit: Any = None) -> dict[str, int]:
  """src/lib/documents/jobs/queue.ts runDocumentJobs: claim due jobs and run them (`{claimed, done, failed,
  returned}`)."""
  from api.documents import job_queue

  return await job_queue.run_document_jobs(session, limit=limit, worker=worker, budget_ms=budget_ms, commit=commit)


async def ensure_document_read(session: AsyncSession, company_id: UUID, document_id: str) -> Any:
  """src/lib/documents/read/on-demand.ts ensureDocumentRead: read now what the history lanes left unread."""
  from api.documents.read import on_demand

  return await on_demand.ensure_document_read(session, company_id, document_id)


async def read_unread_documents(
  session: AsyncSession, limit: int, *, budget_ms: int, budget_pages_per_day: int, on_read: Any, commit: Any = None
) -> dict[str, Any]:
  """src/lib/documents/read/store.ts readUnreadDocuments: the read backfill batch, calling `on_read(doc, outcome)`
  after each document read; the counts."""
  from api.documents.read import store

  return await store.read_unread_documents(session, limit, budget_ms=budget_ms, budget_pages_per_day=budget_pages_per_day, on_read=on_read, commit=commit)


def is_booked(doc: dict[str, Any]) -> bool:
  """src/lib/documents/read/lanes.ts isBooked: tied to a verifikat (entry or line)."""
  from api.documents.read import lanes

  return lanes.is_booked(doc)


def read_lane_for(doc: dict[str, Any]) -> str:
  """src/lib/documents/read/lanes.ts readLaneFor: 'live' | 'history_tied' | 'history_loose'."""
  from api.documents.read import lanes

  return lanes.read_lane_for(doc)
