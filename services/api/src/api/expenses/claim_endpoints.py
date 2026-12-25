"""Expense claim (utlägg) routes: ports of src/app/api/expense-claims/route.ts, [id]/route.ts, payouts/route.ts and
suggest-template/route.ts (purchasing.api.01).

  GET    /expense-claims                    the company's claims (status filter)
  POST   /expense-claims                    register a claim and post its verifikat
  DELETE /expense-claims/{id}               remove an unpaid claim (its verifikat reversed with a storno, never deleted)
  GET    /expense-claims/payouts            the payout batches
  POST   /expense-claims/payouts            record that one person was paid back for their claims
  POST   /expense-claims/suggest-template   the AI fallback of the expense template chooser

The rules live in api.expenses.claim_actions, shared with the v1 operations and the MCP tools.
"""

from typing import Annotated, Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import service as agent_service
from api.ai import get_ai_service
from api.ai.config import get_ai_status
from api.ai.types import AiMeter, GenerateStructuredRequest, StructuredSchema
from api.bookkeeping.rows import pg_value
from api.common.api_schemas.tail import CreateExpenseClaimSchema, CreateExpensePayoutSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZNumber, ZodModel, ZString, gte, max_len, min_len, trim, zod_output
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.expenses import claim_actions, claims_service
from api.expenses.claim_actions import ExpenseOperationContext
from api.expenses.router import router


def _ctx(ctx: RouteContext) -> ExpenseOperationContext:
  return ExpenseOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


@router.get("/expense-claims", summary="List expense claims", response_model=None)
@with_route_context("expense_claims.list")
async def list_expense_claims(request: Request, ctx: RouteContext) -> Response:
  status = request.query_params.get("status")
  claims = await claims_service.list_expense_claims(ctx.session, ctx.company_id, status=status if status in ("registered", "paid") else None)
  return JSONResponse({"data": claims})


@router.post("/expense-claims", summary="Register an expense claim", response_model=None)
@with_route_context("expense_claims.create", require_write=True)
async def create_expense_claim(request: Request, ctx: RouteContext) -> Response:
  """Register an utlägg and post its verifikat (shared with the v1 operation expense-claims.create and
  gnubok_create_expense_claim)."""
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, CreateExpenseClaimSchema))
  except ValidationFailed as failed:
    return failed.response
  # `?? undefined`: a null employee, document or inbox item is the key left out.
  input_ = {k: v for k, v in body.items() if not (k in ("employee_id", "document_id", "inbox_item_id") and v is None)}
  outcome = await claim_actions.create_expense_claim(_ctx(ctx), input_)
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse({"data": pg_value(outcome.data)}, status_code=201)


@router.get("/expense-claims/payouts", summary="List expense payout batches", response_model=None)
@with_route_context("expense_claims.payouts.list")
async def list_payouts(request: Request, ctx: RouteContext) -> Response:
  return JSONResponse({"data": await claims_service.list_payout_batches(ctx.session, ctx.company_id)})


@router.post("/expense-claims/payouts", summary="Record an expense payout", response_model=None)
@with_route_context("expense_claims.payouts.create", require_write=True)
async def create_payout(request: Request, ctx: RouteContext) -> Response:
  """Record that one person was paid back for their claims (shared with expense-claims.record-payout and
  gnubok_record_expense_payout)."""
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, CreateExpensePayoutSchema))
  except ValidationFailed as failed:
    return failed.response
  outcome = await claim_actions.record_expense_payout(_ctx(ctx), {**body, "claim_ids": [str(c) for c in body["claim_ids"]]})
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse({"data": {"ok": True, **pg_value(outcome.data)}}, status_code=201)


@router.delete("/expense-claims/{claim_id}", summary="Delete an expense claim", response_model=None)
@with_route_context("expense_claims.delete", require_write=True, uuid_params={"claim_id": "EXPENSE_CLAIM_NOT_FOUND"})
async def delete_expense_claim(request: Request, ctx: RouteContext, claim_id: str) -> Response:
  """Remove an unpaid utlägg. Its verifikat is reversed with a storno entry, never deleted (BFL 5 kap 5 §)."""
  outcome = await claim_actions.remove_expense_claim(_ctx(ctx), claim_id)
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": pg_value(outcome.preview)})
  return JSONResponse({"data": {"id": claim_id, "deleted": True, "reversal_entry_id": outcome.data["reversal_entry_id"]}})


# ── suggest-template ───────────────────────────────────────────────────────────────────────────────────────────────


class _Candidate(ZodModel):
  id: Annotated[ZString, trim(), min_len(1), max_len(80)]
  name: Annotated[ZString, trim(), min_len(1), max_len(120)]
  hint: Annotated[ZString, trim(), max_len(240)] | None = None


class SuggestTemplateSchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(2), max_len(300)]
  amount: Annotated[ZNumber, gte(0)] | None = None
  candidates: Annotated[list[_Candidate], min_len(1), max_len(80)]


_SUGGEST_SYSTEM = (
  "You classify Swedish business expenses onto booking templates. "
  + "Pick the best matching template ids for the expense, most likely first. "
  + "Only return ids from the provided catalog. Return at most 3; return none if nothing fits."
)

_SUGGEST_SCHEMA = StructuredSchema(
  name="template_suggestions",
  json_schema={
    "type": "object",
    "additionalProperties": False,
    "required": ["template_ids"],
    "properties": {"template_ids": {"type": "array", "maxItems": 3, "items": {"type": "string"}}},
  },
)


def _js_number_text(value: Any) -> str:
  f = float(value)
  return str(int(f)) if f == int(f) and abs(f) < 2**53 else repr(f)


@router.post("/expense-claims/suggest-template", summary="Suggest expense templates", response_model=None)
@with_route_context("expense_claims.suggest_template")
async def suggest_template(request: Request, ctx: RouteContext) -> Response:
  """The AI fallback of the expense template chooser: ranks the caller's candidate templates for a description the
  keyword lists have never seen. An empty result is a valid answer, never an error."""
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, SuggestTemplateSchema))
  except ValidationFailed as failed:
    return failed.response
  blocked = await require_capability(ctx.session, ctx.company_id, CAPABILITY.ai)
  if blocked is not None:
    return blocked
  if not get_ai_status().configured:
    return JSONResponse({"data": {"template_ids": []}})

  candidates = body["candidates"]
  try:
    catalog = "\n".join(f"{c['id']} | {c['name']}{f' | {c["hint"]}' if c.get('hint') else ''}" for c in candidates)
    amount = body.get("amount")
    result = await get_ai_service().generate_structured(
      GenerateStructuredRequest(
        tier="extraction",
        meter=AiMeter(feature="expense_template_suggest", company_id=str(ctx.company_id)),
        system=_SUGGEST_SYSTEM,
        prompt=f"Expense description: {body['description']}\nAmount (SEK-equivalent): {'unknown' if amount is None else _js_number_text(amount)}"
        + f"\n\nTemplate catalog (id | name | hint):\n{catalog}",
        max_tokens=300,
        schema=_SUGGEST_SCHEMA,
      )
    )
    parsed = result.value if isinstance(result.value, dict) else None
    known = {c["id"] for c in candidates}
    raw = parsed.get("template_ids") if parsed is not None else None
    ids = [i for i in raw if isinstance(i, str) and i in known][:3] if isinstance(raw, list) else []
    return JSONResponse({"data": {"template_ids": ids}})
  except Exception as err:
    # A suggestion is decoration: degrade to none instead of failing the UI.
    ctx.log.warning("template suggestion failed", error=str(err))
    return JSONResponse({"data": {"template_ids": []}})
