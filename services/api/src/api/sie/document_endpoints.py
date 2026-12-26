"""The underlag import's routes (ports of src/app/api/import/documents/**, import_export.api.01):

POST /import/documents/preview   which verifikat each file belongs to, by the voucher reference in its name
POST /import/documents/attach    archive one file on the verifikat it belongs to
"""

import re
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.accounts.ops import attempt
from api.bookkeeping import service as bookkeeping
from api.common.api_schemas._shared import Uuid
from api.common.api_schemas.salary import UnderlagImportPreviewSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code, is_period_lock_refusal
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, safe_parse
from api.documents.underlag_import import build_underlag_plan, plan_permits_attach
from api.documents.upload_types import uploaded_file_base_name
from api.sie.endpoints import router

_SIZE_REFUSAL = re.compile(r"storlek|stor|MB", re.IGNORECASE)
_INVALID_CONTENT = re.compile(r"kunde inte verifieras|matchar inte den angivna filtypen", re.IGNORECASE)


class _AttachFields(ZodModel):
  journal_entry_id: Uuid
  # The year the user reviewed the plan for, echoed back: deriving it from the target would check nothing.
  fiscal_period_id: Uuid


@router.post("/import/documents/preview", summary="Plan which verifikat each file belongs to", response_model=None)
@with_route_context("import.documents.preview")
async def preview_document_import(request: Request, ctx: RouteContext) -> Response:
  """Takes the file names only and writes nothing. A reference such as A31 names a verifikat within one year, so the
  year is required."""
  try:
    body = await validate_body(request, UnderlagImportPreviewSchema)
  except ValidationFailed as failed:
    return failed.response
  period = await attempt(
    ctx.session,
    "SELECT id FROM fiscal_periods WHERE id = CAST(CAST(:p AS text) AS uuid) AND company_id = :c",
    {"p": str(body.fiscal_period_id), "c": ctx.company_id},
  )
  if period.error is not None:
    ctx.log.error("underlag import preview period lookup failed", error=str(period.error))
    return error_response(period.error, ctx.log, request_id=ctx.request_id)
  if not period.rows:
    return error_response_from_code("FISCAL_PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  try:
    plan = await build_underlag_plan(ctx.session, ctx.company_id, body.file_names, str(body.fiscal_period_id))
  except Exception as err:
    ctx.log.error("underlag import preview failed", error=repr(err), fileCount=len(body.file_names))  # noqa: TRY400
    return error_response(err, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": jsonable_encoder(plan.to_dict())})


@router.post("/import/documents/attach", summary="Attach a file to an imported verifikat", response_model=None)
@with_route_context("import.documents.attach", require_write=True)
async def attach_import_document(request: Request, ctx: RouteContext) -> Response:
  """multipart/form-data: `file`, or `upload_id` + `file_name` + `mime_type` for one sent straight to storage;
  `journal_entry_id` and `fiscal_period_id` from the plan; `override` 'true' when the user placed the file by hand. One
  file per request, so a failure leaves the files before it attached. Sending the same file for the same verifikat again
  answers the document it already has. The link cannot be undone, so the plan is checked again here."""
  log, request_id = ctx.log, ctx.request_id
  form = await request.form()
  uploaded = await bookkeeping.read_uploaded_file(form, ctx.company_id, ctx.user.id)
  if not uploaded.ok or uploaded.file is None:
    return error_response_from_code(uploaded.code or "DOC_UPLOAD_NO_FILE", log, request_id=request_id)
  file = uploaded.file
  # A browser may send a folder upload's relative path; the user reviewed the plain name.
  file_name = uploaded_file_base_name(file.name)

  parsed = safe_parse(_AttachFields, {key: form.get(key) for key in ("journal_entry_id", "fiscal_period_id")})
  if parsed.data is None:
    issues = [{"field": ".".join(map(str, issue.path)), "reason": issue.message} for issue in parsed.error.issues] if parsed.error else []
    return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id, details={"issues": issues})
  entry_id, period_id = str(parsed.data.journal_entry_id), str(parsed.data.fiscal_period_id)
  override = form.get("override") == "true"

  invalid = bookkeeping.validate_document_file({"size": len(file.content), "type": file.type})
  if invalid:
    code = "DOC_UPLOAD_TOO_LARGE" if _SIZE_REFUSAL.search(invalid) else "DOC_UPLOAD_UNSUPPORTED_TYPE"
    details = {"reason": invalid, "sizeBytes": len(file.content), "mimeType": file.type}
    return error_response_from_code(code, log, request_id=request_id, details=details)

  log = log.bind(filename=file_name, journalEntryId=entry_id, **({"uploadedAs": file.name} if file.name != file_name else {}))
  refusal = await _target_refusal(ctx, log, entry_id, period_id, file_name, override=override)
  if refusal is not None:
    return error_response_from_code(refusal, log, request_id=request_id)

  link_basis = (
    bookkeeping.link_basis_columns("user_confirmed")
    if override
    else bookkeeping.link_basis_columns("import_carried_over", {"rule_id": "underlag_filename_reference", "reference": file_name[:200]})
  )
  try:
    document = await bookkeeping.upload_document(
      ctx.session,
      ctx.user.id,
      ctx.company_id,
      {"name": file_name, "buffer": file.content, "type": file.type},
      {
        "upload_source": "file_upload",
        "journal_entry_id": entry_id,
        "linkBasis": link_basis,
        # The verifikat is already booked: reading the file with a model would buy nothing.
        "extractionOwner": "none",
        # One receipt may back several verifikat, so the same content is one document per verifikat.
        "idempotency_key": entry_id,
      },
    )
  except Exception as err:
    # The year may be closed by the time its receipts arrive.
    if is_period_lock_refusal(err):
      return error_response_from_code("DOC_UPLOAD_PERIOD_LOCKED", log, request_id=request_id)
    if _INVALID_CONTENT.search(str(err)):
      log.warning("underlag attach rejected by content validation", reason=str(err))
      return error_response_from_code("DOC_UPLOAD_INVALID_CONTENT", log, request_id=request_id, details={"reason": get_error_message(err)})
    log.error("underlag attach failed", error=repr(err))  # noqa: TRY400
    return error_response_from_code("DOC_UPLOAD_STORAGE_FAILED", log, request_id=request_id)
  return JSONResponse({"data": jsonable_encoder(document)})


async def _target_refusal(ctx: RouteContext, log: Any, entry_id: str, period_id: str, file_name: str, *, override: bool) -> str | None:
  """Why the file may not be attached to the verifikat. `override` speaks for which verifikat, never for which year, and
  only for a name that points nowhere in the year."""
  found = await attempt(
    ctx.session,
    "SELECT fiscal_period_id, status, source_voucher_number FROM journal_entries WHERE id = CAST(CAST(:e AS text) AS uuid) AND company_id = :c",
    {"e": entry_id, "c": ctx.company_id},
  )
  if found.error is not None:
    log.error("underlag attach target lookup failed", error=str(found.error))
    return "DOC_LINK_FAILED"
  if not found.rows:
    return "DOC_LINK_ENTRY_NOT_FOUND"
  entry = found.rows[0]
  # Underlag belongs to a verifikation (BFL 5 kap 6-7 §); a reversed one keeps its own.
  if entry["status"] not in ("posted", "reversed"):
    log.warning("underlag attach refused: target entry is not posted", entryStatus=entry["status"])
    return "UNDERLAG_ENTRY_NOT_POSTED"
  if str(entry["fiscal_period_id"]) != period_id:
    log.warning(
      "underlag attach refused: target sits in a different fiscal year",
      declaredFiscalPeriodId=period_id,
      entryFiscalPeriodId=str(entry["fiscal_period_id"]),
    )
    return "UNDERLAG_PERIOD_MISMATCH"
  if not override and entry["source_voucher_number"] is None:
    return "UNDERLAG_ENTRY_NOT_MIGRATED"
  if not await plan_permits_attach(ctx.session, ctx.company_id, file_name, entry_id, period_id, override):
    log.warning("underlag attach refused: filename does not resolve to the target", override=override)
    return "UNDERLAG_REF_MISMATCH"
  return None
