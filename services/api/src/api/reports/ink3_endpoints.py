"""The INK3 underlag of an ideell förening (ports of src/app/api/reports/ink3 and ink3/inputs). Nothing here files anything.

GET /reports/ink3 ?period_id, ?format=pdf   the underlag as JSON, or the PDF to keep beside the e-tjänst
GET, PUT /reports/ink3/inputs ?period_id    what the company has entered for the räkenskapsår: the allmännyttig statement, the
                                            per-account treatment and the ruta overrides; PUT replaces them
"""

from datetime import UTC, datetime
from typing import Literal

from fastapi import Request
from starlette.responses import Response

from api.agent.service import session_failure_response
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.api_schemas._shared import Uuid
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel
from api.reports import filing_report_service
from api.reports.endpoints import data_response, router, search_param
from api.reports.ink3 import inputs_service
from api.reports.ink3.inputs import Ink3InputsBody
from api.reports.ink3.pdf import render_ink3_underlag_pdf

__all__ = ["router"]


class _PeriodQuery(ZodModel):
  period_id: Uuid


class _UnderlagQuery(_PeriodQuery):
  format: Literal["json", "pdf"] = OMIT


def _operation(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(ctx: RouteContext, outcome: OperationOutcome) -> Response:
  return data_response(outcome.data) if outcome.ok else session_failure_response(outcome, ctx.log, ctx.request_id)


@router.get("/reports/ink3", summary="The INK3 underlag of an ideell förening", response_model=None)
@with_route_context("report.ink3", require_complete_ledger=lambda request: search_param(request, "format") == "pdf")
async def get_ink3(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, _UnderlagQuery)
  except ValidationFailed as failed:
    return failed.response
  outcome = await filing_report_service.get_ink3_underlag(_operation(ctx), query.period_id)
  if not outcome.ok or query.format != "pdf":
    return _answer(ctx, outcome)
  pdf = await render_ink3_underlag_pdf(outcome.data, generated_at=datetime.now(UTC).isoformat())
  year = outcome.data["fiscalYear"]
  filename = f"ink3-underlag-{year['start']}--{year['end']}.pdf"
  return file_response(pdf, filename=filename, content_type="application/pdf", headers={"X-Request-Id": ctx.request_id})


@router.get("/reports/ink3/inputs", summary="What the company has entered for the INK3 underlag", response_model=None)
@with_route_context("report.ink3.inputs.get")
async def get_ink3_inputs(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, _PeriodQuery)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await inputs_service.get_ink3_underlag_inputs(_operation(ctx), query.period_id))


@router.put("/reports/ink3/inputs", summary="Replace what the company has entered for the INK3 underlag", response_model=None)
@with_route_context("report.ink3.inputs.put", require_write=True)
async def put_ink3_inputs(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, _PeriodQuery)
    body = await validate_body(request, Ink3InputsBody)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await inputs_service.put_ink3_underlag_inputs(_operation(ctx), query.period_id, body))
