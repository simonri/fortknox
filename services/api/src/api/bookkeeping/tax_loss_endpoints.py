"""The underskottsregister routes (ports of src/app/api/bookkeeping/tax-loss-carryforwards/route.ts, [id]/route.ts and
proposal/route.ts). Behind BOLAGET_COMPANY_IDS, for companies that file INK2; the register is the closing module's."""

from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_value
from api.closing import loss_carryforward
from api.closing import service as closing
from api.closing.loss_carryforward import SaveLossCarryforwardSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import ZodModel, ZString, uuid, zod_output

_P = "/bookkeeping/tax-loss-carryforwards"


def _operation_context(ctx: RouteContext) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _answer(ctx: RouteContext, outcome: Any) -> Response:
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse({"data": pg_value(outcome.data)}, status_code=201 if outcome.created else 200)


@router.get(_P, summary="The underskottsregister, every fiscal year oldest first", response_model=None)
@with_route_context("bookkeeping.tax-loss-carryforwards.list")
async def list_tax_loss_carryforwards(ctx: RouteContext) -> Response:
  """IL 40 kap.: each year checked against the year before it."""
  return _answer(ctx, await loss_carryforward.list_loss_carryforwards(_operation_context(ctx)))


@router.post(_P, summary="Save one fiscal year of the underskottsregister", response_model=None)
@with_route_context("bookkeeping.tax-loss-carryforwards.save", require_write=True)
async def save_tax_loss_carryforward(request: Request, ctx: RouteContext) -> Response:
  """Insert or replace by fiscal_period_id, its spärrar and carried-forward deficit computed. ?dry_run=true answers what
  would be stored and writes nothing."""
  try:
    body = await validate_body(request, SaveLossCarryforwardSchema, log=ctx.log, operation="bookkeeping.tax-loss-carryforwards.save")
  except ValidationFailed as e:
    return e.response
  dry_run = request.query_params.get("dry_run") == "true"
  return _answer(ctx, await loss_carryforward.save_loss_carryforward(_operation_context(ctx), zod_output(body), dry_run=dry_run))


class ProposalQuerySchema(ZodModel):
  fiscal_period_id: Annotated[ZString, uuid()]


@router.get(f"{_P}/proposal", summary="What the app already knows about a year's deficit", response_model=None)
@with_route_context("bookkeeping.tax-loss-carryforwards.proposal")
async def propose_tax_loss_carryforward(request: Request, ctx: RouteContext) -> Response:
  """The previous year in the register, its INK2 underskott, its slutskattebesked, and the year's result before the
  deduction. Nothing is written: the user confirms a figure and saves it."""
  try:
    query = validate_query(request.query_params, ProposalQuerySchema, log=ctx.log, operation="bookkeeping.tax-loss-carryforwards.proposal")
  except ValidationFailed as e:
    return e.response
  return _answer(ctx, await closing.propose_loss_carryforward(_operation_context(ctx), query.fiscal_period_id))


@router.get(f"{_P}/{{carryforward_id}}", summary="One fiscal year of the underskottsregister", response_model=None)
@with_route_context("bookkeeping.tax-loss-carryforwards.get")
async def get_tax_loss_carryforward(ctx: RouteContext, carryforward_id: str) -> Response:
  return _answer(ctx, await loss_carryforward.get_loss_carryforward(_operation_context(ctx), carryforward_id))
