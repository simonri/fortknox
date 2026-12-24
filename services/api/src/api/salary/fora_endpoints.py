"""GET /salary/fora?year=YYYY&month=M[&download=1] (port of src/app/api/salary/fora/route.ts): Fora's monthly report for a
payment month (api.salary.fora.monthly_report): the summary the salary run page shows before the download, or with
download=1 the JSON file the employer uploads on Fora's Mina sidor. A pure read: Fora replaces a month when the file is
sent again, so nothing is stored. v1 and MCP read the same service (operation salary-runs.fora-report.get) but get the
summary only."""

import json
from typing import Annotated, Literal

from fastapi import Request
from starlette.responses import Response

from api.common.db_error import db_error
from api.common.errors import error_response, error_response_from_code
from api.common.file_response import file_response
from api.common.js_json import js_stringify, to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import OMIT, ZCoerceInt, ZodModel, gte, lte
from api.salary.fora import monthly_report
from api.salary.payment_endpoints import js_json
from api.salary.router import router


class ForaReportQuerySchema(ZodModel):
  year: Annotated[ZCoerceInt, gte(2024), lte(2100)]
  month: Annotated[ZCoerceInt, gte(1), lte(12)]
  download: Literal["1"] = OMIT


@router.get("/salary/fora", summary="Fora's monthly report for a payment month", response_model=None)
@with_route_context("salary.fora.monthly")
async def get_fora_report(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, ForaReportQuerySchema)
  except ValidationFailed as failed:
    return failed.response

  result = await monthly_report.generate_fora_monthly_report(ctx.session, company_id=ctx.company_id, year=int(query.year), month=int(query.month))
  if not result["ok"]:
    if result["code"] == "FORA_REPORT_INCOMPLETE":
      return error_response_from_code("FORA_REPORT_INCOMPLETE", ctx.log, request_id=ctx.request_id, details={"issues": result["issues"]})
    if result["code"] == "COMPANY_NOT_FOUND":
      return error_response_from_code("COMPANY_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return error_response(db_error(result["cause"]), ctx.log, request_id=ctx.request_id)

  report = {key: value for key, value in result["data"].items() if key != "file"}
  if query.download:
    # UTF-8 JSON, Fora's encoding (spec 4.5). The name is built from digits only.
    body = json.dumps(json.loads(js_stringify(to_js_value(result["data"]["file"]))), ensure_ascii=False, indent=2)
    return file_response(body.encode(), filename=report["filename"], content_type="application/json; charset=utf-8")
  return js_json({"data": {**report, "employee_count": len(report["payrolls"])}})
