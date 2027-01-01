# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""What the assistant remembers about a company (ports of src/app/api/agent/memory/**), behind /settings/assistant?view=memory:

GET   /agent/memory       the entries, pinned first, then the most relevant and the latest:
                          ?include_dismissed=true  also the rows a person hid
                          ?given=true              leaves out every row a later fact replaced, by the rule the agent briefing
                                                   reads its facts with (api.agent.context.remembered_facts)
                          ?kind, ?limit (1-200, default 200)
POST  /agent/memory       save an entry
PATCH /agent/memory/{id}  edit its text, pin it, hide it or show it again
"""

from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response

from api.agent import repository
from api.agent.questions.fact_questions import answered_questions_of_facts
from api.auth.service import read_only_response
from api.common.invariants.uuid import is_uuid
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, uuid, zod_refine
from api.companies.attribution import creator_of, resolve_creators

router = APIRouter(tags=["agent"])


class MemoryQuery(ZodModel):
  include_dismissed: Literal["true", "false"] = OMIT
  given: Literal["true", "false"] = OMIT
  kind: Literal["fact", "preference", "pattern", "correction"] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(200)] = 200


class MemoryBody(ZodModel):
  company_id: Annotated[ZString, uuid()] = OMIT
  content: Annotated[ZString, min_len(2), max_len(2000)]
  kind: Literal["fact", "preference", "pattern", "correction"] = "fact"
  source: Literal["composer", "user_taught", "agent_learned", "derived"] = "user_taught"
  source_ref: Annotated[ZString, max_len(200)] = OMIT
  # 1.0 keeps user-taught entries above composer-derived ones (0.5) by default.
  relevance_score: Annotated[ZNumber, gte(0), lte(1)] = 1.0


class MemoryPatch(ZodModel):
  content: Annotated[ZString, min_len(2), max_len(2000)] = OMIT
  is_pinned: ZBool = OMIT
  is_active: ZBool = OMIT

  @zod_refine
  def _something_to_update(self) -> None:
    ctx = RefineCtx()
    if self.content is None and self.is_pinned is None and self.is_active is None:
      ctx.add("Nothing to update")
    ctx.done()


def _not_found() -> JSONResponse:
  return JSONResponse({"error": {"code": "MEMORY_NOT_FOUND", "message": "Minnet hittades inte.", "message_en": "Memory not found."}}, status_code=404)


async def _with_creators(ctx: RouteContext, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Who saved each row as `created_by` ({name, deleted}, null when the row records no one): the name, never the e-mail."""
  creators = await resolve_creators(ctx.session, [row["created_by_user_id"] for row in rows])

  def named(row: dict[str, Any]) -> dict[str, Any]:
    creator = creator_of(creators, row["created_by_user_id"])
    return {**row, "created_by": {"name": creator.name, "deleted": creator.deleted} if creator else None}

  return [named(row) for row in rows]


@router.get("/agent/memory", summary="What the assistant remembers about the company", response_model=None)
@with_route_context("agent.memory.list")
async def list_memory(request: Request, ctx: RouteContext) -> Response:
  """A row that answered a question carries `answered_question` ({question, answer as the person gave it}); null on others."""
  try:
    query = validate_query(request.query_params, MemoryQuery, log=ctx.log, operation="agent.memory.list")
  except ValidationFailed as failed:
    return failed.response
  rows = await repository.list_memory(
    ctx.session,
    ctx.company_id,
    include_dismissed=query.include_dismissed == "true",
    given=query.given == "true",
    kind=query.kind,
    limit=query.limit,
  )
  named = await _with_creators(ctx, rows)
  answered = await answered_questions_of_facts(ctx.session, str(ctx.company_id), [row["id"] for row in rows])
  return JSONResponse({"data": to_js_value([{**row, "answered_question": answered.get(row["id"])} for row in named])})


@router.post("/agent/memory", summary="Save something for the assistant to remember", response_model=None)
@with_route_context("agent.memory.create", require_write=True)
async def create_memory(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, MemoryBody, log=ctx.log, operation="agent.memory.create")
  except ValidationFailed as failed:
    return failed.response
  company_id = body.company_id or str(ctx.company_id)
  # require_write checked the active company's role; the body may name another company the caller writes in.
  if await repository.member_role(ctx.session, company_id, ctx.user.id) in (None, "viewer"):
    return read_only_response(ctx.log, ctx.request_id)
  row = await repository.insert_memory(
    ctx.session,
    {
      "company_id": company_id,
      "kind": body.kind,
      "content": body.content,
      "source": body.source,
      "source_ref": body.source_ref,
      "relevance_score": Decimal(str(body.relevance_score)),
      "created_by_user_id": ctx.user.id,
    },
  )
  return JSONResponse({"data": to_js_value((await _with_creators(ctx, [row]))[0])})


@router.patch("/agent/memory/{id}", summary="Edit, pin or hide something the assistant remembers", response_model=None)
@with_route_context("agent.memory.update", require_write=True)
async def update_memory(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, MemoryPatch, log=ctx.log, operation="agent.memory.update")
  except ValidationFailed as failed:
    return failed.response
  company_id = await repository.memory_company(ctx.session, id) if is_uuid(id) else None
  if company_id is None or await repository.member_role(ctx.session, company_id, ctx.user.id) is None:
    return _not_found()
  row = await repository.update_memory(ctx.session, id, company_id, content=body.content, is_pinned=body.is_pinned, is_active=body.is_active)
  return JSONResponse({"data": to_js_value(row)}) if row else _not_found()
