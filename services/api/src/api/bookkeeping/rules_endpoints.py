"""The Regler routes (ports of src/app/api/rules/route.ts and rules/[id]/route.ts, bookkeeping.api.02, at head by
bookkeeping.delta.05): the company's categorization rules with their ladder mode and the company's one-click switch,
one rule with this year's matches and its track record, and moving a rule on the ladder or setting whether it always
asks for a review; and the company's hard blocks (rules/blocks/route.ts and rules/blocks/[ruleId]/route.ts,
bookkeeping.api.13)."""

from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from starlette.responses import Response

from api.auth.service import is_company_admin
from api.bookkeeping import booking_review_rules, rules_service
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_value
from api.bookkeeping.rule_track_record import RuleTrackRecord, read_rule_track_record
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, zod_refine
from api.transactions.direct_booking_settings import read_direct_booking_settings


@router.get("/rules", summary="The company's rules, most used first", response_model=None)
@with_route_context("rule.list")
async def list_rules(ctx: RouteContext) -> Response:
  """Every rule of the active company, most used first, with its ladder mode and counters, and the company's one-click
  switch the page reads each rule's Ett klick under (ruleOneClick)."""
  try:
    async with ctx.session.begin_nested():
      data = await rules_service.list_rules(ctx.session, ctx.company_id)
      direct_booking = await read_direct_booking_settings(ctx.session, ctx.company_id)
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": data, "direct_booking": direct_booking})


# Before /rules/{rule_id}, which would take "blocks" for an id.
@router.get("/rules/blocks", summary="The company's hard blocks, every version", response_model=None)
@with_route_context("rule.blocks.list")
async def list_blocks(ctx: RouteContext) -> Response:
  """booking_review_rules (accounted#130): active and archived, newest first, and whether the caller may add or archive one
  (owner or admin). Feeds the Spärrar section of /rules."""
  data = await booking_review_rules.list_booking_review_rules(ctx.session, ctx.company_id)
  return JSONResponse({"data": pg_value(data), "can_manage": await is_company_admin(ctx.session, ctx.company_id)})


@router.post("/rules/blocks", summary="Add a hard block", response_model=None)
@with_route_context("rule.blocks.create", require_admin=True)
async def create_block(request: Request, ctx: RouteContext) -> Response:
  """A booking it matches is never booked with one click, in bulk, by a rule for automatic booking or by an agent; a
  person books it from its review. Owner or admin. Body: { accounts?, counterparty?, amount_from_sek?, vat_treatment?,
  note? }, at least one of the first four."""
  try:
    body = await validate_body(request, booking_review_rules.BookingReviewRuleInputSchema)
  except ValidationFailed as e:
    return e.response
  try:
    created = await booking_review_rules.create_booking_review_rule(ctx.session, ctx.company_id, body)
  except booking_review_rules.BookingReviewRuleWriteError as error:
    return booking_review_rules.booking_review_rule_refusal_response(error, ctx.log, ctx.request_id)
  return JSONResponse({"data": created}, status_code=201)


@router.delete("/rules/blocks/{rule_id}", summary="Archive a hard block", response_model=None)
@with_route_context("rule.blocks.archive", require_admin=True)
async def archive_block(ctx: RouteContext, rule_id: str) -> Response:
  """It stops matching now and its dated history stays in /rules and behandlingshistorik. A rule is never deleted. Owner
  or admin."""
  if not is_uuid(rule_id):
    return error_response_from_code(
      "VALIDATION_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Ogiltigt id för spärren.",
      message_en="Invalid block id.",
      details={"field": "ruleId"},
    )
  try:
    archived = await booking_review_rules.archive_booking_review_rule(ctx.session, ctx.company_id, rule_id)
  except booking_review_rules.BookingReviewRuleWriteError as error:
    return booking_review_rules.booking_review_rule_refusal_response(error, ctx.log, ctx.request_id)
  return JSONResponse({"data": archived})


@router.get("/rules/{rule_id}", summary="One rule with this year's matches", response_model=None)
@with_route_context("rule.get")
async def get_rule(ctx: RouteContext, rule_id: str) -> Response:
  """One rule with this year's matches (booked transactions whose bank text matches the counterparty or an alias), the
  company's one-click switch, and the rule's track record from the decision receipts (null when it could not be read:
  the page shows the rule without it)."""
  if not is_uuid(rule_id):
    return JSONResponse({"error": "Ogiltigt id"}, status_code=400)
  try:
    async with ctx.session.begin_nested():
      rule = await rules_service.get_rule(ctx.session, ctx.company_id, rule_id)
      if rule is None:
        return JSONResponse({"error": "Regeln finns inte"}, status_code=404)
      matches = await rules_service.list_rule_matches(ctx.session, ctx.company_id, rule)
      direct_booking = await read_direct_booking_settings(ctx.session, ctx.company_id)
      track_record: RuleTrackRecord | None
      try:
        async with ctx.session.begin_nested():
          track_record = await read_rule_track_record(ctx.session, ctx.company_id, rule_id)
      except Exception as error:
        ctx.log.warning("rule track record read failed", error=str(error))
        track_record = None
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  return JSONResponse({"data": {"rule": rule, "matches": matches, "direct_booking": direct_booking, "track_record": track_record}})


class PatchSchema(ZodModel):
  """z.object({ mode: z.enum([...]).optional(), always_review: z.boolean().optional() }).strict().refine(at least
  one). always_review (accounted#130): the rule asks for a review on every booking, so its suggestion never books with
  one click. Audited by the table's trigger."""

  model_config = ConfigDict(extra="forbid")

  mode: Literal["propose", "paused", "auto", "proposed"] = OMIT
  always_review: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "PatchSchema":
    ctx = RefineCtx()
    if "mode" not in self.model_fields_set and "always_review" not in self.model_fields_set:
      ctx.add("Ange mode eller always_review")
    ctx.done()
    return self


@router.patch("/rules/{rule_id}", summary="Move a rule on the ladder, or set whether it always asks for a review", response_model=None)
@with_route_context("rule.update", require_write=True)
async def patch_rule(request: Request, ctx: RouteContext, rule_id: str) -> Response:
  """Body: { mode?: 'propose' | 'paused', always_review?: boolean }, at least one. 'auto' is on the ladder but not
  settable until the autopilot tier (rule-driven auto-commit under the autonomy envelope) ships."""
  if not is_uuid(rule_id):
    return JSONResponse({"error": "Ogiltigt id"}, status_code=400)
  try:
    body = await validate_body(request, PatchSchema)
  except ValidationFailed as e:
    return e.response
  if "mode" in body.model_fields_set and body.mode not in rules_service.USER_SETTABLE_MODES:
    return JSONResponse(
      {"error": 'Läget "bokför själv" kommer med autopiloten. Just nu kan en regel föreslå eller vara pausad.'},
      status_code=400,
    )
  try:
    async with ctx.session.begin_nested():
      rule = await rules_service.update_rule(ctx.session, ctx.company_id, rule_id, body.model_dump(include=body.model_fields_set))
  except Exception as error:
    return JSONResponse({"error": get_error_message(error)}, status_code=500)
  if rule is None:
    return JSONResponse({"error": "Regeln finns inte"}, status_code=404)
  return JSONResponse({"data": rule})
