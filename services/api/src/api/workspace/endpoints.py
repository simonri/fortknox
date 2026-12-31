"""Workspace routes:

POST /legal/accept          the acceptance prompt's two buttons (src/app/api/legal/accept/route.ts)
POST /support/ask           one question to the support assistant, answered as a stream (src/app/api/support/ask/route.ts)
POST /support/contact       the in-app support form's mail (src/app/api/support/contact/route.ts)
GET  /hem                   Hem's redirect or its shell's facts (src/app/(dashboard)/page.tsx)
GET  /hem/notices           Hem's notice line (hem-sections.tsx HemNoticesSection)
GET  /hem/checklist         Kom igång's facts (HemChecklistSection)
GET  /hem/panes             the Att göra panes (HemPanesSection)
GET  /hem/first-thing       what a new company's Hem opens on (hem-first-thing-section.tsx)
GET  /e/{sector}/{slug}     what an extension workspace's address shows (src/app/(dashboard)/e/[sector]/[slug]/page.tsx)

The GETs answer what Accounted's server components read as they rendered; the web routes draw them.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import Response

from api.agent import rollouts
from api.agent import support_inputs as assistant
from api.ai import get_ai_status
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.zod import IsoDateSchema
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZodModel, ZString, max_len, min_len, regex, trim, uuid
from api.companies.active_company import ActiveCompanyFacts, get_active_company_id
from api.companies.context import require_company_id
from api.companies.http import RouteUser, require_auth
from api.middlewares import body_limit
from api.onboarding import service as onboarding
from api.postgres import DBSession
from api.reconciliation.db import one
from api.workspace import extension_page
from api.workspace.acceptance import record_acceptances, store_analytics_consent
from api.workspace.data_choices import set_company_data_choice
from api.workspace.hem import HemService, HemView
from api.workspace.legal_documents import ACCEPTED_DOCUMENTS, ACCEPTED_VERSIONS
from api.workspace.support_ask import stream_answer
from api.workspace.support_contact import SupportRefusal, send_support_message, validated_message

router = APIRouter(tags=["workspace"])
legal_log = structlog.get_logger("api/legal/accept")

_BODY_SCHEMA = {
  "requestBody": {
    "required": True,
    "content": {
      "application/json": {"schema": {"type": "object", "properties": {"subject": {"type": "string"}, "message": {"type": "string"}}, "required": ["message"]}},
      "multipart/form-data": {
        "schema": {
          "type": "object",
          "properties": {
            "subject": {"type": "string"},
            "message": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
          },
          "required": ["message"],
        }
      },
    },
  }
}


def _refused(message: Any, status_code: int = 400) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status_code)


def _invalid_body() -> JSONResponse:
  return _refused(get_error_message("Invalid request body", status_code=400))


def _form_text(form: FormData, name: str) -> str | None:
  """FormData.get where it is text: a repeated field's first value, None when that is a file or absent."""
  value = next(iter(form.getlist(name)), None)
  return value if isinstance(value, str) else None


@router.post("/support/contact", summary="Mail a message, with any attachments, to support", response_model=None, openapi_extra=_BODY_SCHEMA)
async def support_contact(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """JSON (`subject`, `message`), or multipart/form-data with `files` too. Answers the address the reply goes to."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  await require_company_id(route_session, user.id)

  subject: Any
  message: Any
  uploads: list[UploadFile] = []
  if "multipart/form-data" in request.headers.get("content-type", ""):
    try:
      # No limit of the form's own: a long message gets its length error below.
      form = await request.form(max_part_size=body_limit(request.url.path))
    except HTTPException:
      return _invalid_body()
    subject, message = _form_text(form, "subject"), _form_text(form, "message")
    uploads = [f for f in form.getlist("files") if isinstance(f, UploadFile)]
  else:
    try:
      body = json_parse(await request.body())
    except ValueError:
      return _invalid_body()
    if body is None:
      raise TypeError("Cannot read properties of null (reading 'subject')")
    subject, message = (body.get("subject"), body.get("message")) if isinstance(body, dict) else (None, None)

  try:
    await send_support_message(user_id=str(user.id), email=user.email, raw_subject=subject, message=validated_message(message), files=uploads)
  except SupportRefusal as refusal:
    return _refused(refusal.message, refusal.status_code)
  # The address the answer goes to (the mail's Reply-To), so the dialog can say where to look for it instead of only
  # "thanks" (accounted#55).
  return JSONResponse({"data": {"sent": True, "reply_to": user.email}})


class AcceptedDocumentBody(ZodModel):
  key: Annotated[ZString, min_len(1), max_len(40)]
  version: IsoDateSchema


class AcceptSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  documents: Annotated[list[AcceptedDocumentBody], min_len(1), max_len(10)]
  # Which button: 'accept_all' (everything on) or 'accept_documents' (the toggles as set).
  method: Literal["accept_all", "accept_documents"]
  analytics_consent: ZBool
  # The company that was open; required when content_contribution is sent.
  company_id: Annotated[ZString, uuid()] = OMIT
  content_contribution: ZBool = OMIT


@router.post("/legal/accept", summary="Accept the legal documents at their current version", response_model=None)
async def accept_legal_documents(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """Records that the signed-in person accepted every document in ACCEPTED_DOCUMENTS at its current version, stores their
  analytics choice, and, when an owner or admin turned it on, the company's content contribution. A request naming an
  older version is refused with 409: the prompt was opened before the documents changed, and the person has to see the
  new ones first.

  Without a company context: a byrå consultant or a person between companies has none and must still be able to accept.
  Browser-only on purpose (session-route-parity: ui-only): an agent or API key never accepts terms or consents for a
  person."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  try:
    body = await validate_body(request, AcceptSchema)
  except ValidationFailed as failed:
    return failed.response
  contribution: bool | None = body.content_contribution

  # 'accept_all' means what it says: analytics and contribution on.
  if body.method == "accept_all" and (not body.analytics_consent or contribution is False):
    return error_response_from_code(
      "VALIDATION_ERROR",
      legal_log,
      reason="accept_all with a choice switched off",
      message_sv="Godkänn allt slår på alla val.",
      message_en="Accept all switches every choice on.",
    )

  # Every document at its current version, nothing else.
  sent = {d.key: d.version for d in body.documents}
  if unknown := [key for key in sent if key not in ACCEPTED_DOCUMENTS]:
    return error_response_from_code("VALIDATION_ERROR", legal_log, reason=f"unknown document: {', '.join(unknown)}")
  if stale := [key for key, version in ACCEPTED_VERSIONS.items() if sent.get(key) != version]:
    return error_response_from_code(
      "CONFLICT",
      legal_log,
      reason=f"stale or missing document versions: {', '.join(stale)}",
      message_sv="Villkoren har uppdaterats. Ladda om sidan och läs den nya versionen.",
      message_en="The terms have been updated. Reload the page and read the new version.",
      details={"stale": stale},
    )

  # The open company, as context for the acceptance and the one contribution can be set for.
  company_id: UUID | None = None
  can_decide_for_company = False
  if body.company_id:
    try:
      membership = await one(
        route_session,
        """SELECT cm.role FROM company_members cm JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
           WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = :u""",
        {"c": body.company_id, "u": user.id},
      )
    except Exception as err:
      return error_response(err, legal_log)
    if membership is None:
      return error_response_from_code("NOT_FOUND", legal_log, reason="not a member of company_id")
    company_id = UUID(body.company_id)
    can_decide_for_company = membership["role"] in ("owner", "admin")
  if contribution is not None and company_id is None:
    return error_response_from_code("VALIDATION_ERROR", legal_log, reason="content_contribution needs company_id")
  if contribution is True and not can_decide_for_company:
    return error_response_from_code(
      "FORBIDDEN",
      legal_log,
      reason="content_contribution by a non-admin",
      message_sv="Bara ägare och administratörer kan ändra företagets datadelning.",
      message_en="Only owners and admins can change the company's data sharing.",
    )

  decided = contribution if company_id is not None and can_decide_for_company else None
  try:
    await record_acceptances(route_session, user_id=user.id, company_id=company_id, method=body.method, documents=ACCEPTED_VERSIONS)
    await store_analytics_consent(route_session, user.id, body.analytics_consent)
    if company_id is not None and decided is not None:
      result = await set_company_data_choice(
        route_session, company_id=company_id, choice="contribution", enabled=decided, decided_by=user.id, actor_type="user"
      )
      if not result.ok:
        return error_response_from_code("FORBIDDEN", legal_log, reason=result.code)
  except Exception as err:
    return error_response(err, legal_log)
  return JSONResponse({"data": {"accepted": list(ACCEPTED_DOCUMENTS), "analytics_consent": body.analytics_consent, "content_contribution": decided}})


class SupportQuestionBody(ZodModel):
  question: Annotated[ZString, trim(), min_len(1), max_len(4000)]
  # The conversation an earlier answer started; omitted or null starts one.
  conversation_id: Annotated[ZString, uuid()] | None = None
  # The page the user asked from. A path, never a URL.
  route: Annotated[ZString, max_len(300), regex(r"^\/\S*$")] = OMIT
  # The UI locale: the answer's language and the labels it quotes.
  locale: Literal["sv", "en"] = OMIT


@router.post("/support/ask", summary="Ask the support assistant; the answer is streamed as NDJSON", response_model=None)
@with_route_context("support.ask")
async def ask_support(request: Request, ctx: RouteContext) -> Response:
  """Who may ask: any member of a company the assistant is switched on for (SUPPORT_ASSISTANT_COMPANY_IDS), on every plan:
  this is support, not the paid chat. The invoicing-only role is refused by the route wrapper (the assistant reads the
  whole company), the sandbox by guard_sandbox, and a company that switched AI off by the AI layer itself.

  What it can do: read. The assistant gets the company's menu, the texts on its pages and the read-only ledger tools; no
  write or staging tool exists on this route."""
  session, company_id, user = ctx.session, ctx.company_id, ctx.user
  if not rollouts.is_support_assistant_enabled(str(company_id)):
    return error_response_from_code("SUPPORT_ASSISTANT_OFF", ctx.log)
  try:
    body = await validate_body(request, SupportQuestionBody, log=ctx.log, operation="support.ask")
  except ValidationFailed as failed:
    return failed.response
  if blocked := await onboarding.guard_sandbox(session, company_id):
    return cast(Response, blocked)
  if not get_ai_status().configured:
    return error_response_from_code("SUPPORT_ASSISTANT_UNCONFIGURED", ctx.log)

  # After the checks that cost nothing, so a refused request does not count against the limit, and before anything is
  # written or sent to the model.
  rate = await assistant.check_support_rate_limit(session, user.id)
  if not rate.ok:
    day = assistant.SUPPORT_DAY_LIMIT_MESSAGE if rate.scope == "day" else None
    return error_response_from_code("SUPPORT_ASSISTANT_RATE_LIMITED", ctx.log, message_sv=day["sv"] if day else None, message_en=day["en"] if day else None)

  # The thread first: a bad conversation id is answered before a model call, and the question is stored before the answer
  # is asked for, so a failed answer still leaves the question in the thread.
  conversation = await assistant.resolve_support_conversation(session, user.id, company_id, body.conversation_id, body.question, body.route)
  if conversation is None:
    return error_response_from_code("SUPPORT_ASSISTANT_CONVERSATION_NOT_FOUND", ctx.log)
  history = [] if conversation.created else await assistant.load_chat_history(session, conversation.conversation_id)
  await assistant.persist_user_turn(session, conversation.conversation_id, body.question)
  return stream_answer(ctx, conversation_id=conversation.conversation_id, question=body.question, route=body.route, locale=body.locale, history=history)


def _hem(ctx: RouteContext) -> HemService:
  return HemService(ctx.session, ctx.company_id, ctx.user.id, datetime.now(UTC))


def _data(data: Any) -> JSONResponse:
  return JSONResponse({"data": jsonable_encoder(data)})


@router.get("/hem", summary="Where Hem sends the request, or what its shell shows", response_model=None)
@with_route_context("hem.page")
async def get_hem(ctx: RouteContext, company_picked: bool = False) -> Response:
  """`company_picked`: the user chose this company this session (the web app's `gnubok-company-picked` cookie)."""
  return _data(await _hem(ctx).page(company_picked=company_picked))


@router.get("/hem/notices", summary="Hem's notice line", response_model=None)
@with_route_context("hem.notices")
async def get_hem_notices(ctx: RouteContext) -> Response:
  return _data(await _hem(ctx).notices())


@router.get("/hem/checklist", summary="What the getting-started checklist reads", response_model=None)
@with_route_context("hem.checklist")
async def get_hem_checklist(ctx: RouteContext) -> Response:
  return _data(await _hem(ctx).checklist())


@router.get("/hem/panes", summary="The Att göra panes of Hem", response_model=None)
@with_route_context("hem.panes")
async def get_hem_panes(ctx: RouteContext, view: HemView = "hem", setup_open: bool = False, skatteverket_connected: bool = False) -> Response:
  """`setup_open` and `skatteverket_connected` are GET /hem's answers."""
  return _data(await _hem(ctx).panes(view=view, setup_open=setup_open, skatteverket_connected=skatteverket_connected))


@router.get("/hem/first-thing", summary="What a new company's Hem opens on instead of its panes", response_model=None)
@with_route_context("hem.first_thing")
async def get_hem_first_thing(ctx: RouteContext, ai_client_connected: bool = False) -> Response:
  """`ai_client_connected`: GET /hem's `aiConnection` names a client."""
  return _data(await _hem(ctx).first_thing(ai_client_connected=ai_client_connected))


@router.get("/e/{sector}/{slug}", summary="What an extension workspace's address shows", response_model=None)
async def get_extension_page(request: Request, route_session: DBSession, route_user: RouteUser, sector: str, slug: str) -> Response:
  """The page's own query is passed on as it stands: the inbox workspace's redirect keeps what the Inkorg reads. A user
  without a company gets an answer too, as Accounted's page gave one."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  facts = ActiveCompanyFacts()
  company_id = await get_active_company_id(route_session, user.id, facts)
  query = {name: request.query_params.getlist(name) for name in request.query_params}
  return _data(await extension_page.extension_page(route_session, company_id=company_id, role=facts.role, sector=sector, slug=slug, query=query))
