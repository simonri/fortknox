"""The skattekontoutdrag import routes (ports of src/app/api/import/skattekonto-file/**):

POST /import/skattekonto-file/parse     read a statement and mark the rows already stored
POST /import/skattekonto-file/execute   store the confirmed rows of a statement
"""

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.accounts.ops import attempt
from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_value
from api.common.api_schemas.tail import SkattekontoFileExecuteSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.companies.org_number import check_source_org_number
from api.sie.bank_file.parser import generate_file_hash
from api.sie.endpoints import router
from api.sie.shared.encoding import decode_file_content
from api.sie.shared.register_parse_route import size_mb
from api.sie.skattekonto_file.import_file import fetch_existing_skattekonto_rows, record_skattekonto_file_import
from api.sie.skattekonto_file.parser import detect_skattekonto_file, parse_skattekonto_file
from api.skatteverket import service as skatteverket

_MAX_FILE_SIZE = 10 * 1024 * 1024


@router.post("/import/skattekonto-file/parse", summary="Parse a skattekonto statement", response_model=None)
@with_route_context("skattekonto_file.parse")
async def parse_skattekonto_file_upload(request: Request, ctx: RouteContext) -> Response:
  """Reads a CSV or .skv statement and answers its rows, with the indexes of those already stored (duplicates) and of those
  that book an upcoming row (promotions). A statement that does not sum, or that names another company, is still answered:
  the preview asks the user. Writes nothing."""
  file = (await request.form()).get("file")
  if not isinstance(file, UploadFile):
    return error_response_from_code("SKATTEKONTO_FILE_NO_FILE", ctx.log, request_id=ctx.request_id)
  data = await file.read()
  if len(data) > _MAX_FILE_SIZE:
    return error_response_from_code("SKATTEKONTO_FILE_TOO_LARGE", ctx.log, request_id=ctx.request_id, details={"sizeMb": size_mb(len(data))})
  filename = file.filename or ""
  log = ctx.log.bind(filename=filename, sizeBytes=len(data))

  try:
    content = decode_file_content(data)
    file_hash = generate_file_hash(content)
    earlier = await attempt(
      ctx.session,
      "SELECT id, status, imported_count, created_at FROM skattekonto_file_imports WHERE company_id = :c AND file_hash = :h",
      {"c": ctx.company_id, "h": file_hash},
    )
    if earlier.first is not None and earlier.first["status"] == "completed":
      done = pg_value(earlier.first)
      details = {"importId": done["id"], "importedCount": done["imported_count"], "importedAt": done["created_at"]}
      return error_response_from_code("SKATTEKONTO_FILE_DUPLICATE", log, request_id=ctx.request_id, details=details)

    # A bank's CSV uploaded here could read well enough (date;text;number) to land bank rows on the skattekonto.
    if not detect_skattekonto_file(content, filename):
      return error_response_from_code("SKATTEKONTO_FILE_NOT_RECOGNIZED", log, request_id=ctx.request_id)
    parsed = parse_skattekonto_file(content, filename)
    date_from, date_to = parsed["date_from"], parsed["date_to"]
    if date_from is None or date_to is None:
      return error_response_from_code("SKATTEKONTO_FILE_NO_ROWS", log, request_id=ctx.request_id)

    if parsed["sum_valid"] is False:
      # The figures a report of it is diagnosed from, never a row's text.
      stats = parsed["stats"]
      log.warning(
        "skattekonto file does not sum",
        openingSaldo=pg_value(parsed["opening_saldo"]),
        closingSaldo=pg_value(parsed["closing_saldo"]),
        eventsSum=pg_value(parsed["events_sum"]),
        sumDifference=pg_value(parsed["sum_difference"]),
        parsedRows=stats["parsed_rows"],
        skippedRows=stats["skipped_rows"],
        unreadableAmountRows=stats["unreadable_amount_rows"],
        dateFrom=date_from,
        dateTo=date_to,
        variant=parsed["variant"],
      )

    source = await check_source_org_number(ctx.session, ctx.company_id, parsed["org_number"])
    existing = await fetch_existing_skattekonto_rows(ctx.session, ctx.company_id, date_from, date_to)
    partition = skatteverket.partition_file_rows(skatteverket.assign_file_dedup_keys(parsed["rows"]), existing)
  except Exception as err:
    log.error("skattekonto file parse failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
    return error_response_from_code("SKATTEKONTO_FILE_PARSE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})
  return JSONResponse(
    {
      "data": {
        "parse_result": pg_value(parsed),
        "file_hash": file_hash,
        "filename": filename,
        "org_number_mismatch": source.mismatch,
        "duplicate_row_indexes": [row["index"] for row in partition["duplicates"]],
        "promotion_row_indexes": [row["index"] for row in partition["promotions"]],
      }
    }
  )


@router.post("/import/skattekonto-file/execute", summary="Import confirmed skattekonto rows", response_model=None)
@with_route_context("skattekonto_file.execute", require_write=True)
async def execute_skattekonto_file_import_route(request: Request, ctx: RouteContext) -> Response:
  """The payload picks which rows to import; which of them are duplicates is decided here, against the table."""
  try:
    body = zod_output(await validate_body(request, SkattekontoFileExecuteSchema))
  except ValidationFailed as failed:
    return failed.response
  log = ctx.log.bind(filename=body["filename"], fileHash=body["file_hash"], rowCount=len(body["rows"]))
  outcome = await record_skattekonto_file_import(OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log), body)
  if not outcome.ok:
    return operations.session_failure_response(outcome, log, ctx.request_id)
  return JSONResponse({"data": pg_value(outcome.data)})
