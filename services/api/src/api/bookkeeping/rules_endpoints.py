"""The Regler routes (ports of src/app/api/rules/route.ts and rules/[id]/route.ts, bookkeeping.api.02): the
company's categorization rules with their ladder mode, one rule with this year's matches, and moving a rule on the
ladder."""

from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from starlette.responses import Response

from api.bookkeeping import rules_service
from api.bookkeeping.router import router
from api.common.error_messages import get_error_message
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel


@router.get("/rules", summary="The company's rules, most used first", response_model=None)
@with_route_context("rule.list")
async def list_rules(ctx: RouteContext) -> Response:
  try:
    async with ctx.session.begin_nested():
      data = await rules_service.list_rules(ctx.session, ctx.company_id)
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": data})


@router.get("/rules/{rule_id}", summary="One rule with this year's matches", response_model=None)
@with_route_context("rule.get")
async def get_rule(ctx: RouteContext, rule_id: str) -> Response:
  """One rule with this year's matches (booked transactions whose bank text matches the counterparty or an alias)."""
  if not is_uuid(rule_id):
    return JSONResponse({"error": "Ogiltigt id"}, status_code=400)
  try:
    async with ctx.session.begin_nested():
      rule = await rules_service.get_rule(ctx.session, ctx.company_id, rule_id)
      if rule is None:
        return JSONResponse({"error": "Regeln finns inte"}, status_code=404)
      matches = await rules_service.list_rule_matches(ctx.session, ctx.company_id, rule)
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": {"rule": rule, "matches": matches}})


class PatchSchema(ZodModel):
  """z.object({ mode: z.enum(['propose', 'paused', 'auto', 'proposed']) }).strict()"""

  model_config = ConfigDict(extra="forbid")

  mode: Literal["propose", "paused", "auto", "proposed"]


@router.patch("/rules/{rule_id}", summary="Move a rule on the ladder", response_model=None)
@with_route_context("rule.update", require_write=True)
async def patch_rule(request: Request, ctx: RouteContext, rule_id: str) -> Response:
  """Body: { mode: 'propose' | 'paused' }. 'auto' is on the ladder but not settable until the autopilot tier
  (rule-driven auto-commit under the autonomy envelope) ships."""
  if not is_uuid(rule_id):
    return JSONResponse({"error": "Ogiltigt id"}, status_code=400)
  try:
    body = await validate_body(request, PatchSchema)
  except ValidationFailed as e:
    return e.response
  if body.mode not in rules_service.USER_SETTABLE_MODES:
    return JSONResponse(
      {"error": 'Läget "bokför själv" kommer med autopiloten. Just nu kan en regel föreslå eller vara pausad.'},
      status_code=400,
    )
  try:
    async with ctx.session.begin_nested():
      rule = await rules_service.set_rule_mode(ctx.session, ctx.company_id, rule_id, body.mode)
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  if rule is None:
    return JSONResponse({"error": "Regeln finns inte"}, status_code=404)
  return JSONResponse({"data": rule})
