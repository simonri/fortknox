"""Document services: the RPCs documents owns (db_objects python_service) and the entry points other modules call."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import sanctioned
from api.documents.core_receipt_matcher import levenshtein_distance as levenshtein_distance
from api.documents.core_receipt_matcher import normalize_merchant_name as normalize_merchant_name
from api.documents.deletion import DocumentDeletePins as DocumentDeletePins
from api.documents.deletion import DocumentDeleteRefusal as DocumentDeleteRefusal
from api.documents.deletion import can_delete_document as can_delete_document
from api.documents.deletion import document_delete_refusal as document_delete_refusal
from api.documents.deletion import read_document_delete_pins as read_document_delete_pins
from api.documents.upload_types import ALLOWED_DOCUMENT_TYPES as ALLOWED_DOCUMENT_TYPES
from api.documents.upload_types import OFFICE_DOCUMENT_TYPES as OFFICE_DOCUMENT_TYPES
from api.documents.upload_types import declared_document_type as declared_document_type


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
  document, returning its id. Refuses a non-member, a viewer (sqlstate 42501) and a storage path outside
  `documents/<company_id>/` or the caller's own legacy `documents/<user_id>/` (42501, 20260902093000).

  The RPC's caller was auth.uid(), checked against p_user_id; here the caller is `user_id`, the authenticated user the
  route passes (no JWT reaches the database). The RPC's SECURITY_EVENT audit row for a non-member was written just
  before its RAISE, so the RAISE rolled it back and it never landed; it is not written here either (DECISIONS,
  documents gate)."""
  from api.documents.repository import RpcError

  current = (
    (
      await session.execute(
        text("""
          SELECT id, company_id, original_id, version, upload_source, journal_entry_id, journal_entry_line_id, sha256_hash
          FROM document_attachments
          WHERE id = CAST(CAST(:d AS text) AS uuid) AND is_current_version = true
          FOR UPDATE
        """),
        {"d": str(original_doc_id)},
      )
    )
    .mappings()
    .first()
  )
  if current is None:
    raise RpcError(f"Document {original_doc_id} not found or is not the current version")

  caller_role = (
    await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": current["company_id"], "u": str(user_id)})
  ).scalar_one_or_none()
  if caller_role is None:
    raise RpcError("User is not a member of the document's company")
  # Read-only members supersede nothing: same rule as every document write.
  if caller_role == "viewer":
    raise RpcError("read-only role cannot create document versions", "42501")
  # The new object must live in this company's folder (or the caller's own legacy user folder): a foreign key would
  # re-anchor another tenant's file.
  if storage_path is None or not storage_path.startswith((f"documents/{current['company_id']}/", f"documents/{user_id}/")):
    raise RpcError("storage_path must be under the document's company folder", "42501")

  root_id = current["original_id"] or current["id"]
  next_version = current["version"] + 1
  async with sanctioned(session, "gnubok.allow_supersede"):
    new_id = (
      await session.execute(
        text("""
          INSERT INTO document_attachments (
            user_id, company_id, storage_path, file_name, file_size_bytes,
            mime_type, sha256_hash, version, original_id, is_current_version,
            uploaded_by, upload_source, digitization_date,
            journal_entry_id, journal_entry_line_id, prev_version_hash
          ) VALUES (
            :u, :c, :path, :name, :size, :mime, :hash, :version, :root, true,
            :u, :source, now(), :je, :jel, :prev_hash
          )
          RETURNING id
        """),
        {
          "u": str(user_id),
          "c": current["company_id"],
          "path": storage_path,
          "name": file_name,
          "size": file_size_bytes,
          "mime": mime_type,
          "hash": sha256_hash,
          "version": next_version,
          "root": root_id,
          "source": current["upload_source"],
          "je": current["journal_entry_id"],
          "jel": current["journal_entry_line_id"],
          "prev_hash": current["sha256_hash"],
        },
      )
    ).scalar_one()
    await session.execute(
      text("UPDATE document_attachments SET is_current_version = false, superseded_by_id = :n WHERE id = :d"), {"n": new_id, "d": current["id"]}
    )
    await session.execute(
      text("""
        INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, description)
        VALUES (:u, :c, 'UPDATE', 'document_attachments', :d, :u, :description)
      """),
      {
        "u": str(user_id),
        "c": current["company_id"],
        "d": current["id"],
        "description": (f"Document superseded: v{current['version']} ({current['sha256_hash']}) -> v{next_version} ({sha256_hash}); new id={new_id}"),
      },
    )
  return new_id


async def relink_documents_to_correction(session: AsyncSession, user_id: UUID | str, from_entry_id: UUID | str, to_entry_id: UUID | str) -> int:
  """The `relink_documents_to_correction(p_user_id, p_from_entry_id, p_to_entry_id)` RPC (db_objects: documents,
  python_service, 20260704103000): the only legal path for moving underlag from a corrected (reversed) entry to its
  correction. Validates the chain (one company, the user a member, the source reversed, the target its posted
  correction) and moves every document of the source under `gnubok.allow_correction_relink`, clearing the line link;
  the number moved. An `UPDATE` audit row records a move. bookkeeping's storno service (correctEntry) calls it.

  The RPC's JWT branch (auth.uid() must equal p_user_id for an authenticated session; p_user_id trusted for the
  service role) is the caller's here: `user_id` is the acting user the service passes, still membership-checked. Its
  SECURITY_EVENT audit rows were written just before a RAISE that rolled them back, so they never landed and are not
  written here (DECISIONS, documents gate)."""
  from api.documents.repository import RpcError

  if user_id is None:
    raise RpcError("p_user_id is required")
  entry_sql = text("SELECT id, company_id, status, correction_of_id FROM journal_entries WHERE id = CAST(CAST(:e AS text) AS uuid)")
  source = (await session.execute(entry_sql, {"e": str(from_entry_id)})).mappings().first()
  if source is None:
    raise RpcError(f"Source entry {from_entry_id} not found")
  target = (await session.execute(entry_sql, {"e": str(to_entry_id)})).mappings().first()
  if target is None:
    raise RpcError(f"Target entry {to_entry_id} not found")
  if source["company_id"] != target["company_id"]:
    raise RpcError("Entries belong to different companies")
  is_member = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u)"), {"c": source["company_id"], "u": str(user_id)}
    )
  ).scalar_one()
  if not is_member:
    raise RpcError("User is not a member of the entries' company")
  # The move is only legal along a genuine correction chain: the target is the posted correction of the reversed
  # source. Anything else is an arbitrary re-link, which BFL 5 kap 6 § forbids.
  if source["status"] != "reversed":
    raise RpcError(f"Source entry {source['id']} is not reversed (status: {source['status']})")
  if target["status"] != "posted":
    raise RpcError(f"Target entry {target['id']} is not posted (status: {target['status']})")
  if target["correction_of_id"] != source["id"]:
    raise RpcError(f"Target entry {target['id']} is not the correction of source entry {source['id']}")

  async with sanctioned(session, "gnubok.allow_correction_relink"):
    moved = (
      await session.execute(
        text("""
          UPDATE document_attachments SET journal_entry_id = :to, journal_entry_line_id = NULL
          WHERE company_id = :c AND journal_entry_id = :from
        """),
        {"to": target["id"], "c": source["company_id"], "from": source["id"]},
      )
    ).rowcount
  if moved > 0:
    # The row chain (correction_of_id) carries the legal traceability; this audit row makes the underlag move visible
    # without joining timelines.
    await session.execute(
      text("""
        INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, description)
        VALUES (:u, :c, 'UPDATE', 'document_attachments', :from, :u, :description)
      """),
      {
        "u": str(user_id),
        "c": source["company_id"],
        "from": source["id"],
        "description": f"Relinked {moved} document(s) from reversed entry {source['id']} to correction {target['id']}",
      },
    )
  return moved


async def latest_sent_invoice_delivery_document(session: AsyncSession, user_id: UUID | str, company_id: UUID | str, invoice_id: UUID | str) -> UUID | None:
  """The `latest_sent_invoice_delivery_document(p_company_id, p_invoice_id)` RPC (db_objects: documents,
  python_service): the document attached to the invoice's latest sent delivery, or None. invoicing's
  book-invoice-deferred calls it.

  The RPC refused (42501) a caller that was not a member of `p_company_id` or whose active company it was not; the
  route context resolves the active company, so the caller passes it as `company_id` and the membership is checked
  here."""
  from api.documents.repository import RpcError

  is_member = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM company_members WHERE company_id = :c AND user_id = :u)"), {"c": str(company_id), "u": str(user_id)}
    )
  ).scalar_one()
  if not is_member:
    raise RpcError("not authorized to find delivered invoice document", "42501")
  return (
    await session.execute(
      text("""
        SELECT d.document_attachment_id
        FROM invoice_deliveries d
        WHERE d.company_id = :c AND d.invoice_id = CAST(CAST(:i AS text) AS uuid) AND d.status = 'sent' AND d.document_attachment_id IS NOT NULL
        ORDER BY d.sent_at DESC
        LIMIT 1
      """),
      {"c": str(company_id), "i": str(invoice_id)},
    )
  ).scalar_one_or_none()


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


# The batch the queue claims per run until documents.delta.02 brings queue.ts to the pin (one job a claim until the
# deadline); the deadline already is the run's.
_PREVIOUS_PIN_JOBS_BATCH = 8


async def run_document_jobs(session: AsyncSession, *, worker: str, deadline_at: float, commit: Any = None) -> dict[str, int]:
  """src/lib/documents/jobs/queue.ts runDocumentJobs: claim due jobs and run them until none is due or `deadline_at`
  (epoch ms) passes (`{claimed, done, failed}`). The queue behind it is the previous pin's (a batch claimed at once
  and a time budget) until documents.delta.02: the deadline becomes that budget."""
  import time

  from api.documents import job_queue

  budget_ms = max(0, int(deadline_at - time.time() * 1000))
  return await job_queue.run_document_jobs(session, limit=_PREVIOUS_PIN_JOBS_BATCH, worker=worker, budget_ms=budget_ms, commit=commit)


async def ensure_document_read(session: AsyncSession, company_id: UUID, document_id: str) -> Any:
  """src/lib/documents/read/on-demand.ts ensureDocumentRead: read now what the history lanes left unread."""
  from api.documents.read import on_demand

  return await on_demand.ensure_document_read(session, company_id, document_id)


async def read_unread_documents(
  session: AsyncSession, limit: int, *, deadline_at: float, budget_pages_per_day: int, on_read: Any, commit: Any = None
) -> dict[str, Any]:
  """src/lib/documents/read/store.ts readUnreadDocuments: the read backfill batch, calling `on_read(doc, outcome)`
  after each document read, no document started past `deadline_at` (epoch ms); the counts. The store behind it takes
  a time budget until documents.delta.02 brings it to the pin: the deadline becomes that budget."""
  import time

  from api.documents.read import store

  budget_ms = max(0, int(deadline_at - time.time() * 1000))
  return await store.read_unread_documents(session, limit, budget_ms=budget_ms, budget_pages_per_day=budget_pages_per_day, on_read=on_read, commit=commit)


def is_booked(doc: dict[str, Any]) -> bool:
  """src/lib/documents/read/lanes.ts isBooked: tied to a verifikat (entry or line)."""
  from api.documents.read import lanes

  return lanes.is_booked(doc)


def read_lane_for(doc: dict[str, Any]) -> str:
  """src/lib/documents/read/lanes.ts readLaneFor: 'live' | 'history_tied' | 'history_loose'."""
  from api.documents.read import lanes

  return lanes.read_lane_for(doc)


# What bookkeeping.api.04 (counterparty templates), bookkeeping.api.02 (storno) and bookkeeping.api.12's document
# service call of documents' modules (stubs/bookkeeping.csv): documents' ports under the names the stubs had (imported
# at the top); relink_documents_to_correction and reader_for_mime are defined above.

# src/lib/documents/deletion.ts DOCUMENT_DELETE_REFUSALS.verifikat.code: what deleteDocument answers when the
# retention trigger refuses the row delete.
DOC_DELETE_LINKED_CODE = "DOC_DELETE_LINKED"


def preview_path(company_id: str, document_id: str) -> str:
  """src/lib/documents/preview.ts previewPath: the documents-bucket key of a document's viewer preview."""
  from api.documents.preview import preview_path as port

  return port(company_id, document_id)


def classify_extraction_error(err: object, deadline_reached: bool = False) -> str:
  """src/lib/documents/inbox-extraction/extraction-failure.ts classifyExtractionError: 'provider_unavailable' for a
  failure that says the provider could not answer (a time limit included), else 'error'."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/documents/inbox-extraction/extraction-failure.ts:classifyExtractionError")


def item_stage(item: dict[str, Any]) -> Literal["needs_action", "linked", "booked"]:
  """src/lib/documents/inbox-item-state.ts itemStage: the Inkorg stage of a listed item (an InkorgItem of GET /items),
  from the one definition of "still open". Stub (PLAN 4.10), needed by platform.tests.08 (inbox item open doors)."""
  from api.common.port_stub import PortStub

  raise PortStub("src/lib/documents/inbox-item-state.ts:itemStage")


async def mirror_corrected_reading_to_document(session: AsyncSession, *, document_id: str | None, company_id: Any, reading: dict[str, Any]) -> str:
  """src/lib/documents/reading-correction.ts mirrorCorrectedReadingToDocument: copy an inbox item's corrected reading
  onto its document's extracted_data, keeping the model's reading in model_reading; never raises. Behaving PortStub
  (PLAN 4.10), needed by documents.delta.01 (updateInboxItemFields): writes nothing and answers 'no_document' or
  'failed', so the document keeps the model's reading as at the previous pin; documents.api.05 ports it with
  model-reading.ts."""
  return "no_document" if not document_id else "failed"
