"""The dashboard doors of the semesterlöneskuld (ports of src/app/api/salary/vacation-liability/{reconcile,method}/route.ts):

  POST /salary/vacation-liability/reconcile   stäm av semesterlöneskuld per datum: the Semesterskuld report's confirm dialog
  GET  /salary/vacation-liability/method      how the company books the semesterlöneskuld
  POST /salary/vacation-liability/method      the salary settings row "Semesterlöneskuld" (owner or admin)

`dry_run: true` answers what would be booked with a preview_token; the commit sends the token back and is refused with 409
PREVIEW_STALE when the books moved since, so what posts is what the dialog showed.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.agent import service as operations
from api.agent.preview_token import compute_preview_token
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.api_schemas.periods import VacationLiabilityMethodSchema, VacationLiabilityReconcileSchema
from api.common.errors import error_response_from_code
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.salary import vacation_liability_reconcile
from api.salary.payment_endpoints import js_json
from api.salary.router import router

# The operation salary.vacation-liability.reconcile (lib/operations/salary-vacation-liability.ts), the same as the v1
# door's, so its preview token holds on every door.
_RECONCILE_OPERATION = "salary.vacation-liability.reconcile"
# The method pin's operation name: this door's own, never shared with another.
_METHOD_OPERATION = "salary.vacation-liability.method"


async def _pinned(
  ctx: RouteContext,
  operation_id: str,
  input_: dict[str, Any],
  run: Callable[[OperationContext, bool], Awaitable[OperationOutcome]],
  *,
  dry_run: bool,
  preview_token: str | None,
) -> Response:
  """The dry run, or the commit held to the preview its token names."""
  operation_ctx = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)
  if dry_run or preview_token:
    dry = await run(operation_ctx, True)
    if not dry.ok:
      return operations.session_failure_response(dry, ctx.log, ctx.request_id)
    token = compute_preview_token(operation_id=operation_id, company_id=ctx.company_id, input_=input_, preview=dry.preview)
    if dry_run:
      return js_json({"data": {"preview": dry.preview, "preview_token": token}})
    if token != preview_token:
      return error_response_from_code(
        "PREVIEW_STALE", ctx.log, request_id=ctx.request_id, details={"preview": to_js_value(dry.preview), "preview_token": token}
      )

  outcome = await run(operation_ctx, False)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return js_json({"data": outcome.data, **({"warnings": outcome.warnings} if outcome.warnings else {})})


@router.post("/salary/vacation-liability/reconcile", summary="Book the semesterlöneskuld at its computed value on a date", response_model=None)
@with_route_context("salary.vacation_liability.reconcile", require_write=True)
async def reconcile_vacation_liability(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, VacationLiabilityReconcileSchema)
  except ValidationFailed as failed:
    return failed.response

  async def run(operation_ctx: OperationContext, dry_run: bool) -> OperationOutcome:
    return await vacation_liability_reconcile.reconcile_vacation_liability(operation_ctx, body.as_of, dry_run=dry_run)

  return await _pinned(ctx, _RECONCILE_OPERATION, {"as_of": body.as_of}, run, dry_run=bool(body.dry_run), preview_token=body.preview_token)


@router.get("/salary/vacation-liability/method", summary="How the company books the semesterlöneskuld", response_model=None)
@with_route_context("salary.vacation_liability.method")
async def get_vacation_liability_method(ctx: RouteContext) -> Response:
  return js_json({"data": {"method": await vacation_liability_reconcile.read_vacation_liability_method(ctx.session, ctx.company_id)}})


@router.post("/salary/vacation-liability/method", summary="Change how the semesterlöneskuld is booked", response_model=None)
@with_route_context("salary.vacation_liability.method", require_admin=True)
async def set_vacation_liability_method(request: Request, ctx: RouteContext) -> Response:
  """To 'remeasure' the catch-up verifikat as of today posts first, then the setting changes. Owner or admin:
  company_settings is admin written."""
  try:
    body = await validate_body(request, VacationLiabilityMethodSchema)
  except ValidationFailed as failed:
    return failed.response

  async def run(operation_ctx: OperationContext, dry_run: bool) -> OperationOutcome:
    return await vacation_liability_reconcile.set_vacation_liability_method(operation_ctx, body.method, dry_run=dry_run)

  return await _pinned(ctx, _METHOD_OPERATION, {"method": body.method}, run, dry_run=bool(body.dry_run), preview_token=body.preview_token)
