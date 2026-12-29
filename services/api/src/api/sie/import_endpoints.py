"""The SIE import's routes (ports of src/app/api/import/sie/**, import_export.api.01 and .17):

GET    /import/sie                    the company's SIE imports, newest first (?limit, ?offset, ?status)
POST   /import/sie/upload             a signed upload straight to storage, for a file too large for a form
GET    /import/sie/holds              years an import holds, or whose opening balance needs a review
GET    /import/sie/opening-balance-vouchers  the posted opening-balance vouchers in ?from_date..?to_date (Fortknox-only)
POST   /import/sie/create-accounts    add the file's missing accounts to the chart
POST   /import/sie/append-plan        what adding a file's new verifikat to its imported year would do
POST   /import/sie/execute            submit a file as an import job
GET    /import/sie/{import_id}               one import; ?progress answers only what a progress poll reads
DELETE /import/sie/{import_id}               always refused: import history is kept
GET    /import/sie/{import_id}/recovery      read-only review of an import from before jobs were tracked
POST   /import/sie/{import_id}/action        resume or undo an import
DELETE /import/sie/{import_id}/undo          compatibility: queue the undo
POST   /import/sie/{import_id}/replace       compatibility: queue the undo
"""

import re
from collections.abc import Mapping
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.accounts.account_classifier import js_parse_int
from api.accounts.bas_data import BAS_REFERENCE
from api.accounts.ops import DbResult, attempt
from api.common.api_schemas._shared import SaneIsoDate
from api.common.api_schemas.sie import SIEAppendPlanOptionsSchema, SIECreateAccountsSchema, SIEJobActionSchema, SIEJobMappingsSchema, SIEJobOptionsSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.user_facing import user_facing_code
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import UNDEFINED, SafeParseResult, ZInt, ZodModel, ZString, gt, lte, max_len, parse, regex, safe_parse, uuid, zod_output
from api.parties.rows import json_rows
from api.sie import append, fiscal_year, service
from api.sie.endpoints import router
from api.sie.file_extensions import SIE_FILE_EXTENSION_PATTERN_SOURCE, has_sie_file_extension
from api.sie.import_jobs import SIEIntakeNotFoundError, SIEJobValidationError, request_sie_job_action
from api.sie.intake import SIERequestFile, read_sie_request_file
from api.sie.intake_storage import create_signed_sie_upload
from api.sie.job_contract import FILE_BYTES
from api.sie.legacy_recovery import assess_legacy_sie_import
from api.sie.shared.list_range import range_error

_PROGRESS_COLUMNS = (
  "id, company_id, fiscal_period_id, job_state, job_kind, job_phase, chunks_total, chunks_done, transactions_count, "
  + "prepared_through, error_message, job_result, supersedes_import_id"
)
_PRIVATE = {"Cache-Control": "private, no-store"}
_ACCOUNT_DIGITS = re.compile(r"[0-9]{1,40}")
_BATCH_SIZE = 100

type _ImportId = Annotated[ZString, uuid()]


def sie_job_validation_response(error: SIEJobValidationError, log: Any, request_id: str | None = None) -> JSONResponse:
  """The 4xx carrying the validator's own sentence (src/lib/import/sie-job-validation-response.ts): the generic code's
  registry text names nothing. A code with its own entry keeps that entry's status and bilingual text, unless the raiser
  marked its Swedish sentence user-facing; the entry's English then stays."""
  specific = error.code != "VALIDATION_ERROR"
  message = str(error)
  return error_response_from_code(
    error.code,
    log,
    request_id=request_id,
    status=None if specific else 400,
    reason=message,
    details=error.details if error.details else UNDEFINED,
    message_sv=message if not specific or user_facing_code(error) is not None else None,
    message_en=None if specific else message,
  )


async def _find_import(ctx: RouteContext, import_id: str, columns: str) -> dict[str, Any] | None:
  found = await attempt(
    ctx.session, f"SELECT {columns} FROM sie_imports WHERE id = CAST(CAST(:i AS text) AS uuid) AND company_id = :c", {"i": import_id, "c": ctx.company_id}
  )
  if found.error is not None:
    raise found.error
  return json_rows(found)[0] if found.rows else None


async def _request_action(ctx: RouteContext, import_id: str, action: Literal["resume", "undo"]) -> dict[str, Any]:
  job = await request_sie_job_action(ctx.session, ctx.company_id, ctx.user.id, import_id, action)
  service.run_sie_worker_after_commit(job["id"])
  return jsonable_encoder(job)


def _with_source_accounts(result: SafeParseResult[Any], source_of: Any) -> dict[str, Any]:
  """The refusal's issues, each with the source account it concerns when that is a plain number: the user maps it in the
  next step. Anything else the caller sent is never echoed."""
  issues = []
  for issue in result.error.issues if result.error else []:
    source = source_of(issue.path)
    named = isinstance(source, str) and _ACCOUNT_DIGITS.fullmatch(source) is not None
    issues.append({"field": ".".join(map(str, issue.path)), "message": issue.message, "code": issue.code, **({"sourceAccount": source} if named else {})})
  return {"issues": issues}


# What the history renders. A whole row carries its manifest and job_result, about 20 KB, on a page the history polls.
# removed_at: when support removed an undone import from the ledger (support_remove_undone_sie_import).
_HISTORY_COLUMNS = (
  "id, filename, fiscal_year_start, fiscal_year_end, transactions_count, status, job_state, job_kind, imported_at, created_at, "
  + "job_result ->> 'repairOutcome' AS repair_outcome, job_result -> 'support_removal' ->> 'removed_at' AS removed_at"
)


@router.get("/import/sie", summary="List the company's SIE imports", response_model=None)
@with_route_context("sie_import.list")
async def list_sie_imports(request: Request, ctx: RouteContext) -> Response:
  """{data, count, limit, offset}, newest first; the id keeps imports of one moment on the same page."""
  query = {name: request.query_params.getlist(name)[0] for name in request.query_params}  # searchParams.get reads the first.
  # A number that cannot be read is no limit (or offset) at all, and is answered as null.
  limit, offset = js_parse_int(query.get("limit") or "20"), js_parse_int(query.get("offset") or "0")
  status = query.get("status")
  where = "company_id = :c" + (" AND status = :status" if status else "")
  params: dict[str, Any] = {"c": ctx.company_id, **({"status": status} if status else {})}
  found = await attempt(
    ctx.session,
    f"SELECT {_HISTORY_COLUMNS} FROM sie_imports WHERE {where} ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset",
    {**params, "limit": limit if offset is not None else None, "offset": offset},
  )
  total = await attempt(ctx.session, f"SELECT count(*) AS count FROM sie_imports WHERE {where}", params)
  count = total.first["count"] if total.first else 0
  error = found.error or total.error or range_error(offset, count)
  if error is not None:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": json_rows(found), "count": count, "limit": limit, "offset": offset})


class _UploadSchema(ZodModel):
  filename: Annotated[ZString, max_len(255), regex(SIE_FILE_EXTENSION_PATTERN_SOURCE, ignore_case=True)]
  size: Annotated[ZInt, gt(0), lte(FILE_BYTES)]


@router.post("/import/sie/upload", summary="Reserve a signed SIE upload", response_model=None)
@with_route_context("sie_import.upload", require_write=True)
async def reserve_sie_upload(request: Request, ctx: RouteContext) -> Response:
  """201 {data: {path, token}}: PUT the file to /storage/v1/object/upload/sign/sie-files/{path}?token={token}, once, then
  send the path to parse or execute as `storagePath`."""
  parse(_UploadSchema, json_parse(await request.body()))
  path, token = create_signed_sie_upload(ctx.company_id)
  return JSONResponse({"data": {"path": path, "token": token}}, status_code=201)


@router.get("/import/sie/holds", summary="List years held by an SIE import", response_model=None)
@with_route_context("sie_import.holds")
async def list_sie_import_holds(ctx: RouteContext) -> Response:
  held = await attempt(
    ctx.session,
    "SELECT id, name, import_hold, opening_balance_review_token, opening_balance_entry_id FROM fiscal_periods "
    + "WHERE company_id = :c AND (import_hold IS NOT NULL OR opening_balance_review_token IS NOT NULL) ORDER BY period_start",
    {"c": ctx.company_id},
  )
  if held.error is not None:
    raise held.error
  return JSONResponse({"data": jsonable_encoder(json_rows(held))}, headers={"Cache-Control": "no-store"})


class _OpeningBalanceVouchersQuery(ZodModel):
  from_date: SaneIsoDate
  to_date: SaneIsoDate


@router.get("/import/sie/opening-balance-vouchers", summary="List the posted opening-balance vouchers in a file's year", response_model=None)
@with_route_context("sie_import.opening_balance_vouchers")
async def list_opening_balance_vouchers(request: Request, ctx: RouteContext) -> Response:
  """Fortknox-only: the journal_entries read ImportReviewStep made with the browser Supabase client."""
  try:
    query = validate_query(request.query_params, _OpeningBalanceVouchersQuery, log=ctx.log, operation="sie_import.opening_balance_vouchers")
  except ValidationFailed as failed:
    return failed.response
  read = await attempt(
    ctx.session,
    "SELECT import_batch_id FROM journal_entries WHERE company_id = :c AND source_type = 'opening_balance' AND status = 'posted' "
    + "AND entry_date BETWEEN :from_date AND :to_date",
    {"c": ctx.company_id, "from_date": date.fromisoformat(query.from_date), "to_date": date.fromisoformat(query.to_date)},
  )
  if read.error is not None:
    raise read.error
  return JSONResponse({"data": jsonable_encoder(json_rows(read))}, headers={"Cache-Control": "no-store"})


def _account_type(number: str) -> str:
  group = int(number[:2])
  match number[0]:
    case "1":
      return "asset"
    case "2":
      return "equity" if group <= 20 else "liability"
    case "3":
      return "revenue"
    case "8":
      return "revenue" if group in (83, 84) else "expense"
    case _:
      return "expense"


async def _add_missing_accounts(session: AsyncSession, rows: list[dict[str, Any]]) -> DbResult:
  columns = list(rows[0])
  values = ", ".join(f"({', '.join(f':{c}_{i}' for c in columns)})" for i in range(len(rows)))
  return await attempt(
    session,
    f"INSERT INTO chart_of_accounts ({', '.join(columns)}) VALUES {values} ON CONFLICT (company_id, account_number) DO NOTHING RETURNING account_number",
    {f"{c}_{i}": row[c] for i, row in enumerate(rows) for c in columns},
  )


@router.post("/import/sie/create-accounts", summary="Create the accounts an SIE file defines", response_model=None)
@with_route_context("sie_import.create_accounts", require_write=True)
async def create_sie_accounts(request: Request, ctx: RouteContext) -> Response:
  """Accounts the chart already holds are left as they are, so the request can be sent again."""
  log, request_id = ctx.log, ctx.request_id
  try:
    body = json_parse((await request.body()).decode("utf-8", "replace"))
  except ValueError:
    return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id)
  checked = safe_parse(SIECreateAccountsSchema, body)
  if checked.data is None:

    def number_of(path: Any) -> Any:
      if len(path) != 3 or path[0] != "accounts" or path[2] != "number":
        return None
      account = body["accounts"][path[1]]
      return account.get("number") if isinstance(account, dict) else None

    return error_response(checked.error, log, request_id=request_id, details=_with_source_accounts(checked, number_of))

  rows = []
  for account in checked.data.accounts:
    account_type = _account_type(account.number)
    rows.append(
      {
        "user_id": ctx.user.id,
        "company_id": ctx.company_id,
        "account_number": account.number,
        "account_name": account.name,
        "account_class": int(account.number[0]) or 1,
        "account_group": account.number[:2],
        "account_type": account_type,
        "normal_balance": "debit" if account_type in ("asset", "expense") else "credit",
        "plan_type": "full_bas",
        "is_active": True,
        "is_system_account": False,
        "sort_order": int(account.number),
      }
    )

  created = 0
  for start in range(0, len(rows), _BATCH_SIZE):
    result = await _add_missing_accounts(ctx.session, rows[start : start + _BATCH_SIZE])
    if result.error is not None:
      log.error("Error upserting accounts batch", error=str(result.error))
      message = f"Kunde inte skapa konton (batch {start // _BATCH_SIZE + 1}): {get_error_message(result.error)}. {created} konton skapades innan felet."
      return JSONResponse({"error": message, "created": created}, status_code=500)
    created += len(result.rows)
  return JSONResponse({"success": True, "created": created, "message": f"Created {created} new accounts"})


@router.post("/import/sie/execute", summary="Submit an SIE file for import", response_model=None)
@with_route_context("sie_import.execute", require_write=True)
async def execute_sie_import(request: Request, ctx: RouteContext) -> Response:
  """multipart/form-data: `file`, or `storagePath` + `filename` for one uploaded straight to storage; `options` and
  `mappings` as JSON. Without `mappings` the account mapping is the one the upload would suggest. Answers 202: the ledger
  work is the import job's."""
  log, request_id = ctx.log, ctx.request_id
  try:
    form = await request.form()
    file = await read_sie_request_file(form, ctx.company_id)
    if file is None:
      return error_response_from_code("SIE_PARSE_NO_FILE", log, request_id=request_id)
    if not has_sie_file_extension(file.name):
      return error_response_from_code("SIE_PARSE_INVALID_TYPE", log, request_id=request_id)
    if len(file.content) > FILE_BYTES:
      return error_response_from_code("SIE_PARSE_FILE_TOO_LARGE", log, request_id=request_id)
    if not file.content:
      return error_response_from_code("SIE_PARSE_EMPTY", log, request_id=request_id)
    try:
      raw_options = json_parse(str(form.get("options", "{}")))
    except ValueError:
      return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id)
    options = zod_output(parse(SIEJobOptionsSchema, raw_options))
    content = service.decode_sie_file(file.content)
    if form.get("mappings"):
      try:
        raw_mappings = json_parse(str(form["mappings"]))
      except ValueError:
        return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id)
      checked = safe_parse(SIEJobMappingsSchema, raw_mappings)
      if checked.data is None:

        def source_of(path: Any) -> Any:
          if not path or not isinstance(raw_mappings, list) or not isinstance(path[0], int):
            return None
          mapping = raw_mappings[path[0]]
          return mapping.get("sourceAccount") if isinstance(mapping, dict) else None

        return error_response(checked.error, log, request_id=request_id, details=_with_source_accounts(checked, source_of))
      mappings = zod_output(checked.data)
    else:
      mappings = await _suggested_mappings(ctx, service.parse_sie_file(content))
    job = await _submit(ctx, content, mappings, {**options, "filename": file.name}, file)
  except SIEJobValidationError as error:
    return sie_job_validation_response(error, log, request_id)
  service.run_sie_worker_after_commit(job["id"])
  status_url = f"/api/import/sie/{job['id']}"
  return JSONResponse(
    {"data": {"importId": str(job["id"]), "state": job["job_state"], "statusUrl": status_url}},
    status_code=202,
    headers={"Location": status_url, "Retry-After": "2"},
  )


async def _suggested_mappings(ctx: RouteContext, parsed: Mapping[str, Any]) -> list[dict[str, Any]]:
  stored = await service.load_mappings(ctx.session, ctx.company_id)
  # The upload's own decision (#3312): a stored 9xxx target for an account with amounts would be refused by the job.
  suggested = service.suggest_sie_mappings(parsed, list(BAS_REFERENCE), stored)
  return zod_output(parse(SIEJobMappingsSchema, suggested["mappings"]))


async def _submit(ctx: RouteContext, content: str, mappings: list[dict[str, Any]], options: dict[str, Any], file: SIERequestFile) -> dict[str, Any]:
  return await service.submit_sie_job(ctx.session, ctx.company_id, ctx.user.id, content, mappings, options, file)


@router.post("/import/sie/append-plan", summary="Preview adding a file's new verifikat to an imported year", response_model=None)
@with_route_context("sie_import.append_plan")
async def plan_sie_append(request: Request, ctx: RouteContext) -> Response:
  """The wizard's "Lägg till nya verifikat" preview (issue #108): what an append of the uploaded file to its imported year
  would do, voucher by voucher, read-only. Takes the execute route's form. The same planner refuses at submit and decides
  in the job."""
  log, request_id = ctx.log, ctx.request_id
  try:
    form = await request.form()
    file = await read_sie_request_file(form, ctx.company_id)
    if file is None:
      return error_response_from_code("SIE_PARSE_NO_FILE", log, request_id=request_id)
    if not has_sie_file_extension(file.name):
      return error_response_from_code("SIE_PARSE_INVALID_TYPE", log, request_id=request_id)
    try:
      raw_options = json_parse(str(form.get("options", "{}")))
    except ValueError:
      return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id)
    options = safe_parse(SIEAppendPlanOptionsSchema, raw_options)
    if options.data is None:
      return error_response(options.error, log, request_id=request_id)
    parsed = service.parse_sie_file(service.decode_sie_file(file.content))
    if sent := form.get("mappings"):
      try:
        raw_mappings = json_parse(str(sent))
      except ValueError:
        return error_response_from_code("VALIDATION_ERROR", log, request_id=request_id)
      checked = safe_parse(SIEJobMappingsSchema, raw_mappings)
      if checked.data is None:
        return error_response(checked.error, log, request_id=request_id)
      mappings = zod_output(checked.data)
    else:
      mappings = await _suggested_mappings(ctx, parsed)
    await fiscal_year.resolve_sie_fiscal_year(ctx.session, ctx.company_id, parsed)
    plan = await append.plan_sie_append(ctx.session, ctx.company_id, parsed, mappings, zod_output(options.data))
  except SIEIntakeNotFoundError:
    return error_response_from_code(
      "NOT_FOUND",
      log,
      request_id=request_id,
      message_sv="Den uppladdade SIE-filen hittades inte. Ladda upp filen igen.",
      message_en="The uploaded SIE file was not found. Upload the file again.",
      details={"field": "storagePath"},
    )
  except SIEJobValidationError as error:
    return sie_job_validation_response(error, log, request_id)
  return JSONResponse({"data": jsonable_encoder(plan.to_json())})


@router.get("/import/sie/{import_id}", summary="Get an SIE import", response_model=None)
@with_route_context("sie_import.get")
async def get_sie_import(request: Request, ctx: RouteContext, import_id: str) -> Response:
  import_id = parse(_ImportId, import_id)
  found = await _find_import(ctx, import_id, _PROGRESS_COLUMNS if "progress" in request.query_params else "*")
  if found is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  recovery = {} if found["job_state"] else {"recovery_url": f"/api/import/sie/{import_id}/recovery"}
  return JSONResponse({"data": jsonable_encoder(found), **recovery}, headers=_PRIVATE)


@router.delete("/import/sie/{import_id}", summary="Refuse to delete an SIE import", response_model=None)
@with_route_context("sie_import.delete", require_write=True)
async def delete_sie_import(ctx: RouteContext, import_id: str) -> Response:
  """Import history is kept, also a failed legacy import's, whose outcome nobody knows."""
  found = await _find_import(ctx, parse(_ImportId, import_id), "status, job_state")
  if found is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  code = "SIE_IMPORT_HISTORY_RETAINED" if found["job_state"] else "SIE_IMPORT_LEGACY_REVIEW_REQUIRED"
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id)


@router.get("/import/sie/{import_id}/recovery", summary="Review a legacy SIE import", response_model=None)
@with_route_context("sie_import.recovery")
async def get_sie_import_recovery(ctx: RouteContext, import_id: str) -> Response:
  data = await assess_legacy_sie_import(ctx.session, ctx.company_id, parse(_ImportId, import_id))
  if data is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": jsonable_encoder(data)}, headers=_PRIVATE)


@router.post("/import/sie/{import_id}/action", summary="Resume or undo an SIE import", response_model=None)
@with_route_context("sie_import.action", require_write=True)
async def act_on_sie_import(request: Request, ctx: RouteContext, import_id: str) -> Response:
  try:
    body = await validate_body(request, SIEJobActionSchema)
  except ValidationFailed as failed:
    return failed.response
  job = await _request_action(ctx, import_id, body.action)
  return JSONResponse({"data": job}, status_code=202, headers={"Retry-After": "2"})


async def _queue_undo(ctx: RouteContext, import_id: str) -> Response:
  job = await _request_action(ctx, import_id, "undo")
  return JSONResponse({"data": job, "importId": job["id"], "state": job["job_state"]}, status_code=202)


@router.delete("/import/sie/{import_id}/undo", summary="Undo an SIE import", response_model=None)
@with_route_context("sie_import.undo", require_write=True)
async def undo_sie_import(ctx: RouteContext, import_id: str) -> Response:
  """Compatibility endpoint: queues the storno of the import's own verifikat; never deletes by fiscal year."""
  return await _queue_undo(ctx, import_id)


@router.post("/import/sie/{import_id}/replace", summary="Undo an SIE import before replacing it", response_model=None)
@with_route_context("sie_import.replace", require_write=True)
async def replace_sie_import(ctx: RouteContext, import_id: str) -> Response:
  """Compatibility endpoint: the same as undo."""
  return await _queue_undo(ctx, import_id)
