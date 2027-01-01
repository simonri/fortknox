# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The assistant's conversations (ports of src/app/api/agent/conversations/** and agent/feedback):

GET   /agent/conversations                      the /chat list: ?archived, ?pinned, ?intent, ?q, ?limit (1-200, default 50)
GET   /agent/conversations/{id}                 one conversation, its messages and its proposals still waiting for an answer
PATCH /agent/conversations/{id}                 pin, archive or rename; archiving rejects the proposals left unanswered
POST  /agent/conversations/{id}/reject-pending  reject the proposals left unanswered
POST  /agent/feedback                           a thumbs-up or thumbs-down on one answer

Conversations are the person's own within a company: one member never sees another's.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse, Response

from api.agent import repository
from api.agent.pending.reject_conversation import reject_pending_for_conversation
from api.common.invariants.uuid import is_uuid
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZBool, ZCoerceInt, ZInt, ZodModel, ZString, gte, js_trim, lte, max_len, min_len, uuid
from api.events.bus import event_bus
from api.events.types import AgentFeedback, event

router = APIRouter(tags=["agent"])


class ListQuery(ZodModel):
  archived: Literal["true", "false"] = "false"
  pinned: Literal["true", "false"] = OMIT
  intent: Annotated[ZString, min_len(1)] = OMIT
  q: ZString = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(200)] = 50


class ConversationPatch(ZodModel):
  pinned: ZBool | None = None
  archived: ZBool | None = None
  title: Annotated[ZString, min_len(1), max_len(200)] | None = None


class FeedbackBody(ZodModel):
  conversation_id: Annotated[ZString, uuid()]
  sentiment: Literal["positive", "negative"]
  # Which answer, so a vote can be traced to the turn it was about.
  message_index: Annotated[ZInt, gte(0)] = OMIT


def _not_found() -> JSONResponse:
  return JSONResponse(
    {"error": {"code": "CONVERSATION_NOT_FOUND", "message": "Konversationen hittades inte.", "message_en": "Conversation not found."}}, status_code=404
  )


async def _own_conversation(ctx: RouteContext, id: str) -> dict[str, Any] | None:
  """The caller's own conversation in any company they are still a member of."""
  if not is_uuid(id):
    return None
  conversation = await repository.own_conversation(ctx.session, id, ctx.user.id)
  if conversation is None or await repository.member_role(ctx.session, conversation["company_id"], ctx.user.id) is None:
    return None
  return conversation


@router.get("/agent/conversations", summary="List the caller's assistant conversations", response_model=None)
@with_route_context("agent.conversations.list")
async def list_conversations(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, ListQuery, log=ctx.log, operation="agent.conversations.list")
  except ValidationFailed as failed:
    return failed.response
  conversations = await repository.list_conversations(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    archived=query.archived == "true",
    pinned_only=query.pinned == "true",
    intent_id=query.intent,
    search=js_trim(query.q or ""),
    limit=query.limit,
  )
  return JSONResponse({"data": to_js_value(conversations)})


@router.get("/agent/conversations/{id}", summary="One assistant conversation with its messages", response_model=None)
@with_route_context("agent.conversations.get")
async def get_conversation(ctx: RouteContext, id: str) -> Response:
  conversation = await _own_conversation(ctx, id)
  if conversation is None:
    return _not_found()
  messages = await repository.conversation_messages(ctx.session, id)
  # Approval cards ride on the streamed `staged_operation` events, which are not persisted: a resumed thread gets its open
  # proposals from here, or nothing in the conversation would point at them.
  staged = await repository.staged_operations(ctx.session, conversation["company_id"], id)
  return JSONResponse({"data": to_js_value({"conversation": conversation, "messages": messages, "staged_operations": staged})})


@router.patch("/agent/conversations/{id}", summary="Pin, archive or rename an assistant conversation", response_model=None)
@with_route_context("agent.conversations.update")
async def update_conversation(request: Request, ctx: RouteContext, id: str) -> Response:
  try:
    body = await validate_body(request, ConversationPatch, log=ctx.log, operation="agent.conversations.update")
  except ValidationFailed as failed:
    return failed.response
  if body.pinned is None and body.archived is None and body.title is None:
    return JSONResponse({"error": {"code": "NOTHING_TO_UPDATE", "message": "Inget att uppdatera.", "message_en": "Nothing to update."}}, status_code=400)
  if await _own_conversation(ctx, id) is None:
    return _not_found()
  updated = await repository.update_conversation(ctx.session, id, ctx.user.id, pinned=body.pinned, archived=body.archived, title=body.title)
  if updated is None:
    return _not_found()
  company_id = updated.pop("company_id")
  # Archiving says "I'm done with it": the proposals the assistant staged here and nobody acted on must not linger in
  # Granskning. Best-effort: a failure here does not fail the archive.
  if body.archived is True:
    try:
      async with ctx.session.begin_nested():
        await reject_pending_for_conversation(ctx.session, UUID(company_id), id)
    except SQLAlchemyError:
      pass
  return JSONResponse({"data": to_js_value(updated)})


@router.post("/agent/conversations/{id}/reject-pending", summary="Reject the proposals a conversation left unanswered", response_model=None)
@with_route_context("agent.conversations.reject_pending")
async def reject_pending(ctx: RouteContext, id: str) -> Response:
  conversation = await _own_conversation(ctx, id)
  if conversation is None:
    return _not_found()
  cleared = await reject_pending_for_conversation(ctx.session, UUID(conversation["company_id"]), id)
  return JSONResponse({"data": {"cleared": cleared}})


@router.post("/agent/feedback", summary="Vote on one assistant answer", response_model=None)
@with_route_context("agent.feedback.create", require_write=True)
async def create_feedback(request: Request, ctx: RouteContext) -> Response:
  """Emits the same agent.feedback event as the gnubok_feedback MCP tool, so votes land where feedback is already read."""
  try:
    body = await validate_body(request, FeedbackBody, log=ctx.log, operation="agent.feedback.create")
  except ValidationFailed as failed:
    return failed.response
  conversation = await repository.own_conversation(ctx.session, body.conversation_id, ctx.user.id)
  if conversation is None or conversation["company_id"] != str(ctx.company_id):
    return _not_found()
  # Deliberately no free text: a comment would put whatever the user typed (names, personnummer, client details) in
  # event_log. The vote carries the intent and which answer it was about.
  answer = "" if body.message_index is None else f" (svar #{body.message_index})"
  payload = AgentFeedback(
    context=f"Chattbetyg på svar i {conversation['intent_id']}.{answer}",
    sentiment=body.sentiment,
    suggestion=None,
    tool_name=None,
    skill_slug=None,
    session_id=conversation["id"],
    actor_type="user",
    actor_id=str(ctx.user.id),
    actor_label=None,
    user_id=str(ctx.user.id),
    company_id=str(ctx.company_id),
  )
  await event_bus.emit(event(payload), session=ctx.session)
  return JSONResponse({"data": {"recorded": True}})
