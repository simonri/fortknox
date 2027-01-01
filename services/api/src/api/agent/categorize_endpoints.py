"""The assistant's read of one bank transaction (ports of src/app/api/agent/categorize/**; the cron is api.agent.jobs):

POST /agent/categorize          the account the assistant picks among the deterministic candidates; it never posts anything
POST /agent/categorize/outcome  one anonymous calibration sample: the model's score and whether its account was the one booked
"""

from contextlib import nullcontext
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from api.agent import repository
from api.agent.access import ai_unconfigured, assistant_company, assistant_member, refused
from api.agent.categorize import read as assistant_read
from api.agent.categorize.read_shape import read_is_fresh
from api.ai import get_ai_status
from api.common.error_messages import get_error_message
from api.common.js_json import json_parse, to_js_value
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import OMIT, ZInt, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, safe_parse, uuid
from api.companies.capabilities import require_capability
from api.companies.entity_type import parse_entity_type
from api.companies.http import RouteUser, require_auth
from api.companies.scoping import company_scope
from api.models.agent import CategorizeCalibrationSample
from api.onboarding import service as onboarding
from api.postgres import DBSession
from api.rate_limit.agent import agent_rate_limit_response_body, check_agent_rate_limit
from api.workspace.data_choices import is_pooling_on

router = APIRouter(tags=["agent"])


class CategorizeBody(ZodModel):
  transaction_id: Annotated[ZString, uuid()]
  company_id: Annotated[ZString, uuid()] = OMIT
  # Extracted receipt or invoice text, when the caller already has it.
  underlag: Annotated[ZString, max_len(24_000)] = OMIT
  # A document attached in the review dialog before the booking exists. It is not on the transaction row yet, so the read is
  # made with it directly and never stored: the stored read is keyed on the row's own document_id.
  document_id: Annotated[ZString, uuid()] = OMIT
  # Self-consistency samples (default 3).
  samples: Annotated[ZInt, gte(1), lte(5)] = OMIT


@router.post("/agent/categorize", summary="The assistant's booking proposal for one transaction", response_model=None)
@with_route_context("agent.categorize")
async def categorize(request: Request, ctx: RouteContext) -> Response:
  rate = await check_agent_rate_limit(ctx.session, ctx.user.id)
  if not rate.ok:
    return JSONResponse(agent_rate_limit_response_body(rate), status_code=429)
  try:
    raw = json_parse(await request.body())
  except ValueError:
    return refused("Invalid JSON", 400)
  parsed = safe_parse(CategorizeBody, raw)
  if not parsed.success:
    return refused("Ogiltig förfrågan.", 400, type="validation_error")
  body: CategorizeBody = parsed.data

  company_id = UUID(body.company_id) if body.company_id else ctx.company_id
  elsewhere = company_id != ctx.company_id
  if elsewhere and await repository.member_role(ctx.session, company_id, ctx.user.id) is None:
    return refused("Forbidden", 403)
  async with company_scope(ctx.session, ctx.user.id, company_id) if elsewhere else nullcontext():
    blocked = await onboarding.guard_sandbox(ctx.session, company_id) or await require_capability(ctx.session, company_id, "ai")
    if blocked:
      return blocked
    if not get_ai_status().configured:
      return ai_unconfigured()
    transaction = await repository.transaction_to_read(ctx.session, str(company_id), body.transaction_id)
    if transaction is None:
      return refused("Transaktionen hittades inte.", 404)
    try:
      async with ctx.session.begin_nested():
        read = await _read(ctx.session, str(company_id), transaction, body)
    except PortStub:
      raise
    except Exception as err:
      return refused(get_error_message(err), 500)
  return JSONResponse({"data": to_js_value(read)})


async def _read(session: AsyncSession, company_id: str, transaction: dict[str, Any], body: CategorizeBody) -> dict[str, Any]:
  """The stored read while it is fresh, else a new one, which is stored. A caller who brings its own underlag, a document or a
  sample count wants a new one."""
  entity_type, vat_registered = await repository.company_tax_facts(session, company_id)
  entity_type = parse_entity_type(entity_type)
  if body.underlag is None and body.samples is None and body.document_id is None:
    stored = (await assistant_read.load_reads(session, company_id, [transaction["id"]])).get(transaction["id"])
    if stored and read_is_fresh(stored, transaction):
      return stored
  made = await assistant_read.read_transaction(
    session,
    company_id,
    transaction,
    entity_type=entity_type,
    vat_registered=vat_registered,
    underlag=body.underlag,
    document_id=body.document_id,
    samples=body.samples,
  )
  if body.document_id is None:
    # Best effort: a failed store never costs the caller the answer.
    try:
      await assistant_read.store_read(session, company_id, made.read)
    except SQLAlchemyError:
      pass
  return made.read


class OutcomeBody(ZodModel):
  company_id: Annotated[ZString, uuid()] = OMIT
  confidence: Annotated[ZNumber, gte(0), lte(1)]
  proposed_account: Annotated[ZString, max_len(20)] | None = None
  booked_account: Annotated[ZString, min_len(1), max_len(20)]
  agreement: Annotated[ZNumber, gte(0), lte(1)] | None = None
  model_confidence: Literal["high", "medium", "low"] | None = None
  source: Annotated[ZString, max_len(40)] | None = None


@router.post("/agent/categorize/outcome", summary="Log whether the assistant's account was the one booked", response_model=None, status_code=204)
async def categorize_outcome(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """Telemetry only. The row that lands is anonymous: no company, no amount, no free text. The company is resolved for the
  membership, sandbox and pooling checks alone."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    raw = json_parse(await request.body())
  except ValueError:
    return refused("Invalid JSON", 400)
  parsed = safe_parse(OutcomeBody, raw)
  if not parsed.success:
    return refused("Invalid body", 400)
  body: OutcomeBody = parsed.data

  nothing = Response(status_code=204)
  company_id = await assistant_company(route_session, user.id, body.company_id)
  if company_id is None:
    return nothing
  member = await assistant_member(route_session, user.id, company_id)
  if isinstance(member, JSONResponse):
    return member
  # Sandbox bookings are seed data, and a company that opted out of pooling adds nothing to the shared corpus.
  if await onboarding.guard_sandbox(route_session, company_id) or not await is_pooling_on(route_session, company_id):
    return nothing
  sample = CategorizeCalibrationSample(
    confidence=Decimal(str(body.confidence)),
    agreement=None if body.agreement is None else Decimal(str(body.agreement)),
    model_confidence=body.model_confidence,
    source=body.source,
    proposed_account=body.proposed_account,
    booked_account=body.booked_account,
    was_correct=body.proposed_account is not None and body.proposed_account == body.booked_account,
  )
  # Best-effort: a failed telemetry insert never reaches the user.
  try:
    async with route_session.begin_nested():
      route_session.add(sample)
  except SQLAlchemyError:
    pass
  return nothing
