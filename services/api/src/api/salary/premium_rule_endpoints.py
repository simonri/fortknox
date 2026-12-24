"""OB / overtime premium rules of the active company (ports of src/app/api/salary/premium-rules/{route,[id]/route}.ts):

GET    /salary/premium-rules             the active rules, exactly the set the salary engine loads
                                         (?include_inactive=true lists switched-off rules too)
POST   /salary/premium-rules             create a rule: every named employee must belong to the company, and a
                                         monthly_divisor rule names no hourly-paid employee
PATCH  /salary/premium-rules/{rule_id}   merge the body with the stored row before checking the scope pair, the amount
                                         field of the form and the validity order, so a one-field patch cannot leave a
                                         rule that applies to nobody or carries two amounts; amount_form switches the form
DELETE /salary/premium-rules/{rule_id}   remove a rule nothing derives from; a rule a payslip line already derives from is
                                         kept and switched off (deleted=false, deactivated=true)
"""

from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.common.api_schemas.salary import CreateShiftPremiumRuleSchema, UpdateShiftPremiumRuleSchema
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.salary import shift_premium_rules
from api.salary.payment_endpoints import js_json
from api.salary.router import router

_RULE_ID = {"rule_id": "SHIFT_PREMIUM_RULE_NOT_FOUND"}


def _answer(ctx: RouteContext, result: dict[str, Any], status_code: int = 200) -> Response:
  if not result["ok"]:
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id, details=result.get("details", UNDEFINED))
  return js_json({"data": result["data"]}, status_code)


@router.get("/salary/premium-rules", summary="List the shift premium rules", response_model=None)
@with_route_context("salary.premium-rules.list")
async def list_premium_rules(request: Request, ctx: RouteContext) -> Response:
  include_inactive = request.query_params.get("include_inactive") == "true"
  return _answer(ctx, await shift_premium_rules.list_shift_premium_rules(ctx.session, company_id=ctx.company_id, include_inactive=include_inactive))


@router.post("/salary/premium-rules", summary="Create a shift premium rule", status_code=201, response_model=None)
@with_route_context("salary.premium-rules.create", require_write=True)
async def create_premium_rule(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateShiftPremiumRuleSchema, log=ctx.log, operation="salary.premium-rules.create"))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await shift_premium_rules.create_shift_premium_rule(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, input_=body), 201)


@router.patch("/salary/premium-rules/{rule_id}", summary="Update a shift premium rule", response_model=None)
@with_route_context("salary.premium-rules.update", require_write=True, uuid_params=_RULE_ID)
async def update_premium_rule(request: Request, ctx: RouteContext, rule_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, UpdateShiftPremiumRuleSchema, log=ctx.log, operation="salary.premium-rules.update"))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await shift_premium_rules.update_shift_premium_rule(ctx.session, company_id=ctx.company_id, rule_id=rule_id, input_=body))


@router.delete("/salary/premium-rules/{rule_id}", summary="Delete a shift premium rule, or switch off a used one", response_model=None)
@with_route_context("salary.premium-rules.delete", require_write=True, uuid_params=_RULE_ID)
async def delete_premium_rule(ctx: RouteContext, rule_id: str) -> Response:
  return _answer(ctx, await shift_premium_rules.delete_shift_premium_rule(ctx.session, company_id=ctx.company_id, rule_id=rule_id))
