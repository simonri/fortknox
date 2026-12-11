# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The documents routes (ports of src/app/api/documents/**/route.ts, documents.api.01), at Accounted's paths minus
/api:

  POST   /documents                              upload to the WORM archive (multipart)
  GET    /documents                              list the company's documents
  GET    /documents/counts                       underlag counts per verifikat
  GET    /documents/inbox-available              inbox documents that can be attached as underlag
  GET    /documents/search                       full-text search over the page text
  GET    /documents/{id}                         metadata and a signed download URL
  DELETE /documents/{id}                         remove an unlinked document
  POST   /documents/{id}/admission               admit or discard a held document
  POST   /documents/{id}/classification          a person sets the document's type
  POST   /documents/{id}/detach                  detach a duplicate underlag from its verifikat
  GET    /documents/{id}/extraction              the current record
  POST   /documents/{id}/extraction/fields       a person settles fields of the record
  GET    /documents/{id}/extraction-status       the extraction's polling status
  GET    /documents/{id}/inline                  the file itself, for an <iframe>/<img>
  GET    /documents/{id}/integrity               the stored bytes against the declared type
  POST   /documents/{id}/link                    anchor the document to a verifikat
  GET    /documents/{id}/links                   the live links to parties, agreements, assets
  POST   /documents/{id}/links                   a person links the document
  DELETE /documents/{id}/links/{link_id}         retire a link
  GET    /documents/{id}/pipeline                where an upload is on its way
  GET    /documents/{id}/text                    the pages as Arkiv read them
  GET    /documents/{id}/versions                the version chain
  POST   /documents/{id}/versions                a new version

Accounted read through the user's Supabase client (RLS plus an explicit company filter) and wrote through the service
role. Here every statement is the request's, filtered on the active company as the TS filtered it. A read that fails
in the database answers as the TS's `{ error }` branch did (repository.fetch keeps the transaction usable).
"""

import math
import re
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.agent import service as operations
from api.ai import get_ai_status
from api.ai.call_limit import with_ai_deadline
from api.arkiv import service as arkiv
from api.bookkeeping import service as bookkeeping
from api.common.api_schemas.salary import LinkDocumentSchema
from api.common.content_disposition import content_disposition
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code, is_period_lock_refusal
from api.common.js_error import database_error_fields
from api.common.js_regex import js_re
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import safe_parse
from api.documents import inkorg_flag, preview, repository, service
from api.documents.classify.classify import record_human_classification
from api.documents.classify.set_type import set_document_type_by_person
from api.documents.classify.taxonomy import is_doc_type
from api.documents.extraction_status import derive_extraction_status
from api.documents.js_number import js_parse_int
from api.documents.read import image
from api.documents.schemas import AdmissionBody, ClassificationBody, ExtractionFieldsBody, LinksBody, PipelineQuery, SearchQuery
from api.documents.upload_types import declared_document_type
from api.events import bus
from api.events.types import DocumentAccessed, DocumentRef, event
from api.integrations.registry import extension_registry
from api.transactions import service as transactions

router = APIRouter(tags=["documents"])


def _json(body: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(body), status_code=status_code)


def _error(message: Any, status_code: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status_code)


def _not_found() -> JSONResponse:
  return _error("Not found", 404)


def _message(error: Any) -> Any:
  """getErrorMessage(error) for the `{ error }` bodies: the dashboard's Swedish sentence for a driver error."""
  return get_error_message(error)


# ── POST/GET /documents ──────────────────────────────────────────────────────────────────────────────────────────

# Whitelisted upload sources: arbitrary strings from formData would otherwise land in the upload_source column;
# unknown values fall back to the default rather than 400ing an otherwise-valid upload.
_VALID_SOURCES = ("camera", "file_upload", "email", "e_invoice", "scan", "api", "system")
_SIZE_REFUSAL = re.compile(r"storlek|stor|MB", re.IGNORECASE)
_PERIOD_LOCKED = re.compile(r"locked/closed fiscal period|Bokföringen är låst", re.IGNORECASE)
_INVALID_CONTENT = re.compile(r"kunde inte verifieras|matchar inte den angivna filtypen", re.IGNORECASE)


def _form_file(form: Any) -> UploadFile | None:
  file = form.get("file")
  return file if isinstance(file, UploadFile) else None


def _form_text(form: Any, key: str) -> str | None:
  value = form.get(key)
  return value if isinstance(value, str) else None


@router.post("/documents", summary="Upload a document", response_model=None)
@with_route_context("document.upload", require_write=True)
async def upload_document(request: Request, ctx: RouteContext) -> Response:
  log, request_id = ctx.log, ctx.request_id
  form = await request.form()
  file = _form_file(form)
  if file is None:
    return error_response_from_code("DOC_UPLOAD_NO_FILE", log, request_id=request_id)

  content = await file.read()
  # A HEIC dropped from a Mac arrives with no declared type: the extension says what it is, the bytes are verified.
  declared_type = declared_document_type({"name": file.filename, "type": file.content_type or ""})
  validation_error = bookkeeping.validate_document_file({"size": len(content), "type": declared_type})
  if validation_error:
    # The validator returns a Swedish string. Bucket the failure into a size or type code based on its content.
    code = "DOC_UPLOAD_TOO_LARGE" if _SIZE_REFUSAL.search(validation_error) else "DOC_UPLOAD_UNSUPPORTED_TYPE"
    return error_response_from_code(
      code, log, request_id=request_id, details={"reason": validation_error, "sizeBytes": len(content), "mimeType": declared_type}
    )

  op_log = log.bind(filename=file.filename, sizeBytes=len(content))
  try:
    raw_source = _form_text(form, "upload_source")
    upload_source = raw_source if raw_source in _VALID_SOURCES else "file_upload"
    journal_entry_id = _form_text(form, "journal_entry_id")
    journal_entry_line_id = _form_text(form, "journal_entry_line_id")
    document = await bookkeeping.upload_document(
      ctx.session,
      ctx.user.id,
      ctx.company_id,
      {"name": file.filename or "", "buffer": content, "type": declared_type},
      {
        "upload_source": upload_source,
        "journal_entry_id": journal_entry_id or None,
        "journal_entry_line_id": journal_entry_line_id or None,
        # The response is the stored row and nothing else; extraction is read later through
        # /documents/{id}/extraction-status, which reports 'running' until the handler stamps the row.
        "deferUploadedEvent": True,
      },
    )
    return _json({"data": document})
  except Exception as err:
    message = str(err)
    # The DB trigger rejects inserts whose journal_entry_id points at an entry in a closed/locked period.
    if _PERIOD_LOCKED.search(message):
      return error_response_from_code("DOC_UPLOAD_PERIOD_LOCKED", op_log, request_id=request_id, details={"reason": _message(err)})
    # Magic-byte validation rejections are a client problem, not a storage failure.
    if _INVALID_CONTENT.search(message):
      op_log.warning("document upload rejected by content validation", reason=message)
      return error_response_from_code("DOC_UPLOAD_INVALID_CONTENT", op_log, request_id=request_id, details={"reason": _message(err)})
    # The raw message can leak storage-layer internals, so the client only gets the generic code + requestId.
    op_log.error("document upload failed", error=repr(err))
    return error_response_from_code("DOC_UPLOAD_STORAGE_FAILED", op_log, request_id=request_id)


@router.get("/documents", summary="List documents", response_model=None)
@with_route_context("document.list")
async def list_documents(request: Request, ctx: RouteContext) -> Response:
  params = request.query_params
  journal_entry_id = params.get("journal_entry_id")
  current_only = params.get("current_only") != "false"
  # Clamp pagination: parseInt('abc') is NaN and unbounded limits let a caller demand the whole table in one page.
  raw_limit = js_parse_int(params.get("limit") or "50")
  limit = min(max(raw_limit, 1), 500) if raw_limit is not None else 50
  raw_offset = js_parse_int(params.get("offset") or "0")
  offset = raw_offset if raw_offset is not None and raw_offset >= 0 else 0

  filters = ["company_id = :c"]
  values: dict[str, Any] = {"c": ctx.company_id, "limit": limit, "offset": offset}
  if journal_entry_id:
    filters.append("journal_entry_id = CAST(CAST(:je AS text) AS uuid)")
    values["je"] = journal_entry_id
  if current_only:
    filters.append("is_current_version = true")
  where = " AND ".join(filters)
  fetched = await repository.fetch(
    ctx.session,
    f"SELECT *, count(*) OVER () AS _count FROM document_attachments WHERE {where} ORDER BY created_at DESC LIMIT :limit OFFSET :offset",
    values,
  )
  if fetched.error is not None:
    ctx.log.error("document list failed", error=fetched.error)
    return error_response(fetched.error, ctx.log, request_id=ctx.request_id)
  count = fetched.rows[0]["_count"] if fetched.rows else None
  if count is None:
    counted = await repository.fetch(ctx.session, f"SELECT count(*) AS n FROM document_attachments WHERE {where}", values)
    count = counted.rows[0]["n"] if counted.rows else 0
  data = [{k: v for k, v in row.items() if k != "_count"} for row in fetched.rows]
  return _json({"data": data, "count": count})


# ── Collection routes declared before /documents/{id} ─────────────────────────────────────────────────────────────


@router.get("/documents/counts", summary="Underlag counts per journal entry", response_model=None)
@with_route_context("document.counts")
async def document_counts(request: Request, ctx: RouteContext) -> Response:
  """Underlag counts per journal entry id (max 50, each a UUID). `data` counts direct attachments and the anchored
  documents of supplier invoices that reference the entry (BFL 5 kap 7 §: underlag via hänvisning), each document
  once per entry; `invoice_references` counts the customer invoices that point at it."""
  ids_param = request.query_params.get("journal_entry_ids")
  if not ids_param:
    return _error("journal_entry_ids is required", 400)
  ids = [i for i in ids_param.split(",") if i]
  if not ids:
    return _json({"data": {}})
  if len(ids) > 50:
    return _error("Maximum 50 IDs per request", 400)
  from api.common.zod import _UUID_RE  # the z.string().uuid() pattern

  if any(not _UUID_RE.match(i) for i in ids):
    return _error("journal_entry_ids must be UUIDs", 400)

  values = {"c": ctx.company_id, "ids": ids}
  direct, si, sip = (
    await repository.fetch(
      ctx.session,
      """
        SELECT id, journal_entry_id FROM document_attachments
        WHERE company_id = :c AND is_current_version = true AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      values,
    ),
    await repository.fetch(
      ctx.session,
      """
        SELECT si.document_id, si.registration_journal_entry_id, si.payment_journal_entry_id, d.journal_entry_id AS document_journal_entry_id
        FROM supplier_invoices si
        LEFT JOIN document_attachments d ON d.id = si.document_id
        WHERE si.company_id = :c AND si.document_id IS NOT NULL
          AND (si.registration_journal_entry_id = ANY(CAST(:ids AS uuid[])) OR si.payment_journal_entry_id = ANY(CAST(:ids AS uuid[])))
      """,
      values,
    ),
    await repository.fetch(
      ctx.session,
      """
        SELECT p.journal_entry_id, si.document_id, d.journal_entry_id AS document_journal_entry_id
        FROM supplier_invoice_payments p
        LEFT JOIN supplier_invoices si ON si.id = p.supplier_invoice_id
        LEFT JOIN document_attachments d ON d.id = si.document_id
        WHERE p.company_id = :c AND p.journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      values,
    ),
  )
  for res in (direct, si, sip):
    if res.error is not None:
      return _error(_message(res.error), 500)

  # Distinct doc ids per entry: a supplier invoice's document referenced from both FK paths, or already directly
  # linked, must not double count.
  docs_by_entry: dict[str, set[str]] = {}

  def add(journal_entry_id: Any, document_id: Any) -> None:
    if not journal_entry_id or not document_id:
      return
    docs_by_entry.setdefault(str(journal_entry_id), set()).add(str(document_id))

  for row in direct.rows:
    add(row["journal_entry_id"], row["id"])
  for row in si.rows:
    if not row["document_journal_entry_id"]:
      continue  # unanchored: not underlag
    add(row["registration_journal_entry_id"], row["document_id"])
    add(row["payment_journal_entry_id"], row["document_id"])
  for row in sip.rows:
    if not row["document_journal_entry_id"]:
      continue  # unanchored
    add(row["journal_entry_id"], row["document_id"])

  try:
    invoice_refs = await bookkeeping.get_invoice_references_for_journal_entries(ctx.session, ctx.company_id, ids)
  except Exception as err:
    return _error(_message(err), 500)

  # Referenced entries outside the requested set must not leak into the response.
  requested = set(ids)
  counts = {entry: len(docs) for entry, docs in docs_by_entry.items() if entry in requested}
  invoice_references = {entry: len(invoice_ids) for entry, invoice_ids in invoice_refs.items() if entry in requested}
  return _json({"data": counts, "invoice_references": invoice_references})


@router.get("/documents/inbox-available", summary="Inbox documents available as underlag", response_model=None)
@with_route_context("document.inbox_available")
async def inbox_available(request: Request, ctx: RouteContext) -> Response:
  """Unconsumed invoice-inbox items with an attachable file: no supplier invoice, no journal entry, no matched
  transaction, not routed to Arkiv, and whose current document is not linked to a verifikat yet (BFL 7 kap)."""
  inbox = await repository.fetch(
    ctx.session,
    """
      SELECT id, document_id, source, created_at, extracted_data FROM invoice_inbox_items
      WHERE company_id = :c AND document_id IS NOT NULL AND created_supplier_invoice_id IS NULL
        AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL AND routed_to_arkiv_at IS NULL
      ORDER BY created_at DESC
      LIMIT 100
    """,
    {"c": ctx.company_id},
  )
  if inbox.error is not None:
    ctx.log.error("inbox-available item query failed", error=inbox.error)
    return error_response(inbox.error, ctx.log, request_id=ctx.request_id)
  doc_ids = [str(r["document_id"]) for r in inbox.rows if r["document_id"]]
  if not doc_ids:
    return _json({"data": []})
  docs = await repository.fetch(
    ctx.session,
    """
      SELECT id, file_name, mime_type, file_size_bytes, journal_entry_id, is_current_version FROM document_attachments
      WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NULL AND is_current_version = true
    """,
    {"c": ctx.company_id, "ids": doc_ids},
  )
  if docs.error is not None:
    ctx.log.error("inbox-available document query failed", error=docs.error)
    return error_response(docs.error, ctx.log, request_id=ctx.request_id)
  doc_by_id = {str(d["id"]): d for d in docs.rows}

  def dig(value: Any, *keys: str) -> Any:
    for key in keys:
      if not isinstance(value, dict):
        return None
      value = value.get(key)
    return value

  data: list[dict[str, Any]] = []
  # Preserve the inbox ordering (newest first); drop items whose document is gone, consumed, or superseded.
  for row in inbox.rows:
    doc = doc_by_id.get(str(row["document_id"])) if row["document_id"] else None
    if doc is None:
      continue
    ex = row["extracted_data"]
    currency = dig(ex, "invoice", "currency")
    data.append(
      {
        "inbox_item_id": row["id"],
        "document_id": doc["id"],
        "file_name": doc["file_name"],
        "mime_type": doc["mime_type"],
        "file_size_bytes": doc["file_size_bytes"],
        "source": row["source"],
        "created_at": row["created_at"],
        "supplier_name": dig(ex, "supplier", "name"),
        "amount": dig(ex, "totals", "total"),
        "currency": currency if currency is not None else "SEK",
        "invoice_date": dig(ex, "invoice", "invoiceDate"),
      }
    )
  return _json({"data": data})


@router.get("/documents/search", summary="Search document text", response_model=None)
@with_route_context("document.search")
async def search_documents(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, SearchQuery, log=ctx.log, operation="document.search")
  except ValidationFailed as failed:
    return failed.response
  try:
    async with ctx.session.begin_nested():
      hits = await repository.search_document_pages(ctx.session, ctx.company_id, query.q, int(query.limit))
  except Exception as err:
    if database_error_fields(err) is None:
      raise
    ctx.log.error("document search failed", reason=str(err))  # noqa: TRY400 (logged as the TS logged it, without a traceback)
    return _error(_message(err), 500)
  return _json({"data": hits})


# ── /documents/{id} ──────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/documents/{id}", summary="Get a document", response_model=None)
@with_route_context("document.get")
async def get_document(ctx: RouteContext, id: str) -> Response:
  fetched = await repository.fetch(
    ctx.session, "SELECT * FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": id, "c": ctx.company_id}
  )
  doc = fetched.first
  # A row whose key is not inside the company has no file here (storage-key.ts).
  if fetched.error is not None or doc is None or not bookkeeping.is_document_key_of_company(doc["storage_path"], ctx.company_id):
    return _error("Document not found", 404)

  # Sign the download URL (60 minutes) and persist the access event. The TS ran the two in parallel; they share the
  # request's session here, so one after the other (the emit never fails the request: the bus settles its handlers).
  # The row fetch (explicit company filter) is the authorization, mirroring the inline proxy route.
  signed_url, sign_error = await bookkeeping.sign_document_object(doc["storage_path"], ctx.company_id, 3600)
  await bus.event_bus.emit(
    event(DocumentAccessed(document=DocumentRef(id=str(doc["id"]), file_name=doc["file_name"]), user_id=str(ctx.user.id), company_id=str(ctx.company_id))),
    session=ctx.session,
  )
  if sign_error is not None or not signed_url:
    return _error(f"Failed to create download URL: {_message({'message': sign_error} if sign_error is not None else None)}", 500)
  return _json({"data": {**doc, "download_url": signed_url}})


@router.delete("/documents/{id}", summary="Delete an unlinked document", response_model=None)
@with_route_context("document.delete", require_write=True)
async def delete_document(ctx: RouteContext, id: str) -> Response:
  """Only permitted when the document is not yet linked to a journal entry: once linked, it is räkenskapsinformation
  under BFL 7 kap 2§ and must be retained for 7 years. The rule lives in removeDocument (document-actions.ts), shared
  with the v1 operation documents.delete."""
  outcome = await service.remove_document(ctx.session, ctx.company_id, ctx.user.id, ctx.log, id)
  if not outcome.get("ok"):
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.get("dryRun"):
    return _json({"data": outcome.get("preview")})
  return _json({"data": {"id": outcome["data"]["id"], "deleted": True}})


async def _owned_document(ctx: RouteContext, id: str, columns: str = "id") -> tuple[dict[str, Any] | None, Response | None]:
  """The `.select(columns).eq('id', id).eq('company_id', companyId).maybeSingle()` every Arkiv route starts with:
  (row, None), or (None, the 500 for a failed read / the 404 for no row)."""
  fetched = await repository.fetch(
    ctx.session, f"SELECT {columns} FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": id, "c": ctx.company_id}
  )
  if fetched.error is not None:
    return None, _error(_message(fetched.error), 500)
  if fetched.first is None:
    return None, _not_found()
  return fetched.first, None


@router.post("/documents/{id}/admission", summary="Admit or discard a held document", response_model=None)
@with_route_context("document.admission", require_write=True)
async def admission(request: Request, ctx: RouteContext, id: str) -> Response:
  """The answer to "Är du säker på att det här rör bolaget?". Admit records a human classification (relevance
  relevant, keeping the model's type), starts retention and queues the extraction; discard removes the held file,
  which never became räkenskapsinformation. Only held documents can be discarded here."""
  try:
    body = await validate_body(request, AdmissionBody, log=ctx.log, operation="document.admission")
  except ValidationFailed as failed:
    return failed.response
  doc, refused = await _owned_document(ctx, id, "id, company_id, admission_state, doc_type, file_name")
  if refused is not None or doc is None:
    return refused or _not_found()
  if doc["admission_state"] != "held":
    return _error("Dokumentet är redan antaget.", 409)

  if body.decision == "discard":
    result = await bookkeeping.delete_document(ctx.session, ctx.company_id, id)
    if not result.get("ok"):
      return _error(result.get("message"), result.get("status", 500))
    ctx.log.info("held document discarded", doc=id)
    return _json({"data": {"document_id": id, "decision": "discard"}})
  doc_type = doc["doc_type"] if is_doc_type(doc["doc_type"]) else "other"
  out = await record_human_classification(ctx.session, id, ctx.user.id, doc_type=doc_type, relevance="relevant", reason=body.reason)
  if out.status != "classified":
    return _error(out.reason if out.reason is not None else "Kunde inte spara.", 500)
  await service.enqueue_document_job(ctx.session, ctx.company_id, id, "extract")
  ctx.log.info("held document admitted", doc=id, type=doc_type)
  return _json({"data": {"document_id": id, "decision": "admit", "doc_type": doc_type}})


@router.post("/documents/{id}/classification", summary="Set the document's type", response_model=None)
@with_route_context("document.classification", require_write=True)
async def classification(request: Request, ctx: RouteContext, id: str) -> Response:
  """A person says what the document is: the rules are in api.documents.classify.set_type, which an approved
  gnubok_set_document_type runs too."""
  try:
    body = await validate_body(request, ClassificationBody, log=ctx.log, operation="document.classification")
  except ValidationFailed as failed:
    return failed.response

  out = await set_document_type_by_person(ctx.session, company_id=ctx.company_id, document_id=id, user_id=ctx.user.id, doc_type=body.doc_type)
  if out.status == "not_found":
    return _not_found()
  if out.status == "error":
    return _error(out.reason, 500)
  ctx.log.info("document type set by person", doc=id, type=body.doc_type, withdrawn=out.withdrawn_agreement_id)
  return _json({"data": {"document_id": id, "doc_type": body.doc_type}})


@router.post("/documents/{id}/detach", summary="Detach a duplicate underlag", response_model=None)
@with_route_context("documents.detach", require_write=True, uuid_params={"id": "DOC_NOT_FOUND"})
async def detach(ctx: RouteContext, id: str) -> Response:
  """Detach a redundant duplicate underlag from its posted verifikation (detach_underlag_duplicate). The document is
  never deleted: it returns to the unlinked document pool."""
  try:
    async with ctx.session.begin_nested():
      data = await repository.detach_underlag_duplicate(ctx.session, ctx.company_id, id, ctx.user.id)
  except repository.RpcError as err:
    error: dict[str, Any] = {"code": err.code, "message": err.message}
  except Exception as err:
    fields = database_error_fields(err)
    if fields is None:
      raise
    error = fields
  else:
    return _json({"data": data})
  # Rule violations are plain RAISE EXCEPTION (P0001) with user-facing Swedish messages: surfaced verbatim as 409.
  if error["code"] == "P0001":
    return _error(_message(error), 409)
  if error["code"] == "42501":
    return _error("Du saknar behörighet att ändra underlag i det här företaget.", 403)
  ctx.log.error("detach_underlag_duplicate failed", error=error.get("message"), documentId=id)
  return _error("Underlaget kunde inte kopplas bort", 500)


# ── Extraction ───────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/documents/{id}/extraction", summary="The document's current record", response_model=None)
@with_route_context("document.extraction")
async def extraction(ctx: RouteContext, id: str) -> Response:
  """Every field with its value, page, quote and region, the failed checks, the fields waiting for a person, and the
  schema's field definitions. The decision sheet asks for the reading of every document it opens, and "this document
  has none" (the company is outside the rollout, or nothing has read it yet) is an answer to that question, not a
  failed request: `{ data: null }`, never a 404."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _json({"data": None})
  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, document_id, schema_type, schema_version, pass, payload, validation, review_fields, created_at
      FROM document_extractions WHERE document_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND is_current = true
    """,
    {"id": id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return _error(_message(fetched.error), 500)
  row = fetched.first
  if row is None:
    return _json({"data": None})
  view = {"extraction_id": row.pop("id"), **row, "fields": service.schema_for_type(row["schema_type"])["fields"]}
  return _json({"data": view})


@router.post("/documents/{id}/extraction/fields", summary="Settle fields of the record", response_model=None)
@with_route_context("document.extraction.fields", require_write=True)
async def extraction_fields(request: Request, ctx: RouteContext, id: str) -> Response:
  """A person settles fields of the document's current record: a new current extraction (pass 'human'), the settled
  fields out of review. An agreement is derived again from the settled record. A viewer is refused (require_write):
  the record is written past the member's own rights."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _not_found()
  try:
    body = await validate_body(request, ExtractionFieldsBody, log=ctx.log, operation="document.extraction.fields")
  except ValidationFailed as failed:
    return failed.response
  _doc, refused = await _owned_document(ctx, id)
  if refused is not None:
    return refused

  out = await service.record_human_fields(ctx.session, id, ctx.user.id, dict(body.fields))
  status = out.get("status")
  if status == "extracted":
    if arkiv.agreement_kind_for(out.get("schemaType")) or arkiv.has_fact_predicates(out.get("schemaType")):
      await service.enqueue_document_job(ctx.session, ctx.company_id, id, "derive")
    ctx.log.info("document fields settled by person", doc=id, fields=list(body.fields))
    return _json({"data": {"document_id": id, "extraction_id": out.get("extractionId"), "review_fields": out.get("reviewFields")}})
  if status == "skipped":
    if out.get("reason") == "unknown_fields":
      return _error("Fältet finns inte för den här dokumenttypen.", 400)
    return _not_found()
  ctx.log.error("document fields save failed", doc=id, reason=out.get("reason"))
  return _error("Fälten kunde inte sparas. Försök igen.", 500)


# The stamp of a reading that was still open long after its upload: the run reading it died.
ABANDONED_STAMP = "failed:abandoned"
# Far past the longest reading (250 s, EXTRACTION_DEADLINE_MS) and the 300 s the run reading it lives.
_ABANDONED_AFTER_MS = 10 * 60_000
# Only an upload this recent is reported: someone is at the screen, and the reading can still be looked into. An old
# row that never got a stamp is settled the same way, without an alert nobody can act on.
_REPORT_WITHIN_MS = 24 * 60 * 60_000


@router.get("/documents/{id}/extraction-status", summary="The extraction's status", response_model=None)
@with_route_context("document.extraction_status", uuid_params={"id": "DOC_NOT_FOUND"})
async def extraction_status(ctx: RouteContext, id: str) -> Response:
  """Light-weight polling for the AI extraction pipeline, without touching storage. Once the extraction succeeded it
  also returns the facts a booking needs off it.

  A reading that never stamped: the upload answers before the document is read, so a run that is frozen or killed
  mid-reading leaves extracted_at NULL for good, and this route answered "running" for that document on every later
  visit. A reading still open ten minutes after the upload is taken as interrupted: stamped failed:abandoned, reported
  once, answered "failed". A later reading (the inbox's "read again") overwrites the stamp."""
  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, created_at, extracted_at, extracted_data, extraction_model FROM document_attachments
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {"id": id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return _error(_message(fetched.error), 500)
  data = fetched.first
  if data is None:
    return _not_found()
  row = {"extracted_at": data["extracted_at"], "extracted_data": data["extracted_data"], "extraction_model": data["extraction_model"]}
  status = derive_extraction_status(row, get_ai_status().configured)

  age_ms = (datetime.now(UTC) - data["created_at"]).total_seconds() * 1000
  if status == "running" and age_ms > _ABANDONED_AFTER_MS:
    if not extension_registry.get("document-extraction"):
      # Nothing reads uploads on this deployment (the extension is off): not a reading that failed.
      status = "disabled"
    else:
      status = "failed"
      row["extracted_at"] = datetime.now(UTC)
      row["extraction_model"] = ABANDONED_STAMP
      # A system note, not the member's edit. Only a row still unstamped is written, so a reading that lands at this
      # moment wins and the report is made once.
      stamped = await repository.stamp_abandoned_reading(ctx.session, ctx.company_id, id, row["extracted_at"], ABANDONED_STAMP)
      fields = {"doc": id, "companyId": str(ctx.company_id), "uploadedMinutesAgo": math.floor(age_ms / 60_000 + 0.5)}
      if stamped.error is not None:
        ctx.log.warning("abandoned reading not stamped", **fields, reason=stamped.error.get("message"))
      elif stamped.rows:
        if age_ms <= _REPORT_WITHIN_MS:
          ctx.log.error("document reading was interrupted and never finished, stamped failed:abandoned", **fields)
        else:
          ctx.log.info("old document without a reading stamped failed:abandoned", **fields)
      else:
        # Nothing was written: the row got its stamp between the read above and the write, from a reading that landed
        # just now or from another poll. The answer is what the row says now, not the verdict that lost: the screen
        # takes "failed" as final and would never show the reading that did arrive.
        fresh = await repository.fetch(
          ctx.session,
          """
            SELECT id, extracted_at, extracted_data, extraction_model FROM document_attachments
            WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
          """,
          {"id": id, "c": ctx.company_id},
        )
        if fresh.error is not None:
          ctx.log.warning("abandoned reading: row not read again", **fields, reason=fresh.error.get("message"))
        elif fresh.first is not None and fresh.first["extracted_at"]:
          row["extracted_at"] = fresh.first["extracted_at"]
          row["extracted_data"] = fresh.first["extracted_data"]
          row["extraction_model"] = fresh.first["extraction_model"]
          status = derive_extraction_status(row, True)

  return _json(
    {
      "data": {
        "id": data["id"],
        "status": status,
        "extracted_at": row["extracted_at"],
        "extraction_model": row["extraction_model"],
        "facts": transactions.read_underlag_facts(row["extracted_data"]) if status == "succeeded" else None,
      }
    }
  )


# ── The file ─────────────────────────────────────────────────────────────────────────────────────────────────────

_EXTENSION_MIME_MAP = {
  "pdf": "application/pdf",
  "jpg": "image/jpeg",
  "jpeg": "image/jpeg",
  "png": "image/png",
  "webp": "image/webp",
  "heic": "image/heic",
  "heif": "image/heif",
}


def resolve_content_type(file_name: str, db_mime_type: str | None) -> str:
  """The response Content-Type. Legacy uploads landed with mime_type null or application/octet-stream; with nosniff
  that broke Chrome's PDF viewer, so the file extension is the fallback."""
  if db_mime_type and db_mime_type != "application/octet-stream":
    return db_mime_type
  ext = file_name.lower().split(".")[-1]
  # `EXTENSION_MIME_MAP[ext] ?? dbMimeType ?? 'application/octet-stream'`: an empty stored type is kept.
  return _EXTENSION_MIME_MAP.get(ext) or (db_mime_type if db_mime_type is not None else "application/octet-stream")


# JS `$` is the end of input; Python's also matches before a final newline (a file_name ending in ".HEIC\n").
_STEM = js_re(r"\.[^.]+$")
_HEIC_SUFFIX = js_re(r"\.hei[cf]$", "i")


@router.get("/documents/{id}/inline", summary="The document file, inline", response_model=None)
@with_route_context("document.inline")
async def inline(request: Request, ctx: RouteContext, id: str) -> Response:
  """The file with `Content-Disposition: inline`, so it renders in an <iframe> or <img>. Only the natively
  inline-safe types (PDF, raster images) render with the app origin's authority; every other type is served under
  OPAQUE_DOCUMENT_CSP. `?original=1` is "open in a new tab": the file itself, not the viewer's preview."""
  wants_original = request.query_params.get("original") == "1"
  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, company_id, file_name, mime_type, storage_path, file_size_bytes FROM document_attachments
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    {"id": id, "c": ctx.company_id},
  )
  doc = fetched.first
  # A row whose key is not inside the company has no file here (storage-key.ts).
  if fetched.error is not None or doc is None or not bookkeeping.is_document_key_of_company(doc["storage_path"], ctx.company_id):
    return _error("Document not found", 404)

  resolved_type = resolve_content_type(doc["file_name"], doc["mime_type"])
  # The viewer gets a photo's preview: made once, kept, a fraction of the size.
  if not wants_original and preview.needs_preview(resolved_type, doc["file_size_bytes"]):
    kept = await preview.ensure_preview(
      preview.documents_bucket(), {"id": str(doc["id"]), "company_id": str(doc["company_id"]), "mime": resolved_type, "storage_path": doc["storage_path"]}
    )
    if kept is not None:
      return Response(
        kept,
        status_code=200,
        headers={
          "Content-Type": "image/jpeg",
          "Content-Disposition": content_disposition("inline", f"{_STEM.sub('', doc['file_name'], count=1)}.jpg"),
          # The document never changes (WORM) and neither does its preview: the browser may keep it a while.
          "Cache-Control": "private, max-age=3600",
          "X-Content-Type-Options": "nosniff",
          "X-Preview": preview.PREVIEW_VERSION,
        },
      )

  stored = await bookkeeping.download_document_object_of_company(doc["storage_path"], ctx.company_id)
  if stored.error is not None or stored.data is None:
    # `getUserErrorMessage(downloadError) ?? 'unknown error'`: the message always gives a string (its generic Swedish
    # sentence for a missing or unknown error), so the fallback never shows.
    reason = _message({"message": stored.error} if stored.error is not None else None)
    return _error(f"Failed to download document: {reason if isinstance(reason, str) else 'unknown error'}", 500)

  content_type = resolved_type
  body = stored.data
  file_name = doc["file_name"]
  # An iPhone photo is HEIC, which no browser draws. The reader's decode serves the picture; a file the decoder
  # rejects is served as it is.
  if content_type in image.HEIC_MIME_TYPES:
    try:
      body = await image.decode_heic_to_jpeg(stored.data)
      content_type = "image/jpeg"
      file_name = f"{_HEIC_SUFFIX.sub('', file_name, count=1)}.jpg"
    except Exception as err:
      ctx.log.warning("heic not decoded for inline view", documentId=str(doc["id"]), reason=str(err))

  headers = {
    "Content-Type": content_type,
    # RFC 5987 dual form: NFD filenames from macOS/iOS uploads contain combining marks.
    "Content-Disposition": content_disposition("inline", file_name),
    "Cache-Control": "private, no-store",
    # Content-Type is derived from DB metadata (with extension fallback), never from the content.
    "X-Content-Type-Options": "nosniff",
  }
  # Allow-list, not deny-list: anything not natively inline-safe is uploader-controlled active content when rendered
  # on this origin; PDF and raster images are exempt because the directive would break Chrome's PDF viewer.
  if not bookkeeping.inline_safe_mime_type(content_type):
    headers["Content-Security-Policy"] = bookkeeping.opaque_document_csp()
  return Response(body, status_code=200, headers=headers)


@router.get("/documents/{id}/integrity", summary="Probe the stored bytes", response_model=None)
@with_route_context("document.integrity")
async def integrity(ctx: RouteContext, id: str) -> Response:
  """The stored bytes against the declared MIME type, for the Bilagor modal's "this file is corrupt" warning. The
  answer is `{ valid }` only; the reason is logged. Authorization is keyed on the document's own company (a member
  may probe a document in any company they belong to), not on the active company."""
  from api.common.zod import _UUID_RE

  if not _UUID_RE.match(id):
    return _error("Invalid document id", 400)
  fetched = await repository.fetch(
    ctx.session,
    "SELECT id, company_id, mime_type, storage_path FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND is_current_version = true",
    {"id": id},
  )
  doc = fetched.first
  if fetched.error is not None or doc is None:
    return _error("Document not found", 404)
  membership = await repository.fetch(
    ctx.session, "SELECT company_id FROM company_members WHERE company_id = :c AND user_id = :u", {"c": doc["company_id"], "u": ctx.user.id}
  )
  # A row whose key is not inside its company has no file here (storage-key.ts).
  if not membership.rows or not bookkeeping.is_document_key_of_company(doc["storage_path"], doc["company_id"]):
    return _error("Document not found", 404)
  if not doc["mime_type"]:
    return _json({"data": {"valid": True}})

  stored = await bookkeeping.download_document_object_of_company(doc["storage_path"], doc["company_id"])
  if stored.error is not None or stored.data is None:
    ctx.log.error("storage download failed for integrity check", error=stored.error, documentId=id, companyId=str(doc["company_id"]))
    return _error("Integrity check unavailable", 500)
  # Only the first 16 bytes are needed for magic-byte detection.
  magic_error = bookkeeping.validate_document_magic_bytes(stored.data[:16], doc["mime_type"])
  if magic_error:
    ctx.log.warning("document failed magic-byte integrity check", documentId=id, companyId=str(doc["company_id"]), reason=magic_error)
  return _json({"data": {"valid": magic_error is None}})


# ── Links ────────────────────────────────────────────────────────────────────────────────────────────────────────

_ENTRY_NOT_FOUND = re.compile(r"journal entry not found", re.IGNORECASE)
_ALREADY_LINKED = re.compile(r"already linked", re.IGNORECASE)


@router.post("/documents/{id}/link", summary="Link a document to a journal entry", response_model=None)
@with_route_context("document.link", require_write=True)
async def link(request: Request, ctx: RouteContext, id: str) -> Response:
  """Link a document to a journal entry. With `inbox_item_id` the inbox item that owns the document is stamped with
  the verifikat so it drops out of the active inbox; with `transaction_id` the document is pinned to the transaction
  when it has no pin yet. Both are best effort after the legally relevant link."""
  op_log = ctx.log.bind(documentId=id)
  try:
    raw: Any = await request.json()
  except Exception:
    raw = None
  parsed = safe_parse(LinkDocumentSchema, raw)
  if not parsed.success or parsed.data is None:
    issues = parsed.error.issues if parsed.error is not None else []
    return error_response_from_code(
      "VALIDATION_ERROR",
      op_log,
      request_id=ctx.request_id,
      details={"issues": [{"field": ".".join(str(p) for p in i.path), "reason": i.message} for i in issues]},
    )
  body = parsed.data

  try:
    document = await bookkeeping.link_to_journal_entry(ctx.session, ctx.company_id, id, body.journal_entry_id, body.journal_entry_line_id)

    if body.inbox_item_id:
      stamped = await repository.fetch(
        ctx.session,
        """
          UPDATE invoice_inbox_items SET created_journal_entry_id = CAST(CAST(:je AS text) AS uuid)
          WHERE id = CAST(CAST(:item AS text) AS uuid) AND company_id = :c AND document_id = CAST(CAST(:d AS text) AS uuid)
          RETURNING id
        """,
        {"je": body.journal_entry_id, "item": body.inbox_item_id, "c": ctx.company_id, "d": id},
      )
      if stamped.error is not None:
        # Non-fatal: the verifikat <-> underlag link already succeeded.
        op_log.warning("inbox item stamp after link failed", inboxItemId=body.inbox_item_id, reason=_message(stamped.error))
      elif not stamped.rows:
        # The inbox_item_id / document_id pairing did not match: an observable warning, not a silent skip.
        op_log.warning("inbox item stamp matched no rows (cross-resource mismatch)", inboxItemId=body.inbox_item_id)

    if body.transaction_id:
      # Never swap an existing pin: "first linked doc wins", and the BFL immutability trigger is never tripped.
      pinned = await repository.fetch(
        ctx.session,
        """
          UPDATE transactions SET document_id = CAST(CAST(:d AS text) AS uuid)
          WHERE id = CAST(CAST(:t AS text) AS uuid) AND company_id = :c AND document_id IS NULL
        """,
        {"d": id, "t": body.transaction_id, "c": ctx.company_id},
      )
      if pinned.error is not None:
        op_log.warning("transaction pin after link failed", transactionId=body.transaction_id, reason=_message(pinned.error))

    return _json({"data": document})
  except Exception as err:
    op_log.error("document link failed", error=repr(err), journalEntryId=body.journal_entry_id)
    message = str(err)
    if _PERIOD_LOCKED.search(message):
      return error_response_from_code("PERIOD_LOCKED", op_log, request_id=ctx.request_id)
    if _ENTRY_NOT_FOUND.search(message):
      return error_response_from_code("DOC_LINK_ENTRY_NOT_FOUND", op_log, request_id=ctx.request_id)
    if _ALREADY_LINKED.search(message):
      return error_response_from_code("DOC_LINK_ALREADY_LINKED", op_log, request_id=ctx.request_id)
    return error_response_from_code("DOC_LINK_FAILED", op_log, request_id=ctx.request_id, details={"reason": _message(err)})


_TARGET_SQL = {
  "party": "SELECT id FROM parties WHERE id = CAST(CAST(:t AS text) AS uuid) AND company_id = :c AND merged_into IS NULL",
  "agreement": "SELECT id FROM agreements WHERE id = CAST(CAST(:t AS text) AS uuid) AND company_id = :c",
  "asset": "SELECT id FROM assets WHERE id = CAST(CAST(:t AS text) AS uuid) AND company_id = :c",
}


@router.get("/documents/{id}/links", summary="The document's live links", response_model=None)
@with_route_context("document.links")
async def list_links(ctx: RouteContext, id: str) -> Response:
  if not arkiv.is_arkiv_enabled(ctx.company_id):
    return _not_found()
  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, target_kind, target_id, basis, method, confidence, created_at FROM document_links
      WHERE document_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND retired_at IS NULL
      ORDER BY created_at ASC
    """,
    {"id": id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return _error(_message(fetched.error), 500)
  return _json({"data": fetched.rows})


@router.post("/documents/{id}/links", summary="Link a document to a party, agreement or asset", response_model=None)
@with_route_context("document.links.create")
async def create_link(request: Request, ctx: RouteContext, id: str) -> Response:
  """A person ties a document to a party, an agreement or an asset of the company: basis proven, method person. The
  legal link to a verifikat is POST /documents/{id}/link, a different thing."""
  if not arkiv.is_arkiv_enabled(ctx.company_id):
    return _not_found()
  try:
    body = await validate_body(request, LinksBody, log=ctx.log, operation="document.links.create")
  except ValidationFailed as failed:
    return failed.response
  _doc, refused = await _owned_document(ctx, id)
  if refused is not None:
    return refused
  target = await repository.fetch(ctx.session, _TARGET_SQL[body.target_kind], {"t": body.target_id, "c": ctx.company_id})
  if target.error is not None:
    return _error(_message(target.error), 500)
  if target.first is None:
    return _not_found()
  try:
    out = await arkiv.link_by_person(
      ctx.session, company_id=str(ctx.company_id), document_id=id, user_id=str(ctx.user.id), target_kind=body.target_kind, target_id=body.target_id
    )
    if out.conflict:
      return _error("Länken finns redan.", 409)
    ctx.log.info("document linked by person", doc=id, target=body.target_kind)
    return _json({"data": {"id": out.id, "document_id": id, "target_kind": body.target_kind, "target_id": body.target_id}}, 201)
  except Exception as err:
    ctx.log.error("document link failed", doc=id, reason=str(err))  # noqa: TRY400 (logged as the TS logged it, without a traceback)
    return _error("Länken kunde inte sparas. Försök igen.", 500)


@router.delete("/documents/{id}/links/{link_id}", summary="Retire a link", response_model=None)
@with_route_context("document.links.retire")
async def retire_link(ctx: RouteContext, id: str, link_id: str) -> Response:
  """Links are never deleted: the row keeps who made it and why it was retired, and a derivation may make the same
  link again."""
  if not arkiv.is_arkiv_enabled(ctx.company_id):
    return _not_found()
  fetched = await repository.fetch(
    ctx.session,
    """
      UPDATE document_links SET retired_at = :now, retired_reason = :reason
      WHERE id = CAST(CAST(:link AS text) AS uuid) AND document_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND retired_at IS NULL
      RETURNING id
    """,
    {"now": datetime.now(UTC), "reason": f"retired by person {ctx.user.id}", "link": link_id, "id": id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return _error(_message(fetched.error), 500)
  if not fetched.rows:
    return _not_found()
  ctx.log.info("document link retired", doc=id, link=link_id)
  return _json({"data": {"id": link_id, "retired": True}})


# ── Pipeline, text, versions ─────────────────────────────────────────────────────────────────────────────────────

_AUTHORITY = frozenset({"registration.bolagsverket", "filing.bolagsverket", "decision.skatteverket"})
_VOUCHER = frozenset({"receipt", "supplier_invoice", "credit_note"})

# No model call of an advanced step is still open past this point, counted from when the handler starts
# (api.ai.call_limit). A model call's own limit is two minutes, twice what Accounted's function lived: a step that
# needed more than the minute ended in the kill, its job left running with nobody able to take it over for ten minutes.
# Cut here, the step is settled and the worker cron takes it from there (run_document_job_for leaves a step that ran out
# of time alone).
_PIPELINE_MODEL_STOP_MS = 45_000


@router.get("/documents/{id}/pipeline", summary="Where an upload is on its way", response_model=None)
@with_route_context("document.pipeline", uuid_params={"id": "DOC_NOT_FOUND"})
async def pipeline(request: Request, ctx: RouteContext, id: str) -> Response:
  """Where an uploaded document is on its way and where it landed. With advance=1 the next due step of this document
  runs before the answer, so a person watching sees it land in seconds rather than on the cron's ticks."""
  started_at = time.time() * 1000
  try:
    query = validate_query(request.query_params, PipelineQuery, log=ctx.log, operation="document.pipeline")
  except ValidationFailed as failed:
    return failed.response
  _owned, refused = await _owned_document(ctx, id)
  if refused is not None:
    return refused

  try:
    if query.advance == "1":
      await with_ai_deadline(started_at + _PIPELINE_MODEL_STOP_MS, lambda: service.run_document_job_for(ctx.session, id, f"pipeline:{ctx.user.id}"))
  except Exception as err:
    return _error(_message(err), 500)

  params = {"id": id, "c": ctx.company_id}
  doc = await repository.fetch(
    ctx.session,
    """
      SELECT id, file_name, doc_type, admission_state, journal_entry_id FROM document_attachments
      WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
    """,
    params,
  )
  jobs = await repository.fetch(
    ctx.session, "SELECT kind, status, attempts, max_attempts, last_error FROM document_jobs WHERE document_id = CAST(CAST(:id AS text) AS uuid)", params
  )
  extraction_row = await repository.fetch(
    ctx.session,
    "SELECT payload FROM document_extractions WHERE document_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND is_current = true",
    params,
  )
  agreement = await repository.fetch(
    ctx.session, "SELECT id, title FROM agreements WHERE source_document_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", params
  )
  item = await repository.fetch(
    ctx.session,
    """
      SELECT id, matched_transaction_id, routed_to_arkiv_at FROM invoice_inbox_items
      WHERE document_id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL
      LIMIT 1
    """,
    params,
  )
  for res in (doc, jobs, extraction_row, agreement, item):
    if res.error is not None:
      return _error(_message(res.error), 500)
  d = doc.first
  if d is None:
    return _not_found()

  steps: dict[str, str] = {"read": "none", "classify": "none", "extract": "none", "derive": "none"}
  error: str | None = None
  for j in jobs.rows:
    steps[j["kind"]] = "queued" if j["status"] == "failed" and j["attempts"] < j["max_attempts"] else j["status"]
    if j["status"] == "failed" and j["attempts"] >= j["max_attempts"]:
      error = j["last_error"]
  if steps["read"] == "failed" or steps["classify"] == "failed":
    stage = "failed"
  elif steps["read"] != "done":
    stage = "reading"
  elif steps["classify"] != "done":
    stage = "classifying"
  elif steps["extract"] in ("queued", "running") or steps["derive"] in ("queued", "running"):
    stage = "landing"
  else:
    stage = "landed"

  payload = extraction_row.first["payload"] if extraction_row.first is not None else None
  agr = agreement.first
  inbox = item.first
  title = arkiv.document_title(doc_type=d["doc_type"], file_name=d["file_name"], payload=payload, agreement_title=agr["title"] if agr else None)

  # Granska and Avtal are the brain's pages; outside it, a held, untyped or agreement document lands on its own page,
  # where the type can be set.
  brain = arkiv.is_arkiv_brain_enabled(ctx.company_id)
  own = f"/arkiv/dokument/{d['id']}"
  # An underlag lands in the company's inbox: the new Inkorg page inside its rollout, the workspace outside it.
  underlag_href = inkorg_flag.inbox_href(inkorg_flag.is_inkorg_v2_enabled(str(ctx.company_id)))
  landed: dict[str, Any] | None = None
  doc_type = d["doc_type"]
  if steps["classify"] == "done" or d["admission_state"] == "held":
    if d["admission_state"] == "held":
      landed = {"kind": "held", "href": "/arkiv/granska" if brain else own, "label": None, "matched": False}
    elif not doc_type or doc_type == "other":
      landed = {"kind": "review", "href": "/arkiv/granska#typ" if brain else own, "label": None, "matched": False}
    elif doc_type in _VOUCHER:
      landed = {"kind": "underlag", "href": underlag_href, "label": None, "matched": bool(inbox and inbox["matched_transaction_id"])}
    elif doc_type.startswith("agreement."):
      landed = (
        {"kind": "agreement", "href": f"/arkiv/avtal/{agr['id']}" if agr else "/arkiv/avtal", "label": agr["title"] if agr else None, "matched": False}
        if brain
        else {"kind": "document", "href": own, "label": None, "matched": False}
      )
    elif doc_type in _AUTHORITY:
      landed = {"kind": "authority", "href": own, "label": None, "matched": False}
    else:
      landed = {"kind": "document", "href": own, "label": None, "matched": False}

  view = {
    "document_id": d["id"],
    "file_name": d["file_name"],
    "title": title,
    "doc_type": doc_type,
    "admission_state": d["admission_state"],
    "stage": stage,
    "steps": steps,
    "landed": landed,
    "error": error,
  }
  return _json({"data": view})


_TEXT_MAX_CHARS = 200_000


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le")) // 2


@router.get("/documents/{id}/text", summary="The document's text", response_model=None)
@with_route_context("document.text", uuid_params={"id": "DOC_NOT_FOUND"})
async def document_text(ctx: RouteContext, id: str) -> Response:
  """The document as Arkiv read it, page by page (the text agents get through gnubok_get_source). Reads on demand
  what the history lanes left unread. Capped so a 300-page bundle does not become one answer."""
  doc, refused = await _owned_document(ctx, id, "id, page_count")
  if refused is not None or doc is None:
    return refused or _not_found()
  # A person asking for the text is the question history waited for: read it now if the lanes left it.
  try:
    async with ctx.session.begin_nested():
      await service.ensure_document_read(ctx.session, ctx.company_id, id)
  except Exception as err:
    ctx.log.warning("on-demand read failed", doc=id, reason=str(err))
  fetched = await repository.fetch(
    ctx.session, "SELECT page_no, text, reader FROM document_pages WHERE document_id = CAST(CAST(:id AS text) AS uuid) ORDER BY page_no ASC", {"id": id}
  )
  if fetched.error is not None:
    return _error(_message(fetched.error), 500)
  pages: list[dict[str, Any]] = []
  used = 0
  truncated = False
  for p in fetched.rows:
    length = _utf16_len(p["text"])
    if used + length > _TEXT_MAX_CHARS:
      truncated = True
      break
    used += length
    pages.append(p)
  return _json({"data": {"document_id": id, "page_count": doc["page_count"], "pages": pages, "truncated": truncated}})


@router.post("/documents/{id}/versions", summary="Create a new version", response_model=None)
@with_route_context("document.versions.create", require_write=True, uuid_params={"id": "DOC_NOT_FOUND"})
async def create_version(request: Request, ctx: RouteContext, id: str) -> Response:
  """A new version of an existing document (atomic). The multipart body carries `file`, or `upload_id` + `file_name` +
  `mime_type` for one sent straight to storage first (staged-upload.ts)."""
  try:
    form = await request.form()
    uploaded = await bookkeeping.read_uploaded_file(form, ctx.company_id, ctx.user.id)
    if not uploaded.ok or uploaded.file is None:
      if uploaded.code == "DOC_UPLOAD_NO_FILE":
        return _error("No file provided", 400)
      entry = get_error_entry(uploaded.code or "")
      return _error(entry.message_sv if entry is not None else None, 404)
    file = uploaded.file
    validation_error = bookkeeping.validate_document_file({"size": len(file.content), "type": file.type})
    if validation_error:
      return _error(validation_error, 400)
    new_version = await bookkeeping.create_new_version(
      ctx.session, ctx.user.id, ctx.company_id, id, {"name": file.name, "buffer": file.content, "type": file.type}
    )
    return _json({"data": new_version})
  except Exception as err:
    # A new version of an underlag on a verifikat in a locked or closed year is a new document row there, which
    # enforce_period_lock_documents refuses: the 400 every document door gives it, not a 500.
    if is_period_lock_refusal(err):
      return error_response(err, ctx.log, request_id=ctx.request_id)
    ctx.log.error("version creation failed", error=repr(err))  # noqa: TRY400 (logged as the TS logged it, without a traceback)
    return _error(_message(err), 500)


@router.get("/documents/{id}/versions", summary="List the version chain", response_model=None)
@with_route_context("document.versions.list", uuid_params={"id": "DOC_NOT_FOUND"})
async def list_versions(ctx: RouteContext, id: str) -> Response:
  fetched = await repository.fetch(
    ctx.session,
    "SELECT id, original_id FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": id, "c": ctx.company_id},
  )
  doc = fetched.first
  if fetched.error is not None or doc is None:
    return _error("Document not found", 404)
  # The root document is either the original_id or the document itself.
  root_id = doc["original_id"] or doc["id"]
  versions = await repository.fetch(
    ctx.session,
    "SELECT * FROM document_attachments WHERE company_id = :c AND (id = :root OR original_id = :root) ORDER BY version ASC",
    {"c": ctx.company_id, "root": root_id},
  )
  if versions.error is not None:
    return _error(_message(versions.error), 500)
  return _json({"data": versions.rows})
