# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""What an agent gets, shown to the company's people (ports of src/app/api/wiki/{context,picture,records}/**). Read-only and derived per request.

GET /wiki/context              what an agent receives when it opens the company, from the briefing tool itself, described part by part, plus the
                               raw text the agent reads
GET /wiki/records/{kind}/{id}  one record page: the record as gnubok_get_record answers it, plus the raw answer
GET /wiki/picture              what is connected, the company (counts, memory, knowledge, checks) and the agents with what they did today. Each
                               part is best effort: one that could not be read is unknown in the answer
GET /wiki/picture/activity     what changes while the picture is open: per connection the tool calls made today and the time of the last one. The
                               log holds which tool was called and by whom, never what was read
GET /wiki/picture/agent        what one card of the picture (`card`) did: the questions its connections asked and the proposals they prepared. 404
                               for a card the person cannot list

The picture is 404 for a company outside AGENT_PICTURE_COMPANY_IDS.
"""

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Final

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent.context import agent_picture, agent_work, wiki_load
from api.agent.context.agent_cards import AGENT_CARD_ID_RE
from api.agent.context.agent_picture import AgentPicturePorts, PictureSkatteverket, PictureWaiting
from api.agent.context.wiki_record import is_record_id, is_wiki_record_kind
from api.agent.questions.person_answers import count_open_questions
from api.agent.router import router
from api.agent.worklist.categories import count_pending_operations
from api.common.errors import error_response_from_code
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.switches.agent_picture_switch import is_agent_picture_enabled
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import ZodModel, ZString, regex
from api.sie.period_read import with_sie_external_report
from api.skatteverket.service import read_skatteverket_connection
from api.skatteverket.skattekonto_ocr import read_reported_skattekonto_saldo
from api.webshop_orders.pos_connect_client import is_pos_connect_configured


class AgentCardQuery(ZodModel):
  # The id of one card of the picture's agents column: a kind, or `key:` or `account:` and an id.
  card: Annotated[ZString, regex(AGENT_CARD_ID_RE)]


_NO_RECORD: Final[dict[str, tuple[str, str, str]]] = {
  "not_found": ("NOT_FOUND", "Posten finns inte i det här företaget.", "The record does not exist in this company."),
  "not_enabled": (
    "ARKIV_NOT_ENABLED",
    "Den här typen av post visas när företagshjärnan är påslagen för företaget.",
    "This kind of record shows once the company brain is switched on for the company.",
  ),
  "unavailable": (
    "AGENT_CONTEXT_UNAVAILABLE",
    "Agentkopplingen finns inte i den här installationen.",
    "The agent connection is not part of this installation.",
  ),
}


def _error(code: str, message: str, message_en: str, status: int = 404) -> JSONResponse:
  return JSONResponse({"error": {"code": code, "message": message, "message_en": message_en}}, status_code=status)


def _not_found(ctx: RouteContext) -> Response:
  return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)


@router.get("/wiki/context", summary="What an agent receives when it opens the company", response_model=None)
@with_route_context("wiki.context.get")
async def read_wiki_context(ctx: RouteContext) -> Response:
  context = await wiki_load.load_agent_context(ctx.session, ctx.company_id, ctx.user.id)
  if context is None:
    return _error(*_NO_RECORD["unavailable"])
  return JSONResponse({"data": {"window": to_js_value(context.window), "text": context.text, "scopes": context.scopes}})


@router.get("/wiki/records/{kind}/{id}", summary="One record as an agent reads it", response_model=None)
@with_route_context("wiki.record.get")
async def read_wiki_record(ctx: RouteContext, kind: str, id: str) -> Response:
  if not is_wiki_record_kind(kind) or not is_record_id(id):
    return _error("VALIDATION_ERROR", "Okänd post. Adressen ska vara /wiki/<typ>/<id>.", "Unknown record. The address is /wiki/<kind>/<id>.", status=400)
  found = await wiki_load.load_wiki_record(ctx.session, ctx.company_id, ctx.user.id, kind, id)
  if isinstance(found, str):
    return _error(*_NO_RECORD[found])
  return JSONResponse({"data": {"record": to_js_value(found.record), "text": found.text}})


def _picture_ports(ctx: RouteContext) -> AgentPicturePorts:
  """The readers that belong to other modules."""
  session, company_id = ctx.session, ctx.company_id

  # The checks run behind the SIE import lease, like every other door to the unexplained queue.
  async def ledger_read[T](read: Callable[[], Awaitable[T]], /) -> T:
    return await with_sie_external_report(session, company_id, "unexplained.list", read)

  async def skatteverket() -> PictureSkatteverket:
    state = await read_skatteverket_connection(session, company_id)
    saldo = await read_reported_skattekonto_saldo(session, company_id)
    # The saldo snapshot outlives a disconnect: its time counts only while connected.
    return {"state": state, "last_sync_at": saldo["fetched_at"] if saldo and state == "connected" else None}

  # Counted by the counters Hem and the menu read, so the picture says the same numbers.
  async def waiting() -> PictureWaiting:
    questions = await count_open_questions(session, company_id)
    return {"questions": questions, "proposals": await count_pending_operations(session, company_id)}

  return AgentPicturePorts(ledger_read, skatteverket, waiting, lambda: is_pos_connect_configured())


@router.get("/wiki/picture", summary="The picture of what a connected agent gets", response_model=None)
@with_route_context("wiki.picture.get")
async def read_agent_picture(ctx: RouteContext) -> Response:
  if not is_agent_picture_enabled(str(ctx.company_id)):
    return _not_found(ctx)
  picture = await agent_picture.load_agent_picture(ctx.session, ctx.company_id, ctx.user.id, _picture_ports(ctx))
  return JSONResponse({"data": to_js_value(picture)})


@router.get("/wiki/picture/activity", summary="What the company's agents did today", response_model=None)
@with_route_context("wiki.picture.activity")
async def read_agent_activity(ctx: RouteContext) -> Response:
  if not is_agent_picture_enabled(str(ctx.company_id)):
    return _not_found(ctx)
  return JSONResponse({"data": to_js_value(asdict(await agent_picture.load_agent_activity(ctx.session, ctx.company_id)))})


@router.get("/wiki/picture/agent", summary="What one card of the picture did", response_model=None)
@with_route_context("wiki.picture.agent")
async def read_agent_card(request: Request, ctx: RouteContext) -> Response:
  if not is_agent_picture_enabled(str(ctx.company_id)):
    return _not_found(ctx)
  try:
    query = validate_query(request.query_params, AgentCardQuery)
  except ValidationFailed as failed:
    return failed.response
  work = await agent_work.load_agent_card_work(ctx.session, ctx.company_id, ctx.user.id, query.card)
  return JSONResponse({"data": to_js_value(work)}) if work is not None else _not_found(ctx)
