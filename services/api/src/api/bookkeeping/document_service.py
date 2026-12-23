"""Document service: the WORM-style document archive (port of src/lib/core/documents/document-service.ts; the pure
checks and key layout are document_content.py, the bucket is documents_bucket.py).

Uploads carry a SHA-256 integrity hash, versions form a chain (documents' create_document_version), and documents link
to journal entries. Deletion is blocked by DB triggers for documents linked to committed entries, and refused here for
every other record that holds a document (documents' deletion rule).

Accounted ran storage calls on two clients: the caller's (storage RLS) and the service role, which alone could remove
objects from the WORM bucket. Fortknox has one bucket client with the API's own credentials; authorization is the
company-filtered row reads and writes these functions make, as it was in Accounted before any storage call.
"""

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.document_content import DOCUMENTS_BUCKET as DOCUMENTS_BUCKET
from api.bookkeeping.document_content import (
  DOCUMENTS_PATH_ROOT,
  MAX_DOCUMENT_SIZE,
  PENDING_DOCUMENT_UPLOAD_CLEANUP_LIMIT,
  PENDING_DOCUMENT_UPLOAD_RETENTION_MS,
  SIGNED_DOCUMENT_UPLOAD_TTL_MS,
  DocumentServiceError,
  build_document_storage_path,
  build_pending_document_storage_path,
  build_reserved_document_storage_path,
  compute_sha256,
  deterministic_document_id,
  document_upload_not_found,
  resolve_stored_mime_type,
  same_stored_mime_type,
  sanitize_file_name,
  validate_document_magic_bytes,
)
from api.bookkeeping.documents_bucket import DocumentsBucket, StoredBlob
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.storage_key import StoredObject, document_storage_path_candidates, download_document_object, legacy_source_of_document_key
from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.documents import service as documents
from api.documents.deletion import inbox_items_left_empty
from api.documents.link_holder import DocumentAlreadyLinkedError, is_document_immutability_refusal
from api.events.bus import event_bus
from api.events.types import DocumentDeleted, DocumentRef, DocumentUploaded, event

log = create_logger("document-service")

# The column list of the DocumentAttachment interface, one for one (the idempotent-upload re-read returns exactly it).
DOCUMENT_ATTACHMENT_COLUMNS = ", ".join(
  (
    "id",
    "user_id",
    "company_id",
    "storage_path",
    "file_name",
    "file_size_bytes",
    "mime_type",
    "sha256_hash",
    "version",
    "original_id",
    "superseded_by_id",
    "is_current_version",
    "uploaded_by",
    "upload_source",
    "digitization_date",
    "journal_entry_id",
    "journal_entry_line_id",
    "prev_version_hash",
    "last_integrity_check_at",
    "created_at",
    "updated_at",
  )
)


def now_ms() -> int:
  """Date.now()."""
  return int(time.time() * 1000)


def _iso_ms(ms: int) -> str:
  """new Date(ms).toISOString()."""
  return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def bucket() -> DocumentsBucket:
  """The documents bucket (tests replace documents_bucket.documents_bucket)."""
  return bucket_module.documents_bucket()


# ── The bucket's own operations, as the routes of other modules use them ──────────────────────────────────────────────


async def download_documents_bucket_object(storage_path: str) -> StoredObject:
  """`storage.from('documents').download(path)`: the object at exactly this key (no layout fallback)."""
  blob, error = await bucket().download(storage_path)
  if blob is None:
    return StoredObject(None, error or "download returned no data")
  return StoredObject(blob.data, None, storage_path, blob.type)


async def upload_documents_bucket_object(storage_path: str, data: bytes, content_type: str, *, upsert: bool) -> str | None:
  """`storage.from('documents').upload(path, data, { contentType, upsert })`: None, or the storage error's message."""
  return await bucket().upload(storage_path, data, content_type, upsert=upsert)


async def sign_documents_bucket_url(storage_path: str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """`storage.from('documents').createSignedUrl(path, ttl)`: (signed URL, None) or (None, the storage error)."""
  return await bucket_module.create_signed_url(bucket(), storage_path, expires_in_seconds)


# ── The bucket check ──────────────────────────────────────────────────────────────────────────────────────────────

_bucket_verified = False


def reset_bucket_verified() -> None:
  """_resetBucketVerified: for tests only."""
  global _bucket_verified
  _bucket_verified = False


async def ensure_documents_bucket() -> None:
  """Make sure the bucket exists, once per process."""
  global _bucket_verified
  if _bucket_verified:
    return
  await bucket().ensure()
  _bucket_verified = True


# ── Signed (model-free) uploads ───────────────────────────────────────────────────────────────────────────────────


def _created_ms(created_at: str) -> float | None:
  """Date.parse of a storage listing's ISO timestamp; None when it does not parse."""
  try:
    return datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp() * 1000
  except ValueError:
    return None


async def cleanup_expired_pending_document_uploads(company_id: str | UUID, user_id: str | UUID, now: int | None = None) -> int:
  """Remove a bounded batch of abandoned signed-upload objects (pending objects have no document_attachments row and
  are not accounting records). Returns how many were removed. The listing is in name order, which the store answers
  without reading the whole prefix; age is checked per object, so the order only decides which ones are looked at."""
  current = now_ms() if now is None else now
  prefix = f"{DOCUMENTS_PATH_ROOT}/{company_id}/{user_id}/pending"
  store = bucket()
  items, error = await store.list(prefix, limit=PENDING_DOCUMENT_UPLOAD_CLEANUP_LIMIT, offset=0)
  if error or items is None:
    return 0
  cutoff = current - PENDING_DOCUMENT_UPLOAD_RETENTION_MS
  expired: list[str] = []
  for item in items:
    if not item.id or not item.created_at:
      continue
    created = _created_ms(item.created_at)
    if created is not None and created < cutoff:
      expired.append(f"{prefix}/{item.name}")
  if not expired:
    return 0
  return 0 if await store.remove(expired) else len(expired)


async def create_pending_document_upload(company_id: str | UUID, user_id: str | UUID, upload_id: str, file_name: str, now: int | None = None) -> dict[str, str]:
  """Reserve a company-scoped object key and a short-lived upload URL accepting the raw bytes by PUT without
  authentication: `{uploadId, signedUrl, expiresAt}`."""
  current = now_ms() if now is None else now
  storage_path = build_pending_document_storage_path(str(company_id), str(user_id), upload_id, file_name)
  await ensure_documents_bucket()
  await cleanup_expired_pending_document_uploads(company_id, user_id, current)
  signed_url, error = await bucket_module.create_signed_upload_url(storage_path)
  if error or not signed_url:
    raise RuntimeError(f"Failed to create document upload URL: {error or 'no URL returned'}")
  return {"uploadId": upload_id, "signedUrl": signed_url, "expiresAt": _iso_ms(current + SIGNED_DOCUMENT_UPLOAD_TTL_MS)}


@dataclass(slots=True)
class CompletedPendingDocumentUpload:
  # `deduplicated` is set only when the caller opted into content dedupe and the company already archived these bytes.
  document: dict[str, Any]
  buffer: bytes


async def _find_reserved_document(session: AsyncSession, company_id: str, user_id: str, upload_id: str) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT * FROM document_attachments
               WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)
            """),
            {"id": upload_id, "c": company_id, "u": user_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to check document upload: {pg_error_message(e)}") from e
  return pg_row(row) if row is not None else None


async def find_pending_document_upload_name(session: AsyncSession, company_id: str | UUID, user_id: str | UUID, upload_id: str) -> dict[str, str | None] | None:
  """`{fileName, mimeType}` a signed upload was reserved under, for a completion that does not repeat them (crm#1474):
  the reserved document row when the upload was already completed, else the name inside the object key
  (`<uploadId>_<name>`, pending first, then the permanent key a concurrent completion may have written). The key holds
  the sanitized name, so a name with spaces or åäö comes back as stored. None when no reservation is found, the key's
  name would not rebuild the same key, or the upload id is not in the form the server issues."""
  if not is_uuid(upload_id):
    return None
  company, user = str(company_id), str(user_id)
  reserved = await _find_reserved_document(session, company, user, upload_id)
  if reserved:
    return {"fileName": reserved["file_name"], "mimeType": reserved["mime_type"]}
  store = bucket()
  key_prefix = f"{upload_id}_"
  for folder in (f"{DOCUMENTS_PATH_ROOT}/{company}/{user}/pending", f"{DOCUMENTS_PATH_ROOT}/{company}/{user}"):
    items, error = await store.list(folder, limit=10, search=key_prefix)
    if error or items is None:
      continue
    name = next((item.name for item in items if item.id and item.name.startswith(key_prefix)), None)
    file_name = name[len(key_prefix) :] if name else None
    if file_name and sanitize_file_name(file_name) == file_name:
      return {"fileName": file_name, "mimeType": None}
  return None


def _validate_reserved_document_metadata(document: dict[str, Any], file_name: str, mime_type: str) -> None:
  if document["file_name"] != file_name or not same_stored_mime_type(document["mime_type"], mime_type, True):
    raise RuntimeError("Upload ID was already completed with different file metadata")


def _validate_pending_document_bytes(buffer: bytes, mime_type: str) -> str:
  """The SHA-256 of bytes fit to archive, else a coded refusal (the magic-byte sentence also as message_sv)."""
  if len(buffer) == 0:
    raise DocumentServiceError("Uploaded file is empty", code="DOC_UPLOAD_EMPTY")
  if len(buffer) > MAX_DOCUMENT_SIZE:
    raise DocumentServiceError(f"File too large (max {MAX_DOCUMENT_SIZE // 1024 // 1024} MB)", code="DOC_UPLOAD_TOO_LARGE")
  magic_error = validate_document_magic_bytes(buffer, mime_type, allow_image_type_mismatch=True)
  if magic_error:
    raise DocumentServiceError(magic_error, code="DOC_UPLOAD_INVALID_CONTENT", message_sv=magic_error)
  return compute_sha256(buffer)


async def _dedupe_hit(session: AsyncSession, company_id: str, sha256_hash: str) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """The oldest current-version document of the company with these bytes (pre-dedupe data can hold several)."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT * FROM document_attachments
               WHERE company_id = CAST(:c AS uuid) AND sha256_hash = :h AND is_current_version = true
               ORDER BY created_at ASC LIMIT 1
            """),
            {"c": company_id, "h": sha256_hash},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    return None, e
  return (pg_row(row) if row is not None else None), None


def _json_or_none(value: Any) -> str | None:
  return None if value is None else json.dumps(value, ensure_ascii=False)


async def _insert_document(session: AsyncSession, values: dict[str, Any]) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """INSERT ... RETURNING * in a savepoint: (row, None) or (None, the database error)."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              INSERT INTO document_attachments (
                id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, version,
                is_current_version, uploaded_by, upload_source, digitization_date, journal_entry_id, journal_entry_line_id,
                link_basis, link_evidence, doc_type
              ) VALUES (
                CAST(CAST(:id AS text) AS uuid), CAST(:user_id AS uuid), CAST(:company_id AS uuid), :storage_path, :file_name,
                :file_size_bytes, :mime_type, :sha256_hash, 1, true, CAST(:user_id AS uuid), :upload_source,
                CAST(CAST(:digitization_date AS text) AS timestamptz), CAST(CAST(:journal_entry_id AS text) AS uuid),
                CAST(CAST(:journal_entry_line_id AS text) AS uuid), :link_basis, CAST(CAST(:link_evidence AS text) AS jsonb), :doc_type
              ) RETURNING *
            """),
            {"link_basis": None, "doc_type": None, **values, "link_evidence": _json_or_none(values.get("link_evidence"))},
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    return None, e
  return pg_row(row), None


EMIT_UPLOADED_ACTOR = "bookkeeping.emit_document_uploaded"
"""Worker job that emits a deferred document.uploaded after the upload's transaction committed (bookkeeping.jobs)."""

REMOVE_DELETED_OBJECTS_ACTOR = "bookkeeping.remove_deleted_document_objects"
"""Worker job that removes a deleted document's objects after the row DELETE committed (bookkeeping.jobs)."""


def _after_commit_queue() -> Any:
  """The request's (or actor run's) JobQueueManager, flushed after the work committed; None outside one (scripts)."""
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except (RuntimeError, LookupError):  # closed, or never opened in this context
    return None


async def emit_deferred_document_uploaded(session: AsyncSession | None, wire: dict[str, Any]) -> None:
  """announceDocumentUploaded's run(): emit document.uploaded and never raise; a failure is logged."""
  document = wire.get("document") if isinstance(wire.get("document"), dict) else {}
  try:
    payload = DocumentUploaded.model_validate(wire)
    await event_bus.emit(event(payload), session=session)
  except Exception as err:
    log.error(  # noqa: TRY400 (create_logger, not logging)
      "deferred document.uploaded emit failed", err, {"documentId": document.get("id"), "companyId": wire.get("companyId")}
    )


async def _emit_uploaded(
  session: AsyncSession, document: dict[str, Any], user_id: str, company_id: str, extraction_owner: str | None, *, defer: bool = False
) -> None:
  """announceDocumentUploaded. Without `defer` the emit is awaited. With it the whole emit, every subscriber, moves
  after the commit: one worker job (EMIT_UPLOADED_ACTOR) on the request's JobQueueManager, which the TS's after() was.
  Outside a JobQueueManager there is no response to defer past, so the emit runs now, logged and never raising, as the
  TS's queueMicrotask fallback ran it in-process."""
  payload = DocumentUploaded(document=document, user_id=user_id, company_id=company_id, **({"extraction_owner": extraction_owner} if extraction_owner else {}))
  if not defer:
    await event_bus.emit(event(payload), session=session)
    return
  queue = _after_commit_queue()
  if queue is None:
    await emit_deferred_document_uploaded(session, payload.to_wire())
    return
  queue.enqueue_job(EMIT_UPLOADED_ACTOR, payload.to_wire())


async def complete_pending_document_upload(
  session: AsyncSession,
  company_id: str | UUID,
  user_id: str | UUID,
  upload_id: str,
  file_name: str,
  mime_type: str,
  now: int | None = None,
  options: dict[str, Any] | None = None,
) -> CompletedPendingDocumentUpload:
  """Adopt bytes uploaded through a signed URL into the WORM archive. The reserved UUID becomes the document id, so
  retries and concurrent completions converge on the same immutable row. `options`: extractionOwner, uploadSource
  ('api' default, the MCP tools'; 'file_upload' for the browser direct-to-storage path), dedupeByContent."""
  opts = options or {}
  current = now_ms() if now is None else now
  company, user = str(company_id), str(user_id)
  store = bucket()
  pending_path = build_pending_document_storage_path(company, user, upload_id, file_name)
  permanent_path = build_reserved_document_storage_path(company, user, upload_id, file_name)

  existing = await _find_reserved_document(session, company, user, upload_id)
  if existing:
    _validate_reserved_document_metadata(existing, file_name, mime_type)
    stored = await download_document_object(existing["storage_path"], company)
    if stored.error or stored.data is None:
      raise RuntimeError(f"Failed to read completed document upload: {stored.error or 'no data returned'}")
    content_hash = _validate_pending_document_bytes(stored.data, mime_type)
    if content_hash != existing["sha256_hash"]:
      raise RuntimeError("Completed document failed its integrity check")
    await store.remove([pending_path])
    return CompletedPendingDocumentUpload(existing, stored.data)

  await cleanup_expired_pending_document_uploads(company, user, current)

  source_path = pending_path
  found, download_error = await store.download(pending_path)
  if download_error or found is None:
    found, download_error = await store.download(permanent_path)
    source_path = permanent_path
  if download_error or found is None:
    raise document_upload_not_found()

  buffer = found.data
  try:
    sha256_hash = _validate_pending_document_bytes(buffer, mime_type)
  except Exception:
    # The permanent key is shared with concurrent completions and may already be archived: never delete it here.
    if source_path == pending_path:
      await store.remove([pending_path])
    raise
  # The validated type goes on both the row and the permanent object.
  stored_mime_type = resolve_stored_mime_type(buffer, mime_type)
  content_type = stored_mime_type or "application/octet-stream"

  if opts.get("dedupeByContent"):
    hit, dedupe_error = await _dedupe_hit(session, company, sha256_hash)
    if dedupe_error is not None:
      raise db_error(dedupe_error, "Content dedupe lookup failed")
    if hit:
      await store.remove([pending_path])
      return CompletedPendingDocumentUpload({**hit, "deduplicated": True}, buffer)

  finalized: StoredBlob | None = found if source_path == permanent_path else None
  if source_path == pending_path:
    # Store exactly the validated bytes with the canonical Content-Type; never overwrite a concurrent completion.
    upload_error = await store.upload(permanent_path, buffer, content_type, upsert=False)
    if upload_error:
      permanent, permanent_error = await store.download(permanent_path)
      if permanent_error or permanent is None:
        raise RuntimeError(f"Failed to finalize document upload: {upload_error}")
      finalized = permanent
  if finalized is not None:
    # A lost upload response or another completion's object: check bytes and serving metadata, not existence.
    if compute_sha256(finalized.data) != sha256_hash:
      raise RuntimeError("Upload ID was finalized with different file content")
    if finalized.type != content_type:
      raise RuntimeError("Upload ID was finalized with a different content type")

  document, insert_error = await _insert_document(
    session,
    {
      "id": upload_id,
      "user_id": user,
      "company_id": company,
      "storage_path": permanent_path,
      "file_name": file_name,
      "file_size_bytes": len(buffer),
      "mime_type": stored_mime_type,
      "sha256_hash": sha256_hash,
      "upload_source": opts.get("uploadSource") or "api",
      "digitization_date": _iso_ms(current),
      "journal_entry_id": None,
      "journal_entry_line_id": None,
    },
  )
  if insert_error is not None or document is None:
    concurrent = await _find_reserved_document(session, company, user, upload_id)
    if concurrent:
      _validate_reserved_document_metadata(concurrent, file_name, mime_type)
      if concurrent["sha256_hash"] != sha256_hash:
        raise RuntimeError("Upload ID was completed with different file content")
      await store.remove([pending_path])
      return CompletedPendingDocumentUpload(concurrent, buffer)
    # Keep the shared permanent key for a retry; keep the SQLSTATE (a viewer's 42501 answers "no permission").
    raise db_error(insert_error, "Failed to create document record")

  await store.remove([pending_path])
  await _emit_uploaded(session, document, user, company, opts.get("extractionOwner"))
  return CompletedPendingDocumentUpload(document, buffer)


# ── Uploads, versions, links, deletes ─────────────────────────────────────────────────────────────────────────────


async def upload_document(
  session: AsyncSession, user_id: str | UUID, company_id: str | UUID, file: dict[str, Any], metadata: dict[str, Any] | None = None
) -> dict[str, Any]:
  """Archive `file` ({name, buffer, type?}) with its SHA-256 and insert its document_attachments row; the row (marked
  `deduplicated` on a content-dedupe hit). `metadata` keeps the TS names: upload_source, journal_entry_id,
  journal_entry_line_id, linkBasis (why the document is the underlag of journal_entry_id, resolved by the caller with
  link_basis_columns; give it whenever journal_entry_id is given, ignored without one), idempotency_key (internal
  callers only: the row id becomes deterministic for (company, key, content)), doc_type (the type the caller already
  knows, a copy of a typed document: the classifier never types a booked document unprompted), dedupeByContent,
  extractionOwner, deferUploadedEvent.

  deferUploadedEvent: Accounted ran the document.uploaded subscribers after the HTTP response (after()) so a person
  did not wait on the paid extraction call. Here the whole emit becomes one worker job flushed after the request
  commits, so no subscriber, in-transaction or run_async, runs inside the upload (_emit_uploaded; DECISIONS
  bookkeeping.api.12)."""
  meta = metadata or {}
  user, company = str(user_id), str(company_id)
  buffer: bytes = file["buffer"]
  declared: str | None = file.get("type")
  await ensure_documents_bucket()

  if declared:
    magic_error = validate_document_magic_bytes(buffer, declared, allow_image_type_mismatch=True)
    if magic_error:
      raise DocumentServiceError(magic_error)
  stored_mime_type = resolve_stored_mime_type(buffer, declared)
  sha256_hash = compute_sha256(buffer)

  if meta.get("dedupeByContent"):
    hit, dedupe_error = await _dedupe_hit(session, company, sha256_hash)
    if dedupe_error is not None:
      # Fail closed: a broken lookup must never silently archive the duplicate the flag exists to prevent.
      raise RuntimeError(f"Content dedupe lookup failed: {pg_error_message(dedupe_error)}")
    if hit:
      return {**hit, "deduplicated": True}

  reserved_id = deterministic_document_id(company, meta["idempotency_key"], sha256_hash) if meta.get("idempotency_key") else None
  # Idempotent calls write a unique object key per attempt; the deterministic row arbitrates the race and the losing
  # object is removed before returning.
  storage_path = (
    build_reserved_document_storage_path(company, user, str(uuid.uuid4()), file["name"])
    if reserved_id
    else build_document_storage_path(company, user, file["name"], now_ms())
  )
  store = bucket()
  upload_error = await store.upload(storage_path, buffer, stored_mime_type or "application/octet-stream", upsert=False)
  if upload_error:
    raise RuntimeError(f"Failed to upload document: {upload_error}")

  journal_entry_id = str(meta["journal_entry_id"]) if meta.get("journal_entry_id") else None
  link_basis: LinkBasisColumns | dict[str, Any] = (meta.get("linkBasis") if journal_entry_id else None) or {}
  row, insert_error = await _insert_document(
    session,
    {
      "id": reserved_id or str(uuid.uuid4()),
      "user_id": user,
      "company_id": company,
      "storage_path": storage_path,
      "file_name": file["name"],
      "file_size_bytes": len(buffer),
      "mime_type": stored_mime_type,
      "sha256_hash": sha256_hash,
      "upload_source": meta.get("upload_source") or "file_upload",
      "digitization_date": _iso_ms(now_ms()),
      "journal_entry_id": journal_entry_id,
      "journal_entry_line_id": str(meta["journal_entry_line_id"]) if meta.get("journal_entry_line_id") else None,
      "link_basis": link_basis.get("link_basis"),
      "link_evidence": link_basis.get("link_evidence"),
      "doc_type": meta.get("doc_type"),
    },
  )
  if insert_error is not None or row is None:
    if reserved_id and pg_error_code(insert_error) == "23505":  # type: ignore[arg-type]
      try:
        async with session.begin_nested():
          concurrent = (
            (
              await session.execute(
                text(f"SELECT {DOCUMENT_ATTACHMENT_COLUMNS} FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
                {"id": reserved_id, "c": company},
              )
            )
            .mappings()
            .one_or_none()
          )
      except DBAPIError:
        concurrent = None
      if concurrent is not None:
        existing = pg_row(concurrent)
        await store.remove([storage_path])
        if existing["sha256_hash"] != sha256_hash or existing["journal_entry_id"] != journal_entry_id:
          raise RuntimeError("Idempotency key was already used for different document metadata")
        return existing
    # The just-uploaded object belongs to this failed call and no row references it.
    await store.remove([storage_path])
    # With its SQLSTATE, as in complete_pending_document_upload. A verifikat in a locked or closed year is refused here
    # by enforce_period_lock_documents; classify_error reads that text as DOC_UPLOAD_PERIOD_LOCKED for every door.
    raise db_error(insert_error, "Failed to create document record")

  await _emit_uploaded(session, row, user, company, meta.get("extractionOwner"), defer=meta.get("deferUploadedEvent") is True)
  return row


async def create_new_version(session: AsyncSession, user_id: str | UUID, company_id: str | UUID, original_id: str, file: dict[str, Any]) -> dict[str, Any]:
  """A new current version of a document (WORM: the old one is superseded) through documents'
  create_document_version (row lock, hash chain, supersede in one transaction). The new version lands under the
  original's company prefix. The original is read on `company_id` (the active company), where the TS read it
  through the caller's RLS: another company's document is 'original document not found'."""
  user = str(user_id)
  buffer: bytes = file["buffer"]
  declared: str | None = file.get("type")
  await ensure_documents_bucket()
  if declared:
    magic_error = validate_document_magic_bytes(buffer, declared, allow_image_type_mismatch=True)
    if magic_error:
      raise DocumentServiceError(magic_error)
  stored_mime_type = resolve_stored_mime_type(buffer, declared)
  sha256_hash = compute_sha256(buffer)

  try:
    async with session.begin_nested():
      original_company = (
        await session.execute(
          text("SELECT company_id::text FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": original_id, "c": str(company_id)},
        )
      ).scalar_one_or_none()
  except DBAPIError:
    original_company = None
  if not original_company:
    raise RuntimeError("Failed to create new version: original document not found")

  storage_path = build_document_storage_path(original_company, user, file["name"], now_ms())
  store = bucket()
  upload_error = await store.upload(storage_path, buffer, stored_mime_type or "application/octet-stream", upsert=False)
  if upload_error:
    raise RuntimeError(f"Failed to upload new version: {upload_error}")

  try:
    async with session.begin_nested():
      new_doc_id = await documents.create_document_version(
        session,
        UUID(user),
        UUID(original_id),
        storage_path,
        file["name"],
        len(buffer),
        stored_mime_type,
        sha256_hash,  # type: ignore[arg-type]
      )
  except PortStub:
    await store.remove([storage_path])
    raise
  except Exception as e:
    await store.remove([storage_path])
    message = pg_error_message(e) if isinstance(e, DBAPIError) else str(e)
    raise RuntimeError(f"Failed to create new version: {message}") from e

  row = (
    (await session.execute(text("SELECT * FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid)"), {"id": str(new_doc_id)}))
    .mappings()
    .one_or_none()
  )
  if row is None:
    raise RuntimeError("Failed to fetch new version record")
  return pg_row(row)


async def link_to_journal_entry(
  session: AsyncSession,
  company_id: str | UUID,
  document_id: str,
  journal_entry_id: str,
  link_basis: LinkBasisColumns | dict[str, Any],
  journal_entry_line_id: str | None = None,
) -> dict[str, Any]:
  """Anchor an existing document to a journal entry (and line). The entry must belong to the same company: a crafted
  id cannot anchor a document to another tenant's verifikation.

  `link_basis` is why the document is this verifikat's underlag: a person attaching it to an existing verifikat
  (user_confirmed), booking the verifikat from it (user_created), or the system attaching a record's own document
  (system_derived). The caller resolves it (link_basis_columns); required, so a new door cannot anchor an underlag
  without saying why. The link itself is permanent (BFL 5 kap 6 §)."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      entry = (
        await session.execute(
          text("SELECT id FROM journal_entries WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": journal_entry_id, "c": company},
        )
      ).first()
  except DBAPIError:
    entry = None
  if entry is None:
    raise RuntimeError("Failed to link document: journal entry not found")
  # The line FK, like the entry's, only requires existence, and the immutability trigger makes a set line pin permanent:
  # a line of another verifikat, or of another company's, must never be pinned here. The entry is company-checked above,
  # so a line on it is the company's.
  if journal_entry_line_id:
    try:
      async with session.begin_nested():
        line = (
          await session.execute(
            text("SELECT id FROM journal_entry_lines WHERE id = CAST(CAST(:line AS text) AS uuid) AND journal_entry_id = CAST(CAST(:je AS text) AS uuid)"),
            {"line": journal_entry_line_id, "je": journal_entry_id},
          )
        ).first()
    except DBAPIError:
      line = None
    if line is None:
      raise RuntimeError("Failed to link document: journal entry line not found on this journal entry")
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              UPDATE document_attachments
                 SET journal_entry_id = CAST(CAST(:je AS text) AS uuid), journal_entry_line_id = CAST(CAST(:line AS text) AS uuid),
                     link_basis = :basis, link_evidence = CAST(CAST(:evidence AS text) AS jsonb)
               WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)
              RETURNING *
            """),
            {
              "je": journal_entry_id,
              "line": journal_entry_line_id or None,
              "basis": link_basis["link_basis"],
              "evidence": _json_or_none(link_basis["link_evidence"]),
              "id": document_id,
              "c": company,
            },
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    # The immutability trigger refuses any change of a set link, whatever the holding verifikat's status: a conflict the
    # caller can name (409), not a server failure.
    if is_document_immutability_refusal(pg_error_message(e)):
      raise DocumentAlreadyLinkedError(document_id) from e
    raise RuntimeError(f"Failed to link document: {pg_error_message(e)}") from e
  if len(row) != 1:
    # .single() on zero rows: PostgREST's PGRST116 message.
    raise RuntimeError("Failed to link document: JSON object requested, multiple (or no) rows returned")
  return pg_row(row[0])


RETENTION_REFUSAL_MESSAGE = "Underlaget kan inte tas bort på grund av Bokföringslagens bevarandekrav (7 kap 2§)."


@dataclass(slots=True)
class DeleteDocumentResult:
  """`{ok: true, document, discardedInboxItemIds}` (the inbox items that carried only this document and went with it)
  or `{ok: false, reason, status, message}` (plus block and code for a pin)."""

  ok: bool
  document: dict[str, Any] | None = None
  reason: str | None = None
  status: int | None = None
  message: str | None = None
  block: str | None = None
  code: str | None = None
  discarded_inbox_item_ids: list[str] = field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    if self.ok:
      return {"ok": True, "document": self.document, "discardedInboxItemIds": self.discarded_inbox_item_ids}
    out: dict[str, Any] = {"ok": False, "reason": self.reason}
    if self.block is not None:
      out["block"] = self.block
      out["code"] = self.code
    out["status"] = self.status
    out["message"] = self.message
    return out


async def _discard_emptied_inbox_items(session: AsyncSession, company_id: str, document_id: str, item_ids: list[str]) -> None:
  """Delete the inbox items that carried only the deleted document. The guards repeat the rule so an item booked,
  converted, matched or given another file in between stays. The document is gone either way: a failure is logged and
  leaves the item as before."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          DELETE FROM invoice_inbox_items
           WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND document_id IS NULL
             AND created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL AND matched_transaction_id IS NULL
        """),
        {"c": company_id, "ids": item_ids},
      )
  except DBAPIError as e:
    log.error(  # noqa: TRY400 (create_logger, not logging)
      "inbox item left by a deleted document was not removed", e, {"companyId": company_id, "documentId": document_id, "inboxItemIds": item_ids}
    )


async def remove_unnamed_document_objects(session: AsyncSession, company_id: str, document_id: str, paths: list[str]) -> str | None:
  """Remove a deleted document's objects: its stored key and that key's other layout (a legacy key's company-scoped
  copy, or the legacy key a repointed row was copied from), so no readable orphan copy of an erased document stays,
  and the viewer's preview. A key another row of any company still names is kept: one stored file can be the underlag
  of several rows, and those are kept for the retention period. When that cannot be read, only the preview goes.
  Answers the storage error's message, None when the objects are gone."""
  preview = documents.preview_path(company_id, document_id)
  try:
    async with session.begin_nested():
      named = {
        r[0]
        for r in await session.execute(
          text("SELECT storage_path FROM document_attachments WHERE storage_path = ANY(CAST(:keys AS text[]))"), {"keys": [p for p in paths if p != preview]}
        )
      }
  except DBAPIError as e:
    log.warn("document file kept: rows naming it could not be read", {"companyId": company_id, "documentId": document_id, "reason": pg_error_message(e)})
    return await bucket().remove([preview])
  return await bucket().remove([p for p in paths if p not in named])


async def delete_document(session: AsyncSession, company_id: str | UUID, document_id: str) -> dict[str, Any]:
  """Delete a document if and only if nothing holds it (documents' documentDeleteRefusal, shared with the Arkiv
  record's offer). BFL 7 kap 2§: a document attached to a verifikation is räkenskapsinformation (supersede it with
  create_new_version instead); block_document_deletion() is the DB backstop. A record pinning it through a RESTRICT
  FK between the pin read and the delete is still refused by the database, raised with its SQLSTATE. An unbooked inbox
  item whose only file this was goes with it (inbox_items_left_empty, crm#1565): the foreign key only nulls its
  document_id, which left a "Väntar på dig" item with no underlag behind. Returns the DeleteDocumentResult as a dict."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      found = (
        (
          await session.execute(
            text("""
              SELECT id::text AS id, file_name, storage_path, journal_entry_id::text AS journal_entry_id,
                     journal_entry_line_id::text AS journal_entry_line_id, user_id::text AS user_id
                FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": document_id, "c": company},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    found = None
  if found is None:
    return DeleteDocumentResult(ok=False, reason="not_found", status=404, message="Underlaget hittades inte.").to_dict()
  doc = dict(found)

  # The verifikat link needs no further read; the other pins are read only for a document it lets go.
  pins = await documents.read_document_delete_pins(session, company, document_id) if documents.can_delete_document(doc) else None
  refusal = documents.document_delete_refusal(doc, pins if pins is not None else documents.DocumentDeletePins())
  if refusal is not None:
    return DeleteDocumentResult(
      ok=False,
      reason="linked_to_entry" if refusal.block == "verifikat" else "pinned",
      block=refusal.block,
      code=refusal.code,
      status=409,
      message=refusal.message,
    ).to_dict()

  try:
    async with session.begin_nested():
      await session.execute(
        text("DELETE FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"id": document_id, "c": company},
      )
  except DBAPIError as e:
    message = pg_error_message(e)
    # block_document_deletion() spells the law without its ö ("Bokforingslagen"): match either spelling.
    if re.search("Bokf[öo]ringslagen|retention", message):
      return DeleteDocumentResult(
        ok=False, reason="linked_to_entry", block="verifikat", code=documents.DOC_DELETE_LINKED_CODE, status=409, message=RETENTION_REFUSAL_MESSAGE
      ).to_dict()
    # Keep the driver's code and text: a RESTRICT pin is a 23503 the foreign-key refusal mapping answers.
    raise db_error(e, None) from e

  # Read before the delete: the foreign key has nulled their document_id now.
  discarded = inbox_items_left_empty(document_id, pins.inbox_items) if pins is not None else []
  if discarded:
    await _discard_emptied_inbox_items(session, company, document_id, discarded)

  if doc["storage_path"]:
    # Accounted's row DELETE was its own committed call and the objects went only afterwards; here the removal is a
    # worker job flushed after the request commits, and the job keeps the objects if the row is still there (a
    # rolled-back request). Outside a JobQueueManager (scripts) there is no later point to hand it to, so it runs now.
    keys = [*document_storage_path_candidates(doc["storage_path"], company), legacy_source_of_document_key(doc["storage_path"], company, doc["user_id"])]
    paths = [*(key for key in keys if key), documents.preview_path(company, doc["id"])]
    queue = _after_commit_queue()
    if queue is None:
      await remove_unnamed_document_objects(session, company, doc["id"], paths)
    else:
      queue.enqueue_job(REMOVE_DELETED_OBJECTS_ACTOR, company, doc["id"], paths)

  await event_bus.emit(
    event(DocumentDeleted(document=DocumentRef(id=doc["id"], file_name=doc["file_name"]), user_id=doc["user_id"], company_id=company)),
    session=session,
  )
  return DeleteDocumentResult(ok=True, document={"id": doc["id"], "file_name": doc["file_name"]}, discarded_inbox_item_ids=discarded).to_dict()
