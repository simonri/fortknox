"""The assistant's answers (ports of src/app/api/agent/{ask,invoke}/route.ts):

POST /agent/ask     one answer over a bounded read-only tool loop, on any configured AI backend
POST /agent/invoke  one turn of the streaming chat (NDJSON), which needs the Claude backend (`assistant_available`)
"""

import asyncio
import contextvars
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response, StreamingResponse

from api.agent import repository
from api.agent.access import AssistantMember, ai_unconfigured, assistant_company, assistant_member, refused
from api.agent.ask import persist
from api.agent.ask import service as ask_service
from api.agent.ask.errors import EmptyModelAnswerError, Locale, empty_answer_message, is_ai_provider_unavailable, provider_unavailable_message
from api.agent.ask.service import AskRequest, AskResult
from api.agent.chat import run_turn
from api.agent.chat.run_turn import ChatTurn
from api.agent.intents import registry
from api.agent.intents.registry import AgentIntent, CaptureContext, PromptTemplateInput
from api.ai import get_ai_status
from api.ai.types import AiChatTurn
from api.common.dates import today_iso_stockholm
from api.common.db import DBContext, set_session_context
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_json import js_stringify, json_parse
from api.common.port_stub import PortStub
from api.common.switches.assistant_chat_switch import assistant_chat_enabled_for, assistant_chat_off_for_everyone
from api.common.zod import OMIT, ZBool, ZodModel, ZodValidationError, ZString, js_length, max_len, min_len, parse, refine, regex, safe_parse, uuid
from api.companies.capabilities import require_capability
from api.companies.http import RouteUser, require_auth
from api.companies.scoping import company_scope
from api.models.user import User
from api.onboarding import service as onboarding
from api.postgres import DBSession
from api.rate_limit.agent import agent_rate_limit_response_body, check_agent_rate_limit
from api.supplier_invoices.inbox_common import own_sessions

router = APIRouter(tags=["agent"])

_ask_log = structlog.get_logger("api.agent.ask")
_invoke_log = structlog.get_logger("api.agent.invoke")

LOCALE_COOKIE = "gnubok-locale"

# About 5k words: bounds the token cost if the rate limiter ever fails open.
MAX_USER_MESSAGE_LEN = 20_000

# The facts a first turn's prompt is given.
_FIRST_TURN_MEMORY = 30


def _chat_off(log: Any) -> JSONResponse:
  return error_response_from_code("ASSISTANT_CHAT_OFF", log)


# ── POST /agent/ask ──────────────────────────────────────────────────────────────────────────────────────────────


class AskBody(ZodModel):
  question: Annotated[ZString, min_len(1), max_len(4000)]
  context: Annotated[ZString, max_len(24_000)] = OMIT
  tier: Literal["assistant", "heavy"] = OMIT
  company_id: Annotated[ZString, uuid()] = OMIT
  # Writes the turn to the thread, so the /chat sidebar shows it. A page's one-off question omits it and stores nothing.
  persist: ZBool = OMIT
  conversation_id: Annotated[ZString, uuid()] | None = None
  # Binds a fresh thread to a page ("report:vat:2026-07") for the context chip.
  context_ref: Annotated[ZString, max_len(200)] | None = None
  # The page the question was asked from: a path, never a URL, without whitespace.
  route: Annotated[ZString, max_len(300), regex(r"^\/\S*$")] = OMIT
  locale: Literal["sv", "en"] = OMIT


def _failed_answer(err: Exception, company_id: UUID, *, persisted: bool, locale: Locale | None) -> JSONResponse:
  """The response for a failed answer. The console shows `error` verbatim, and reads a 503 as "no AI backend configured", so
  the provider's own outage is a 502."""
  if isinstance(err, EmptyModelAnswerError):
    return refused(empty_answer_message(err, locale), 502, code="empty_model_answer")
  if is_ai_provider_unavailable(err):
    status = getattr(err, "status", getattr(err, "status_code", None))
    _ask_log.warning("assistant provider unavailable", companyId=str(company_id), persist=persisted, status=status)
    return refused(provider_unavailable_message(locale), 502, code="ai_provider_unavailable")
  _ask_log.error("assistant ask failed", companyId=str(company_id), persist=persisted, exc_info=err)
  return refused(get_error_message(err), 500)


@router.post("/agent/ask", summary="Ask the assistant one question", response_model=None)
async def ask(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  # The chat switched off with no company keeping it: nothing is read or counted first.
  today = today_iso_stockholm()
  if assistant_chat_off_for_everyone(today):
    return _chat_off(_ask_log)
  rate = await check_agent_rate_limit(route_session, user.id)
  if not rate.ok:
    return JSONResponse(agent_rate_limit_response_body(rate), status_code=429)
  try:
    raw = json_parse(await request.body())
  except ValueError:
    return refused("Invalid JSON", 400)
  parsed = safe_parse(AskBody, raw)
  if not parsed.success:
    return refused("Ogiltig fråga.", 400, type="validation_error")
  body: AskBody = parsed.data

  company_id = await assistant_company(route_session, user.id, body.company_id)
  if company_id is None:
    return refused("No active company", 400)
  member = await assistant_member(route_session, user.id, company_id)
  if isinstance(member, JSONResponse):
    return member
  async with company_scope(route_session, user.id, company_id):
    if not assistant_chat_enabled_for(str(company_id), today):
      return _chat_off(_ask_log)
    blocked = await onboarding.guard_sandbox(route_session, company_id) or await require_capability(route_session, company_id, "ai")
    if blocked:
      return blocked
    if not get_ai_status().configured:
      return ai_unconfigured()
    try:
      return await (_ask_in_thread if body.persist is True else _ask_once)(route_session, user, company_id, body)
    except PortStub:
      raise
    except Exception as err:
      return _failed_answer(err, company_id, persisted=body.persist is True, locale=body.locale)


def _ask_request(session: AsyncSession, user: User, company_id: UUID, body: AskBody, conversation_id: str | None, history: list[AiChatTurn]) -> AskRequest:
  return AskRequest(
    session=session,
    company_id=company_id,
    user_id=user.id,
    question=body.question,
    page_context=body.context,
    route=body.route,
    locale=body.locale,
    tier=body.tier,
    conversation_id=conversation_id,
    history=history,
  )


async def _answer(request: AskRequest) -> AskResult:
  # In a savepoint: a statement that fails while answering leaves the request's transaction usable.
  async with request.session.begin_nested():
    return await ask_service.answer_assistant_question(request)


async def _ask_once(session: AsyncSession, user: User, company_id: UUID, body: AskBody) -> JSONResponse:
  result = await _answer(_ask_request(session, user, company_id, body, None, []))
  return JSONResponse({"data": {"answer": result.answer, "model": result.model}})


async def _ask_in_thread(session: AsyncSession, user: User, company_id: UUID, body: AskBody) -> JSONResponse:
  """The question is stored, and committed, before the model is asked: a failed answer leaves it in the thread to retry. An
  empty answer raises, so a blank reply is never stored."""
  async with own_sessions(session)() as own:
    await set_session_context(own, DBContext(user_id=user.id, company_id=company_id, actor_type="user"))
    thread = await persist.resolve_chat_conversation(own, user.id, company_id, body.conversation_id, body.question, body.context_ref)
    if thread is None:
      return refused("Konversationen hittades inte.", 404)
    # Read before the new question is written, so it is not sent twice.
    history = [] if thread.created else await persist.load_chat_history(own, thread.conversation_id)
    await persist.persist_user_turn(own, thread.conversation_id, body.question)
    await own.commit()
  result = await _answer(_ask_request(session, user, company_id, body, thread.conversation_id, history))
  await persist.persist_assistant_turn(session, thread.conversation_id, result.answer)
  return JSONResponse({"data": {"answer": result.answer, "model": result.model, "conversation_id": thread.conversation_id}})


# ── POST /agent/invoke ───────────────────────────────────────────────────────────────────────────────────────────


def _fits(args: dict[str, Any] | None) -> bool:
  return not args or js_length(js_stringify(args)) <= MAX_USER_MESSAGE_LEN


class InvokeBody(ZodModel):
  intent_id: Annotated[ZString, min_len(1), max_len(200)]
  # An existing conversation to resume; the chat's React state sends null on the first turn.
  conversation_id: Annotated[ZString, uuid()] | None = None
  company_id: Annotated[ZString, uuid()] | None = None
  # Empty on a first turn, which sends the intent's prompt template instead.
  user_message: Annotated[ZString, max_len(MAX_USER_MESSAGE_LEN)] | None = None
  # What the intent reads the page's context from ({transaction_id}), on the first turn only.
  intent_args: Annotated[dict[Annotated[ZString, max_len(120)], Any] | None, refine(_fits, "intent_args too large")] = None
  context_ref: Annotated[ZString, max_len(200)] | None = None
  # Stores the turn without showing it as the user's own (the correction after a rejected proposal).
  user_message_hidden: ZBool | None = None


def _locale_of(request: Request) -> Locale:
  """localeFromCookieHeader: the language the app renders in."""
  for part in request.headers.get("cookie", "").split(";"):
    name, found, value = part.partition("=")
    if found and name.strip() == LOCALE_COOKIE:
      return "en" if value.strip() == "en" else "sv"
  return "sv"


@router.post("/agent/invoke", summary="One streamed turn of the assistant chat", response_model=None)
async def invoke(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  rate = await check_agent_rate_limit(route_session, user.id)
  if not rate.ok:
    headers = {"Retry-After": str(rate.retry_after_sec)} if rate.retry_after_sec else None
    return JSONResponse(agent_rate_limit_response_body(rate), status_code=429, headers=headers)
  try:
    body: InvokeBody = parse(InvokeBody, json_parse(await request.body()))
  except (ValueError, ZodValidationError) as err:
    return refused(get_error_message(err), 400)
  intent = registry.get_intent(body.intent_id)
  if intent is None:
    # Also the answer for a stored conversation whose intent is retired: it still opens, and a new turn in it stops here.
    return refused(f"Unknown intent: {body.intent_id}", 400)
  today = today_iso_stockholm()
  if assistant_chat_off_for_everyone(today):
    return _chat_off(_invoke_log)

  company_id = await assistant_company(route_session, user.id, body.company_id)
  if company_id is None:
    return refused("No active company", 400)
  member = await assistant_member(route_session, user.id, company_id)
  if isinstance(member, JSONResponse):
    return member
  async with company_scope(route_session, user.id, company_id):
    blocked = await onboarding.guard_sandbox(route_session, company_id)
    if blocked:
      return blocked
    if not assistant_chat_enabled_for(str(company_id), today):
      return _chat_off(_invoke_log)
    blocked = await require_capability(route_session, company_id, "ai")
    if blocked:
      return blocked
    if not get_ai_status().assistant_available:
      return ai_unconfigured()
    return await _start_turn(route_session, user, member, intent, body, _locale_of(request))


async def _resumable(session: AsyncSession, user: User, company_id: UUID, body: InvokeBody, conversation_id: str) -> JSONResponse | None:
  """The refusal of a conversation the caller may not resume here. Someone else's, and one of another company, read as
  missing: a 403 would confirm that the id is real, and the turn runs with this company's ledger and tools."""
  conversation = await repository.own_conversation(session, conversation_id, user.id)
  if conversation is None or conversation["company_id"] != str(company_id):
    return refused("Konversationen hittades inte.", 404)
  # The intent decides the tools and the system prompt: it never changes under history the model has already been shown.
  if conversation["intent_id"] != body.intent_id:
    return refused("Konversationen hör till ett annat sammanhang.", 400)
  return None


async def _first_message(session: AsyncSession, user: User, company_id: UUID, intent: AgentIntent, body: InvokeBody) -> tuple[str, str | None]:
  """The prompt a first turn opens with, from the page the user clicked on, and the profile summary read for it."""
  captured = await intent.capture(body.intent_args or {}, CaptureContext(session=session, user_id=user.id, company_id=company_id))
  summary = await repository.profile_summary(session, company_id)
  memory = await repository.ranked_memory(session, company_id, _FIRST_TURN_MEMORY)
  return intent.prompt_template(PromptTemplateInput(captured=captured, profile_summary=summary, active_memory=memory)), summary


async def _start_turn(session: AsyncSession, user: User, member: AssistantMember, intent: AgentIntent, body: InvokeBody, locale: Locale) -> Response:
  company_id = member.company_id
  # Settled before anything is written: a request about to be refused stores nothing.
  if body.conversation_id:
    refusal = await _resumable(session, user, company_id, body, body.conversation_id)
    if refusal:
      return refusal
  company_name, first_name = await repository.turn_names(session, company_id, user.id)
  conversation_id = body.conversation_id or await persist.create_conversation(
    session, company_id=company_id, user_id=user.id, intent_id=body.intent_id, context_ref=body.context_ref, title=intent.sheet_title
  )

  message, summary, first_turn = body.user_message or "", None, not body.user_message
  if first_turn:
    try:
      async with session.begin_nested():
        message, summary = await _first_message(session, user, company_id, intent, body)
    except PortStub:
      raise
    except Exception as err:
      return refused(f"Capture failed: {get_error_message(err)}", 500)

  async def run(own: AsyncSession, emit: Callable[[dict[str, Any]], bool]) -> None:
    await run_turn.run_chat_turn(
      own,
      ChatTurn(
        user_id=user_id,
        company_id=company_id,
        company_name=company_name,
        first_name=first_name,
        intent=intent,
        conversation_id=conversation_id,
        user_message=message,
        # The prompt template is scaffolding, never a bubble of the user's.
        user_message_hidden=first_turn or body.user_message_hidden is True,
        locale=locale,
        read_only=member.role == "viewer",
        role=member.role,
        emit=emit,
        preloaded_profile_summary=summary,
        profile_summary_loaded=first_turn,
      ),
    )

  user_id = user.id
  return _stream_turn(session, user_id, company_id, conversation_id, run)


_running: set[asyncio.Task[None]] = set()
"""The turns still being written: a task nothing refers to may be collected before it is done."""


def _stream_turn(
  session: AsyncSession,
  user_id: UUID,
  company_id: UUID,
  conversation_id: str,
  run: Callable[[AsyncSession, Callable[[dict[str, Any]], bool]], Awaitable[None]],
) -> StreamingResponse:
  """The turn runs as a task and in a session of its own: a reader that leaves ends the narration, never the turn. It starts
  with the response, when the request's transaction has stored the conversation."""
  events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
  sessions = own_sessions(session)
  request_context = contextvars.copy_context()
  reading = True

  def emit(data: dict[str, Any]) -> bool:
    if reading:
      events.put_nowait(data)
    return reading

  async def turn() -> None:
    try:
      async with sessions() as own, company_scope(own, user_id, company_id):
        try:
          await run(own, emit)
          await own.commit()
        except Exception:
          await own.rollback()
          raise
    except Exception as err:
      _invoke_log.warning("assistant turn failed", conversationId=conversation_id, error=repr(err))
      emit({"kind": "error", "message": run_turn.friendly_model_error(err)})
    finally:
      events.put_nowait(None)

  async def lines() -> AsyncIterator[bytes]:
    nonlocal reading
    task = asyncio.create_task(turn(), context=request_context)
    _running.add(task)
    task.add_done_callback(_running.discard)
    try:
      # The client resumes with this id.
      yield f"{js_stringify({'kind': 'conversation', 'conversation_id': conversation_id})}\n".encode()
      while (item := await events.get()) is not None:
        yield f"{js_stringify(item)}\n".encode()
    finally:
      reading = False

  return StreamingResponse(lines(), headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
