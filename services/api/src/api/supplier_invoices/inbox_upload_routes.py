"""The invoice-inbox upload routes (src/extensions/general/invoice-inbox/index.ts, purchasing.api.02): the multipart
upload, the two-step direct-to-storage upload (signed URL), attaching a document to an existing item, and re-running
the extraction on a stored document.

A hosted function body was capped at 4.5 MB before the route ran, so a scanned PDF above that could never reach
/upload (#1551): the browser asks /upload/create for a short-lived signed URL, PUTs the bytes straight to storage and
hands the reservation to /upload/complete, which reads the object back, hashes and archives it. The quota is charged on
create only: complete cannot mint anything create did not pay for.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import Response

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping import document_service
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import error_message
from api.common.structured_errors import has_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZInt, ZodModel, ZString, gte, max_len, min_len, trim
from api.common.zod import uuid as zuuid
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.documents import repository
from api.integrations.types import ExtensionContext
from api.rate_limit.inbox import InboxLimitResult
from api.supplier_invoices import service as purchasing
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.extract_invoice_fields import empty_result
from api.supplier_invoices.inbox_common import check_inbox_quota, error_log, extension_log, mb, path_id, respond, retry_after_header, unauthorized
from api.supplier_invoices.mirror_extraction import mirror_extraction_to_document
from api.suppliers.match import match_supplier_id


class CreateSignedUploadSchema(ZodModel):
  """size_bytes is the browser's own report: the server re-measures on completion, this only refuses the obviously
  oversized before a URL is handed out. file_name must be identical in both steps (it is part of the storage key)."""

  file_name: Annotated[ZString, trim(), min_len(1), max_len(255)]
  mime_type: Annotated[ZString, trim(), min_len(1), max_len(120)]
  size_bytes: Annotated[ZInt, gte(1)]


class CompleteSignedUploadSchema(ZodModel):
  upload_id: Annotated[ZString, zuuid()]
  file_name: Annotated[ZString, trim(), min_len(1), max_len(255)]
  mime_type: Annotated[ZString, trim(), min_len(1), max_len(120)]
  matched_transaction_id: Annotated[ZString, zuuid()] | None = OMIT
  skip_extraction: ZBool = OMIT


def _rate_limited(limit: InboxLimitResult) -> Response:
  minute = limit.scope == "minute"
  return respond(
    {
      "error": {
        "code": "RATE_LIMITED",
        "message": "För många uppladdningar på kort tid. Försök igen om en stund." if minute else "Dagsgränsen för uppladdningar är nådd. Försök igen imorgon.",
        "message_en": "Too many uploads in a short time. Try again in a moment." if minute else "The daily upload limit has been reached. Try again tomorrow.",
      },
      "retry_after": limit.retry_after_sec,
    },
    429,
    retry_after_header(limit),
  )


def _too_large(request_id: str | None = None) -> Response:
  return error_response_from_code(
    "INBOX_UPLOAD_TOO_LARGE",
    error_log,
    request_id=request_id,
    message_sv=f"Filen är för stor. Maxstorlek är {mb(pipeline.MAX_FILE_SIZE)} MB.",
    message_en=f"File exceeds the {mb(pipeline.MAX_FILE_SIZE)} MB size limit.",
  )


def _unsupported(mime: str | None, request_id: str | None = None, *, named: bool = False) -> Response:
  sv = mime if named else (mime or "okänd")
  en = mime if named else (mime or "unknown")
  return error_response_from_code(
    "INBOX_UPLOAD_UNSUPPORTED_TYPE",
    error_log,
    request_id=request_id,
    message_sv=f"Filtypen stöds inte: {sv}. Tillåtna format: PDF, JPEG, PNG, HEIC och WebP.",
    message_en=f"Unsupported file type: {en}. Allowed: PDF, JPEG, PNG, HEIC, WebP.",
  )


def _form_file(form: Any) -> UploadFile | None:
  file = form.get("file")
  return file if isinstance(file, UploadFile) else None


def _thrown_message(error: BaseException) -> str | None:
  """`error instanceof Error && error.message.trim() ? error.message : null`."""
  message = error_message(error)
  return message if message.strip() else None


def _signed_upload_failure(error: BaseException, ctx: ExtensionContext, step: str) -> Response:
  """A 42501 on the document insert (a viewer: the storage policy admits bytes on membership alone), an expired or
  never-written reservation and the document service's content verdicts get their own codes; everything else is
  INBOX_UPLOAD_FAILED with the registry copy, the raw message only in the log."""
  reason = error_message(error)
  ctx.log.error(f"[invoice-inbox/{step}] Failed", {"error": reason})
  code = getattr(error, "code", None) or getattr(error, "sqlstate", None)
  code = code if isinstance(code, str) else None
  if code == "42501":
    return error_response_from_code("INBOX_UPLOAD_NOT_PERMITTED", error_log, request_id=ctx.request_id, reason=reason)
  if code and has_error_entry(code):
    message_sv = getattr(error, "message_sv", None) or getattr(error, "messageSv", None)
    return error_response_from_code(
      code, error_log, request_id=ctx.request_id, reason=reason, message_sv=message_sv if isinstance(message_sv, str) and message_sv.strip() else None
    )
  return error_response_from_code("INBOX_UPLOAD_FAILED", error_log, request_id=ctx.request_id, reason=reason)


async def _tx_in_company(ctx: ExtensionContext, transaction_id: str) -> tuple[bool, dict[str, Any] | None]:
  """Whether the transaction belongs to this company, and the read's error."""
  fetched = await repository.fetch(
    ctx.session, "SELECT id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": transaction_id, "c": ctx.company_id}
  )
  return fetched.first is not None, fetched.error


# ── POST /upload ──────────────────────────────────────────────────────────────────────────────────────────────────


async def upload(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()

  # Per-company rate limit (30/min, 500/day): defense against script floods and compromised sessions.
  limit = await check_inbox_quota(ctx.session, ctx.company_id)
  if not limit.ok:
    return _rate_limited(limit)

  form = await request.form()
  file = _form_file(form)
  raw_tx = form.get("matched_transaction_id")
  matched_transaction_id = raw_tx if isinstance(raw_tx, str) and raw_tx else None
  # Opt-out of the built-in extraction: an agent with its own pipeline uploads, then PUTs /items/:id/extracted-data.
  skip_extraction = form.get("skip_extraction") in ("true", "1")

  if file is None:
    return error_response_from_code("INBOX_UPLOAD_NO_FILE", error_log)
  if (file.size or 0) > pipeline.MAX_FILE_SIZE:
    return _too_large()
  if (file.content_type or "") not in pipeline.UPLOAD_ALLOWED_MIME_TYPES:
    return _unsupported(file.content_type)

  # The transaction must belong to this company before the extraction budget is spent.
  if matched_transaction_id:
    found, tx_error = await _tx_in_company(ctx, matched_transaction_id)
    if tx_error is not None:
      return respond({"error": tx_error.get("message")}, 500)
    if not found:
      return error_response_from_code("INBOX_UPLOAD_TX_NOT_IN_COMPANY", error_log)

  try:
    buffer = await file.read()
    # Staged upload: the row lands as 'processing' and the response returns before the model runs.
    result = await pipeline.upload_and_extract(
      ctx.session,
      ctx.user_id,
      ctx.company_id,
      {"name": file.filename or "", "buffer": buffer, "type": file.content_type or ""},
      "upload",
      None,
      matched_transaction_id,
      {"skipExtraction": skip_extraction, "deferExtraction": True},
    )
    return respond({"data": result})
  except Exception as error:
    extension_log.error("[invoice-inbox/upload] Failed:", {"error": error_message(error)})
    # The document service raises its user-facing failures in Swedish; the registry copy stands in otherwise.
    message = _thrown_message(error)
    return respond(
      {"error": {"code": "INBOX_UPLOAD_FAILED", "message": message or "Uppladdningen misslyckades. Försök igen.", "message_en": message or "Upload failed."}},
      500,
    )


# ── POST /upload/create, /upload/complete ─────────────────────────────────────────────────────────────────────────


async def upload_create(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()

  limit = await check_inbox_quota(ctx.session, ctx.company_id)
  if not limit.ok:
    return _rate_limited(limit)

  try:
    body = await validate_body(request, CreateSignedUploadSchema)
  except ValidationFailed as failed:
    return failed.response

  if body.mime_type not in pipeline.UPLOAD_ALLOWED_MIME_TYPES:
    return _unsupported(body.mime_type, ctx.request_id, named=True)
  if body.size_bytes > pipeline.MAX_FILE_SIZE:
    return _too_large(ctx.request_id)

  try:
    upload_id = str(uuid.uuid4())
    reservation = await document_service.create_pending_document_upload(ctx.company_id, ctx.user_id, upload_id, body.file_name)
    # The raw storage URL, not the same-origin proxy: the proxy buffers the PUT body under the very ceiling this route
    # exists to get around.
    return respond({"data": {"upload_id": reservation["uploadId"], "upload_url": reservation["signedUrl"], "expires_at": reservation["expiresAt"]}})
  except Exception as error:
    return _signed_upload_failure(error, ctx, "upload/create")


async def _find_inbox_item_for_document(ctx: ExtensionContext, document_id: str) -> dict[str, Any] | None:
  """The item already filed for an archived document, in the /upload response shape: a retried /upload/complete
  (lost response) converges on the same document and must not file a second item."""
  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, status, extracted_data, matched_supplier_id, matched_transaction_id, extraction_skipped
        FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(:d AS uuid) ORDER BY created_at ASC LIMIT 1
    """,
    {"c": ctx.company_id, "d": document_id},
  )
  if fetched.error is not None:
    raise RuntimeError(f"Completed-upload lookup failed: {fetched.error.get('message')}")
  row = fetched.first
  if row is None:
    return None
  return {
    "document_id": document_id,
    "inbox_item_id": str(row["id"]),
    "status": row["status"],
    "extracted_data": row.get("extracted_data"),
    "matched_supplier_id": row.get("matched_supplier_id"),
    "matched_transaction_id": row.get("matched_transaction_id"),
    "extraction_skipped": row.get("extraction_skipped") is True,
    "skip_reason": None,
    "page_count": None,
    "already_completed": True,
  }


async def upload_complete(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()

  try:
    body = await validate_body(request, CompleteSignedUploadSchema)
  except ValidationFailed as failed:
    return failed.response
  upload_id, file_name, mime_type = body.upload_id, body.file_name, body.mime_type
  matched_transaction_id = body.matched_transaction_id
  skip_extraction = body.skip_extraction is True

  # The declared type drives the magic-byte check on completion, so it is gated like the multipart file type.
  if mime_type not in pipeline.UPLOAD_ALLOWED_MIME_TYPES:
    return _unsupported(mime_type, ctx.request_id, named=True)

  if matched_transaction_id:
    found, tx_error = await _tx_in_company(ctx, matched_transaction_id)
    if tx_error is not None:
      return error_response(tx_error, error_log, request_id=ctx.request_id)
    if not found:
      return error_response_from_code("INBOX_UPLOAD_TX_NOT_IN_COMPANY", error_log, request_id=ctx.request_id)

  try:
    # Idempotent: the document id IS the upload id.
    existing = await _find_inbox_item_for_document(ctx, upload_id)
    if existing is not None:
      return respond({"data": existing})

    completed = await document_service.complete_pending_document_upload(
      ctx.session,
      ctx.company_id,
      ctx.user_id,
      upload_id,
      file_name,
      mime_type,
      None,
      # The same content dedupe the multipart route gets from upload_document.
      {"extractionOwner": "invoice-inbox", "uploadSource": "file_upload", "dedupeByContent": True},
    )
    # From here on this is the multipart route: same staged extraction, same row, same response shape.
    result = await pipeline.process_archived_document(
      ctx.session,
      ctx.user_id,
      ctx.company_id,
      completed.document,
      {"name": file_name, "buffer": completed.buffer, "type": mime_type},
      "upload",
      None,
      matched_transaction_id,
      {"skipExtraction": skip_extraction, "deferExtraction": True},
    )
    return respond({"data": result})
  except Exception as error:
    return _signed_upload_failure(error, ctx, "upload/complete")


# ── POST /items/:id/attach-document ───────────────────────────────────────────────────────────────────────────────


async def _history(ctx: ExtensionContext, event: AppendEventInput, failure: str) -> None:
  try:
    await append_processing_history_with_session(ctx.session, event)
  except Exception as err:
    extension_log.error(failure, {"error": error_message(err)})


async def attach_document(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  form = await request.form()
  file = _form_file(form)
  if file is None:
    return error_response_from_code("INBOX_UPLOAD_NO_FILE", error_log)
  if (file.size or 0) > pipeline.MAX_FILE_SIZE:
    return _too_large()
  if (file.content_type or "") not in pipeline.UPLOAD_ALLOWED_MIME_TYPES:
    return _unsupported(file.content_type)

  item = (
    await repository.fetch(
      ctx.session,
      "SELECT id, document_id, status, correlation_id, created_supplier_invoice_id FROM invoice_inbox_items "
      + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": item_id, "c": ctx.company_id},
    )
  ).first
  if item is None:
    return respond({"error": "Inbox item not found"}, 404)
  if item.get("created_supplier_invoice_id"):
    return respond({"error": "Redan bokfört, kan inte ersätta bilden."}, 409)
  if item.get("document_id"):
    return respond({"error": "Posten har redan en bilaga."}, 409)

  try:
    buffer = await file.read()
    # This route extracts below and mirrors onto the document row; the extraction handler must not race it.
    doc = await document_service.upload_document(
      ctx.session,
      ctx.user_id,
      ctx.company_id,
      {"name": file.filename or "", "buffer": buffer, "type": file.content_type or ""},
      {"upload_source": "file_upload", "extractionOwner": "invoice-inbox"},
    )

    # Same page handling as /upload (#553); a sandbox skips the model unconditionally.
    mime_type = doc.get("mime_type") or file.content_type or ""
    max_pages = pipeline.max_pages_for_auto_extract()
    page_count = pipeline.count_pdf_pages(buffer) if mime_type == "application/pdf" else None
    gated = page_count is not None and page_count > max_pages
    sandbox = await pipeline.is_sandbox_company(ctx.session, ctx.company_id)
    # Paid-tier gate, the same paywall as the shared upload path.
    has_ai = await capabilities.has_capability(ctx.session, ctx.company_id, CAPABILITY.ai)
    sliced = pipeline.slice_pdf_for_extraction(buffer, max_pages) if gated and has_ai and not sandbox else None
    skip_reason = "no_ai_entitlement" if not has_ai else "sandbox" if sandbox else "too_many_pages" if gated and sliced is None else None
    skip_extraction = skip_reason is not None

    extraction: dict[str, Any] = (
      {"data": empty_result(), "rawText": None, "model": None, "skipped": None}
      if skip_extraction
      else await purchasing.extract_invoice_fields(
        buffer=sliced if sliced is not None else buffer,
        mime_type=mime_type,
        file_name=file.filename or "",
        own_company=await purchasing.fetch_own_company_identity(ctx.session, ctx.company_id),
      )
    )
    extracted = extraction["data"]
    if not skip_extraction and sliced is not None and page_count is not None:
      extracted["pages"] = {"total": page_count, "analyzed": max_pages}
    doc_id = str(doc["id"])
    await mirror_extraction_to_document(
      ctx.session,
      doc_id,
      {"data": extracted, "rawText": extraction.get("rawText"), "model": extraction.get("model"), "skipped": skip_reason or extraction.get("skipped")},
    )

    linked = await repository.fetch(
      ctx.session,
      """
        UPDATE invoice_inbox_items SET document_id = CAST(:d AS uuid), extracted_data = CAST(:data AS jsonb), extraction_skipped = :skipped
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {"d": doc_id, "data": pipeline._jsonb(extracted), "skipped": skip_extraction, "id": item_id, "c": ctx.company_id},
    )
    if linked.error is not None:
      return respond({"error": linked.error.get("message")}, 500)

    if item.get("correlation_id"):
      await _history(
        ctx,
        AppendEventInput(
          company_id=ctx.company_id,
          correlation_id=str(item["correlation_id"]),
          aggregate_type="Document",
          aggregate_id=doc_id,
          event_type="DocumentIngested",
          payload={
            "channel": "upload",
            "document_id": doc_id,
            "inbox_item_id": item_id,
            "mime_type": mime_type,
            "size_bytes": file.size,
            "attached_to_existing": True,
          },
          actor={"type": "user", "id": ctx.user_id},
          occurred_at=datetime.now(UTC),
        ),
        "[invoice-inbox/attach-document] appendProcessingHistory failed:",
      )

    return respond(
      {
        "data": {
          "document_id": doc_id,
          "inbox_item_id": item_id,
          "extracted_data": extracted,
          "extraction_skipped": skip_extraction,
          "skip_reason": skip_reason,
          "page_count": page_count,
        }
      }
    )
  except Exception as error:
    extension_log.error("[invoice-inbox/attach-document] Failed:", {"error": error_message(error)})
    message = _thrown_message(error)
    return respond(
      {
        "error": {
          "code": "INBOX_ATTACH_FAILED",
          "message": message or "Bilagan kunde inte kopplas. Försök igen.",
          "message_en": message or "Failed to attach the document.",
        }
      },
      500,
    )


# ── POST /items/:id/retry-extraction ──────────────────────────────────────────────────────────────────────────────


async def retry_extraction(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()

  # CPU-heavy and synchronous: on the same per-company quota as a fresh upload.
  limit = await check_inbox_quota(ctx.session, ctx.company_id)
  if not limit.ok:
    return respond(
      {
        "error": "För många tolkningsförsök på kort tid. Försök igen om en stund."
        if limit.scope == "minute"
        else "Dagsgränsen för tolkningar är nådd. Försök igen imorgon.",
        "retry_after": limit.retry_after_sec,
      },
      429,
      retry_after_header(limit),
    )

  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  item = (
    await repository.fetch(
      ctx.session,
      "SELECT id, document_id, correlation_id, created_supplier_invoice_id FROM invoice_inbox_items "
      + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": item_id, "c": ctx.company_id},
    )
  ).first
  if item is None:
    return respond({"error": "Inbox item not found"}, 404)
  if item.get("created_supplier_invoice_id"):
    return respond({"error": "Redan bokfört, kan inte köra om tolkningen."}, 409)
  if not item.get("document_id"):
    return respond({"error": "Ingen bilaga att tolka om."}, 400)
  document_id = str(item["document_id"])

  # An explicit "run AI OCR now": without the `ai` capability it is a hard 403, never a silent empty result.
  if not await capabilities.has_capability(ctx.session, ctx.company_id, CAPABILITY.ai):
    return capabilities.capability_blocked_response(CAPABILITY.ai)
  if await pipeline.is_sandbox_company(ctx.session, ctx.company_id):
    return respond({"error": "AI-tolkning är inte tillgänglig i sandlådan."}, 409)

  doc = (
    await repository.fetch(
      ctx.session,
      "SELECT storage_path, mime_type, file_name FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": document_id, "c": ctx.company_id},
    )
  ).first
  if doc is None:
    return respond({"error": "Bilagan kunde inte hittas."}, 404)

  # The company-scoped row fetch above is the authorization; the object is read with the service credentials.
  stored = await document_service.download_document_object(doc["storage_path"], ctx.company_id)
  if stored.error is not None or stored.data is None:
    extension_log.error("[invoice-inbox/retry-extraction] download failed:", {"error": stored.error})
    return respond({"error": "Kunde inte ladda ner bilagan."}, 500)

  try:
    extraction = await purchasing.extract_invoice_fields(
      buffer=stored.data,
      mime_type=doc["mime_type"],
      file_name=doc["file_name"],
      own_company=await purchasing.fetch_own_company_identity(ctx.session, ctx.company_id),
    )
    extracted = extraction["data"]
    await mirror_extraction_to_document(
      ctx.session,
      document_id,
      {"data": extracted, "rawText": extraction.get("rawText"), "model": extraction.get("model"), "skipped": extraction.get("skipped")},
    )

    # Re-running the extraction re-runs the match ("Tolka om" must be able to produce a link); only a positive match
    # is written, so a supplier picked by hand survives a retry that finds nothing.
    matched_supplier_id = await match_supplier_id(ctx.session, ctx.company_id, extracted.get("supplier") or {})
    # Retry is user-initiated and bypasses the page-count gate by design.
    sets = "status = 'received', error_message = NULL, extracted_data = CAST(:data AS jsonb), extraction_skipped = false"
    if matched_supplier_id:
      sets += ", matched_supplier_id = CAST(:s AS uuid)"
    updated = await repository.fetch(
      ctx.session,
      f"UPDATE invoice_inbox_items SET {sets} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"data": pipeline._jsonb(extracted), "s": matched_supplier_id, "id": item_id, "c": ctx.company_id},
    )
    if updated.error is not None:
      return respond({"error": updated.error.get("message")}, 500)

    if item.get("correlation_id"):
      await _history(
        ctx,
        AppendEventInput(
          company_id=ctx.company_id,
          correlation_id=str(item["correlation_id"]),
          aggregate_type="Document",
          aggregate_id=document_id,
          event_type="DocumentExtractionRetried",
          payload={"inbox_item_id": item_id, "document_id": document_id},
          actor={"type": "user", "id": ctx.user_id},
          occurred_at=datetime.now(UTC),
        ),
        "[invoice-inbox/retry-extraction] history append failed:",
      )

    return respond({"data": {"extracted_data": extracted}})
  except Exception as error:
    extension_log.error("[invoice-inbox/retry-extraction] extraction failed:", {"error": error_message(error)})
    message = error_message(error) or "Tolkning misslyckades"
    await repository.fetch(
      ctx.session,
      "UPDATE invoice_inbox_items SET status = 'error', error_message = :m WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"m": message, "id": item_id, "c": ctx.company_id},
    )
    return respond({"error": message}, 500)
