"""The skattekontoutdrag import routes (ports of src/app/api/import/skattekonto-file/**):

POST /import/skattekonto-file/execute   store the confirmed rows of a statement
"""

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_value
from api.common.api_schemas.tail import SkattekontoFileExecuteSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.sie.endpoints import router
from api.sie.skattekonto_file.import_file import record_skattekonto_file_import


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
