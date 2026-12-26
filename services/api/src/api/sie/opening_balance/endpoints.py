"""Opening balance routes (ports of src/app/api/import/opening-balance/*, import_export.api.01):

POST /import/opening-balance/parse               read an Excel or CSV balance
POST /import/opening-balance/execute             book a year's first ingående balans
POST /import/opening-balance/correct             correct it with a new verifikat and a storno
POST /import/opening-balance/correct-inline      correct it inside the same verifikat
GET  /import/opening-balance/split-per-project   preview splitting it per project
POST /import/opening-balance/split-per-project   apply the split
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.accounts.account_backfill import backfill_standard_bas_accounts
from api.accounts.ops import db_message, sqlstate
from api.agent import service as operations
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_value
from api.common.api_schemas.periods import (
  OpeningBalanceCorrectInlineSchema,
  OpeningBalanceCorrectSchema,
  OpeningBalanceExecuteSchema,
  OpeningBalanceSplitApplySchema,
  OpeningBalanceSplitQuerySchema,
)
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.logging import Logger
from api.parties.rows import select_rows
from api.sie import service as sie
from api.sie.endpoints import router
from api.sie.opening_balance import cascade, service
from api.sie.opening_balance.parser import parse_opening_balance_file
from api.sie.shared.register_parse_route import REGISTER_IMPORT_EXTENSIONS, REGISTER_IMPORT_MAX_FILE_SIZE, size_mb
from api.sie.shared.workbook_reader import UnreadableWorkbookError


def _operation(ctx: RouteContext, log: Logger) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)


def _data(data: Any) -> Response:
  return JSONResponse({"data": pg_value(data)})


@router.post("/import/opening-balance/parse", summary="Parse an opening balance file", response_model=None)
@with_route_context("opening_balance.parse")
async def parse_opening_balance(request: Request, ctx: RouteContext) -> Response:
  """Detects the columns (or takes `column_overrides`) and answers the rows matched against BAS. Writes nothing."""
  form = await request.form()
  file, raw_overrides = form.get("file"), form.get("column_overrides")
  if not isinstance(file, UploadFile):
    return error_response_from_code("OB_NO_FILE", ctx.log, request_id=ctx.request_id)
  data = await file.read()
  filename = file.filename or ""
  if len(data) > REGISTER_IMPORT_MAX_FILE_SIZE:
    return error_response_from_code("OB_FILE_TOO_LARGE", ctx.log, request_id=ctx.request_id, details={"sizeMb": size_mb(len(data))})
  extension = "." + filename.split(".")[-1].lower()
  if extension not in REGISTER_IMPORT_EXTENSIONS:
    details = {"extension": extension, "allowed": list(REGISTER_IMPORT_EXTENSIONS)}
    return error_response_from_code("OB_INVALID_FORMAT", ctx.log, request_id=ctx.request_id, details=details)

  log = ctx.log.bind(filename=filename, sizeBytes=len(data))
  overrides: Any = None
  if isinstance(raw_overrides, str) and raw_overrides:
    try:
      overrides = json_parse(raw_overrides)
    except ValueError:
      return error_response_from_code("OB_INVALID_COLUMN_OVERRIDES", log, request_id=ctx.request_id)
  try:
    return _data(parse_opening_balance_file(data, filename, overrides))
  except UnreadableWorkbookError as err:
    # The file's problem: the refusal the error names (400), not a server fault.
    return error_response(err, log, request_id=ctx.request_id)
  except Exception as err:
    log.error("opening balance parse failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
    return error_response_from_code("OB_PARSE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})


@router.post("/import/opening-balance/execute", summary="Book a year's opening balance", response_model=None)
@with_route_context("opening_balance.execute", require_write=True)
async def execute_opening_balance(request: Request, ctx: RouteContext) -> Response:
  """Posts the ingående balans from the confirmed lines and adds the BAS accounts the chart lacks."""
  try:
    body = zod_output(await validate_body(request, OpeningBalanceExecuteSchema, log=ctx.log, operation="opening_balance.execute"))
  except ValidationFailed as failed:
    return failed.response
  log = ctx.log.bind(fiscalPeriodId=body["fiscal_period_id"])
  outcome = await service.set_opening_balances(_operation(ctx, log), {**body, "description": "Ingående balanser (Excel-import)"})
  if not outcome.ok:
    return operations.session_failure_response(outcome, log, ctx.request_id)
  keys = ("journal_entry_id", "fiscal_period_id", "lines_created", "total_debit", "total_credit")
  return _data({"success": True, **{key: outcome.data[key] for key in keys}})


@router.post("/import/opening-balance/correct", summary="Correct a year's opening balance", response_model=None)
@with_route_context("opening_balance.correct", require_write=True)
async def correct_opening_balance(request: Request, ctx: RouteContext) -> Response:
  """Posts a corrected ingående balans, points the year at it and stornoes the old one (BFL 5 kap 5 §). Owner or admin
  only, in an open year without a bokslut. With `cascade` the same change is carried into the later years, and a year that
  cannot be corrected is reported."""
  try:
    body = zod_output(await validate_body(request, OpeningBalanceCorrectSchema, log=ctx.log, operation="opening_balance.correct"))
  except ValidationFailed as failed:
    return failed.response
  log = ctx.log.bind(fiscalPeriodId=body["fiscal_period_id"])
  outcome = await service.correct_opening_balances(_operation(ctx, log), body)
  if not outcome.ok:
    return operations.session_failure_response(outcome, log, ctx.request_id)
  keys = ("journal_entry_id", "reversed_entry_id", "fiscal_period_id", "lines_created", "total_debit", "total_credit", "cascade")
  return _data({"success": True, **{key: outcome.data[key] for key in keys if key in outcome.data}})


@router.post("/import/opening-balance/correct-inline", summary="Correct a year's opening balance in place", response_model=None)
@with_route_context("opening_balance.correct_inline", require_write=True)
async def correct_opening_balance_inline(request: Request, ctx: RouteContext) -> Response:
  """Strikes lines of the ingående balans and adds others inside the same verifikat (BFL 5 kap 5 §); what was struck stays
  in the rättelse log. In an open year without a bokslut. With `cascade` the change is added to each later year's
  verifikat too, and a year that cannot be corrected is reported."""
  try:
    body = zod_output(await validate_body(request, OpeningBalanceCorrectInlineSchema, log=ctx.log, operation="opening_balance.correct_inline"))
  except ValidationFailed as failed:
    return failed.response
  log = ctx.log.bind(fiscalPeriodId=body["fiscal_period_id"])
  operation = _operation(ctx, log)
  period = await service.read_period(operation, body["fiscal_period_id"])
  if period is None:
    return error_response_from_code("OB_PERIOD_NOT_FOUND", log, request_id=ctx.request_id)
  lock_date = await service.read_lock_date(operation)
  # The rättelse checks the same again; these answer what to do about it.
  refusal = await service.correction_refusal(operation, period, lock_date)
  if refusal is not None:
    return operations.session_failure_response(refusal, log, ctx.request_id)

  entry_id: str = period["opening_balance_entry_id"]
  new_lines = [
    {
      "account_number": line["account_number"],
      "debit_amount": line["debit_amount"],
      "credit_amount": line["credit_amount"],
      "line_description": line.get("line_description"),
      "dimensions": line.get("dimensions") or {},
    }
    for line in body["new_lines"]
  ]
  if new_lines:
    numbers = list(dict.fromkeys(line["account_number"] for line in new_lines))
    await backfill_standard_bas_accounts(ctx.session, ctx.company_id, ctx.user.id, numbers)
  try:
    rattelse = await engine.correct_entry_lines_inline(
      ctx.session, ctx.company_id, entry_id, [str(id_) for id_ in body["strike_line_ids"]], new_lines, ctx.user.id
    )
  except (RpcError, DBAPIError) as err:
    return _inline_refusal(ctx, log, entry_id, err)

  data = {"success": True, "journal_entry_id": entry_id, "rattelse": rattelse}
  if body.get("cascade"):
    # The rättelse is committed: the later years never turn it into an error.
    try:
      data["cascade"] = await _cascade_inline(ctx, log, period, rattelse["log_id"], lock_date)
    except Exception as err:
      log.error("inline opening balance cascade failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
      data["cascade"] = cascade.CASCADE_FAILED
  return _data(data)


def _inline_refusal(ctx: RouteContext, log: Logger, entry_id: str, err: RpcError | DBAPIError) -> Response:
  code = err.code if isinstance(err, RpcError) else sqlstate(err)
  if code == "P0001":
    # A broken rule: the function's own Swedish sentence.
    message = {"message": get_error_message(err, locale="sv"), "message_en": get_error_message(err, locale="en")}
    return JSONResponse({"error": {"code": "OB_INLINE_REFUSED", **message, "requestId": ctx.request_id}}, status_code=409)
  if code == "42501":
    return JSONResponse({"error": {"code": "FORBIDDEN", "message": get_error_message(err), "requestId": ctx.request_id}}, status_code=403)
  log.error("correct_entry_lines_inline failed for IB", error=db_message(err), entryId=entry_id)
  return error_response_from_code("OB_CORRECT_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})


async def _cascade_inline(ctx: RouteContext, log: Logger, period: Mapping[str, Any], log_id: Any, lock_date: str | None) -> cascade.CascadeResult:
  """The change is what the rättelse logged as struck and added, never what was read before it."""
  logged = await select_rows(ctx.session, "journal_entry_rattelse_log", {"id": log_id, "company_id": ctx.company_id}, columns="struck_lines, added_lines")
  if logged.error is not None or logged.first is None:
    raise RuntimeError(f"rättelse log fetch failed: {db_message(logged.error) if logged.error is not None else 'not found'}")
  struck, added = (
    [{**line, **{side: Decimal(str(line[side] or 0)) for side in ("debit_amount", "credit_amount")}} for line in logged.first[key] or []]
    for key in ("struck_lines", "added_lines")
  )
  return await cascade.cascade_opening_balance_correction(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    base_period_start=period["period_start"],
    deltas=cascade.compute_account_deltas(struck, added),
    lock_date=lock_date,
    mode="inline",
    log=log,
  )


@router.get("/import/opening-balance/split-per-project", summary="Preview splitting an opening balance per project", response_model=None)
@with_route_context("opening_balance.split_preview")
async def preview_opening_balance_split(request: Request, ctx: RouteContext) -> Response:
  """The current and the proposed lines per account, what blocks the split, and a fingerprint of it. Writes nothing."""
  try:
    query = zod_output(validate_query(request.query_params, OpeningBalanceSplitQuerySchema, log=ctx.log, operation="opening_balance.split_preview"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await sie.preview_opening_balance_split(ctx.session, ctx.company_id, ctx.user.id, fiscal_period_id=query["fiscal_period_id"])
  return _split_answer(ctx, ctx.log, outcome)


@router.post("/import/opening-balance/split-per-project", summary="Split an opening balance per project", response_model=None)
@with_route_context("opening_balance.split_per_project", require_write=True)
async def split_opening_balance_per_project(request: Request, ctx: RouteContext) -> Response:
  """Applies the split as a rättelse inside the year's ingående balans. `expected_fingerprint` pins the one the user
  reviewed."""
  try:
    body = zod_output(await validate_body(request, OpeningBalanceSplitApplySchema, log=ctx.log, operation="opening_balance.split_per_project"))
  except ValidationFailed as failed:
    return failed.response
  log = ctx.log.bind(fiscalPeriodId=body["fiscal_period_id"])
  outcome = await sie.split_opening_balances_per_project(
    ctx.session, ctx.company_id, ctx.user.id, fiscal_period_id=body["fiscal_period_id"], expected_fingerprint=body.get("expected_fingerprint")
  )
  return _split_answer(ctx, log, outcome)


def _split_answer(ctx: RouteContext, log: Logger, outcome: Mapping[str, Any]) -> Response:
  if not outcome["ok"]:
    return operations.session_failure_response(outcome, log, ctx.request_id)
  return _data(outcome["data"])
