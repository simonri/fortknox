"""GET /dashboard/step-items: the first items behind a count row of Hem's Börja (Fortknox-only: Accounted's StepItems read the
tables from the browser through supabase-js)."""

from typing import Annotated, Any

from fastapi import Request
from starlette.responses import Response

from api.common.api_schemas._shared import one_of
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import ZodModel
from api.reports.endpoints import data_response, router
from api.reports.step_items import STEP_ITEM_KINDS, load_step_rows

__all__ = ["router"]


class StepItemsQuery(ZodModel):
  kind: Annotated[Any, one_of(STEP_ITEM_KINDS)]


@router.get("/dashboard/step-items", summary="The first items behind a count row of Att göra", response_model=None)
@with_route_context("dashboard.step_items")
async def get_step_items(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, StepItemsQuery, log=ctx.log, operation="dashboard.step_items")
  except ValidationFailed as failed:
    return failed.response
  return data_response(await load_step_rows(ctx.session, ctx.company_id, query.kind, ctx.log))
