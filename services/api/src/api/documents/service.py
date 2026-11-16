"""Document services. Stubs for the parts other modules need before documents is ported (PLAN 4.10)."""

from typing import Literal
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
