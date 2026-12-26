"""Supplier register import routes (ports of src/app/api/import/suppliers/{parse,execute}, import_export.api.02):

POST /import/suppliers/parse     read an Excel or CSV file and mark the suppliers the company already has
POST /import/suppliers/execute   import the confirmed rows
"""

from collections.abc import Sequence
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.periods import SupplierImportExecuteSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.parties.rows import json_rows, select_rows
from api.sie.endpoints import router
from api.sie.shared.register_match import RegisterMatcher
from api.sie.shared.register_parse_route import RegisterParser, register_parse_response
from api.sie.suppliers.execute import execute_supplier_import
from api.sie.suppliers.parser import parse_suppliers_file
from api.sie.suppliers.types import ParsedSupplierRow


async def _annotated(ctx: RouteContext, rows: Sequence[ParsedSupplierRow]) -> tuple[list[dict[str, Any]], int]:
  """Each row with the supplier it matches, or the same-name one the user is asked about. The matcher is the one execute
  uses, so the preview cannot promise a match the import then misses."""
  found = await select_rows(ctx.session, "suppliers", {"company_id": ctx.company_id}, columns="id, name, org_number, email", order="id")
  if found.error is not None:
    raise found.error
  matcher = RegisterMatcher(json_rows(found))
  annotated: list[dict[str, Any]] = []
  duplicates = 0
  for row in rows:
    match = possible = None
    if hit := matcher.find(row):
      if hit.possible:
        possible = {"supplier_id": hit.record["id"], "existing_name": hit.record["name"]}
      else:
        match = {"supplier_id": hit.record["id"], "matched_by": hit.matched_by, "existing_name": hit.record["name"]}
        duplicates += 1
    annotated.append({**row, "duplicate_match": match, "possible_duplicate": possible})
  return annotated, duplicates


_SUPPLIERS = RegisterParser(register="supplier", parse=parse_suppliers_file, annotate=_annotated)


@router.post("/import/suppliers/parse", summary="Parse a supplier register file", response_model=None)
@with_route_context("register_import.suppliers.parse")
async def parse_supplier_import(request: Request, ctx: RouteContext) -> Response:
  """Detects the columns (or takes `column_overrides`), reads the rows, and marks each that matches an existing supplier. A
  supplier with the same name and nothing else in common is only a possible duplicate. Writes nothing."""
  return await register_parse_response(request, ctx, _SUPPLIERS)


@router.post("/import/suppliers/execute", summary="Import confirmed supplier rows", response_model=None)
@with_route_context("register_import.suppliers.execute", require_write=True)
async def execute_supplier_import_route(request: Request, ctx: RouteContext) -> Response:
  """Creates the new suppliers, and updates or skips the existing ones. An update writes the fields the file has a value
  for, and the type, country and currency only when the file states them. The import is recorded, so it can be undone."""
  try:
    body = zod_output(await validate_body(request, SupplierImportExecuteSchema, log=ctx.log, operation="register_import.suppliers.execute"))
  except ValidationFailed as failed:
    return failed.response
  rows, update_duplicates = body["rows"], body["update_duplicates"]
  log = ctx.log.bind(rowCount=len(rows), updateDuplicates=update_duplicates)
  try:
    async with ctx.session.begin_nested():
      operation = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)
      result = await execute_supplier_import(operation, rows, update_duplicates=update_duplicates)
  except Exception as err:
    log.error("supplier import execute failed", error=str(err), errorClass=type(err).__name__)  # noqa: TRY400
    return error_response_from_code("REG_IMPORT_EXECUTE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(err)})
  log.info("supplier import complete", **{key: result[key] for key in ("created", "updated", "skipped", "failed")})
  return JSONResponse({"data": result})
