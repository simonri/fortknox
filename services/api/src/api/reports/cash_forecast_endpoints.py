# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The Likviditetsprognos page's routes (ports of src/app/api/reports/cash-forecast/**):

GET /reports/cash-forecast                    ?weeks (1-26, default 13): the projection, and the open rows dated before today that it
                                              leaves out, which the page offers to cancel
POST /reports/cash-forecast/rows              money a person expects in or out
POST /reports/cash-forecast/rows/{id}/cancel  the row leaves the forecast and stays on record
"""

from typing import Annotated

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.dates import add_days_iso
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.invariants.uuid import is_uuid
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZCoerceInt, ZodModel, gte, lte
from api.reports import forecast_build, forecast_rows
from api.reports.endpoints import data_response, refused, router
from api.reports.forecast_rows import CancelForecastRowInput, CreateManualForecastRowInput, ListForecastRowsInput

__all__ = ["router"]

PAST_ROWS_SHOWN = 100
"""Open rows dated before today the page lists for cancelling; older ones wait for the next page load."""


class CashForecastQuery(ZodModel):
  """cashForecastGet.input (src/lib/operations/cash-forecast.ts)."""

  weeks: Annotated[ZCoerceInt, gte(1), lte(forecast_build.MAX_FORECAST_WEEKS)] = OMIT


def _operation(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.get("/reports/cash-forecast", summary="The liquidity forecast", response_model=None)
@with_route_context("report.cash_forecast")
async def get_cash_forecast(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, CashForecastQuery, log=ctx.log, operation="report.cash_forecast")
  except ValidationFailed as failed:
    return failed.response
  try:
    forecast = await forecast_build.build_cash_forecast(ctx.session, ctx.company_id, weeks=query.weeks)
  except Exception as error:
    ctx.log.error("cash forecast failed", error=str(error))  # noqa: TRY400 - log.error, as the TS logged it
    return refused(ctx, "CASH_FORECAST_FAILED")

  asked = ListForecastRowsInput(status="open", to=add_days_iso(forecast["today"], -1), limit=PAST_ROWS_SHOWN)
  past = await forecast_rows.list_forecast_rows(_operation(ctx), asked)
  if not past.ok:
    return session_failure_response(past, ctx.log, ctx.request_id)
  # A row that points at an invoice yields to it: not offered for cancelling.
  past_rows = [row for row in past.data["rows"] if not row["invoice_id"] and not row["supplier_invoice_id"]]
  return JSONResponse({"data": to_js_value({"forecast": forecast, "past_rows": past_rows})}, headers=PRIVATE_NO_STORE_HEADERS)


@router.post("/reports/cash-forecast/rows", summary="Add expected money to the liquidity forecast", response_model=None)
@with_route_context("report.cash_forecast.add_row", require_write=True)
async def add_cash_forecast_row(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, CreateManualForecastRowInput, log=ctx.log, operation="report.cash_forecast.add_row")
  except ValidationFailed as failed:
    return failed.response
  outcome = await forecast_rows.create_manual_forecast_row(_operation(ctx), body)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": to_js_value(outcome.data)}, status_code=201)


@router.post("/reports/cash-forecast/rows/{id}/cancel", summary="Cancel a row of the liquidity forecast", response_model=None)
@with_route_context("report.cash_forecast.cancel_row", require_write=True)
async def cancel_cash_forecast_row(ctx: RouteContext, id: str) -> Response:
  if not is_uuid(id):
    return refused(ctx, "CASH_FORECAST_ROW_NOT_FOUND")
  outcome = await forecast_rows.cancel_forecast_row(_operation(ctx), CancelForecastRowInput(cash_forecast_row_id=id), dry_run=False)
  if not outcome.ok:
    return session_failure_response(outcome, ctx.log, ctx.request_id)
  return data_response(outcome.data)
