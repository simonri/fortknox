"""The answer stream of POST /support/ask (port of src/app/api/support/ask/route.ts and the server half of
src/lib/support/assistant-stream.ts): one JSON object per line (NDJSON), read by apps/web/src/lib/support/assistant-stream.ts.

- {type: 'start', conversation_id}: the conversation the question was stored in;
- {type: 'text', delta}: answer text as it is written;
- {type: 'tools', names}: the assistant is reading something, and text received since the last `tools` or `start` was a
  remark before it, not the answer;
- {type: 'done', answer, handoff}: the whole answer, and whether the assistant itself said a person should take over;
- {type: 'error', message, code}: the last line of a failed answer, in the user's language.

A refusal before the answer starts is an ordinary JSON error response with its status, never a stream.
"""

import asyncio
import contextvars
from collections.abc import AsyncIterator, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from api.agent import support_inputs as assistant
from api.agent.support_inputs import SupportAskRequest, SupportAskResult, SupportLocale
from api.ai import is_ai_switched_off_error
from api.ai.types import AiChatTurn, AiProgressEvent, AiTextProgress
from api.common.db import DBContext, current_db_context, set_session_context
from api.common.error_messages import get_error_message
from api.common.js_json import js_stringify
from api.common.route_context import RouteContext
from api.common.structured_errors import get_error_entry
from api.events.bus import event_bus
from api.events.types import AgentFeedback, event
from api.supplier_invoices.inbox_common import own_sessions

_AI_SWITCHED_OFF = "SUPPORT_ASSISTANT_AI_SWITCHED_OFF"

_running: set[asyncio.Task[None]] = set()
"""The answers still being written: a task nothing refers to may be collected before it is done."""


def encode_support_event(data: dict[str, Any]) -> bytes:
  return f"{js_stringify(data)}\n".encode()


def _progress(progress: AiProgressEvent) -> dict[str, Any]:
  if isinstance(progress, AiTextProgress):
    return {"type": "text", "delta": progress.delta}
  return {"type": "tools", "names": list(progress.names)}


def _failure(err: Exception, locale: SupportLocale | None) -> dict[str, str]:
  """What the user is told when the answer failed after the stream began."""
  if isinstance(err, assistant.EmptyModelAnswerError):
    return {"message": assistant.empty_answer_message(err, locale), "code": "empty_model_answer"}
  if assistant.is_ai_provider_unavailable(err):
    return {"message": assistant.provider_unavailable_message(locale), "code": "ai_provider_unavailable"}
  return {"message": get_error_message(err), "code": "support_answer_failed"}


def _error_event(ctx: RouteContext, err: Exception, locale: SupportLocale | None) -> dict[str, Any]:
  if is_ai_switched_off_error(err):
    entry = get_error_entry(_AI_SWITCHED_OFF)
    message = (entry.message_en if locale == "en" else entry.message_sv) if entry else get_error_message(err)
    return {"type": "error", "code": _AI_SWITCHED_OFF, "message": message}
  failed = _failure(err, locale)
  if failed["code"] == "ai_provider_unavailable":
    ctx.log.warning("support assistant provider unavailable", companyId=str(ctx.company_id))
  elif failed["code"] == "support_answer_failed":
    ctx.log.error("support answer failed", companyId=str(ctx.company_id), error=repr(err))
  return {"type": "error", **failed}


async def _record_handoff(ctx: RouteContext, session: AsyncSession, conversation_id: str, reason: str, route: str | None) -> None:
  """The record of what the assistant could not help with, where the product team already reads feedback (event_log,
  agent.feedback). No words of the user's or the model's: the reason, the page as its route pattern, and the
  conversation to read them in."""
  index = assistant.load_page_text_index()
  if route:
    page = (assistant.match_route(index, route) if index else None) or "en sida utanför menyn"
  else:
    page = "okänd sida"
  payload = AgentFeedback(
    context=f"Supportassistenten hänvisade till en människa ({reason}) från {page}.",
    sentiment="neutral",
    suggestion=None,
    tool_name=None,
    skill_slug=None,
    session_id=conversation_id,
    actor_type="user",
    actor_id=str(ctx.user.id),
    actor_label=None,
    user_id=str(ctx.user.id),
    company_id=str(ctx.company_id),
  )
  await event_bus.emit(event(payload), session=session)


async def _answer_and_store(ctx: RouteContext, request: SupportAskRequest, conversation_id: str) -> SupportAskResult:
  session = request.session
  try:
    result = await assistant.answer_support_question(request)
    await assistant.persist_assistant_turn(session, conversation_id, result.answer)
    # Stored before the hand-off is recorded, as Accounted's own write was.
    await session.commit()
    if result.handoff:
      await _record_handoff(ctx, session, conversation_id, result.handoff.reason, request.route)
      await session.commit()
  except Exception:
    await session.rollback()
    raise
  return result


def stream_answer(
  ctx: RouteContext, *, conversation_id: str, question: str, route: str | None, locale: SupportLocale | None, history: Sequence[AiChatTurn]
) -> StreamingResponse:
  """The answer runs as a task of its own in a session of its own: a reader that leaves (the dialog was closed) ends the
  narration, never the answer, which is still finished and stored. The task starts with the response, not before it: the
  request's transaction holds the conversation until then."""
  events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
  sessions = own_sessions(ctx.session)
  db_context = current_db_context(ctx.session) or DBContext(user_id=ctx.user.id, company_id=ctx.company_id, actor_type="user")
  # The request's trace and actor, which are gone from the context the response is sent in.
  request_context = contextvars.copy_context()

  async def run() -> None:
    try:
      async with sessions() as session:
        await set_session_context(session, db_context)
        request = SupportAskRequest(
          session=session,
          company_id=ctx.company_id,
          user_id=ctx.user.id,
          conversation_id=conversation_id,
          question=question,
          route=route,
          locale=locale,
          history=history,
          on_progress=lambda progress: events.put_nowait(_progress(progress)),
        )
        result = await _answer_and_store(ctx, request, conversation_id)
      handoff = {"reason": result.handoff.reason, "summary": result.handoff.summary} if result.handoff else None
      events.put_nowait({"type": "done", "answer": result.answer, "handoff": handoff})
    except Exception as err:
      events.put_nowait(_error_event(ctx, err, locale))
    finally:
      events.put_nowait(None)

  async def lines() -> AsyncIterator[bytes]:
    task = asyncio.create_task(run(), context=request_context)
    _running.add(task)
    task.add_done_callback(_running.discard)
    yield encode_support_event({"type": "start", "conversation_id": conversation_id})
    while (item := await events.get()) is not None:
      yield encode_support_event(item)

  return StreamingResponse(lines(), headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
