"""The WhatsApp receipt channel (port of src/extensions/general/whatsapp-inbox/index.ts).

Receipts sent to the shared WhatsApp number land in the document inbox (Underlag). Phone numbers bind to users through one-time codes.

The webhook verifies the Meta signature over the raw body, parses, persists the inbound rows and answers 200, and defers media and
answers to the worker. Content that is refused or rate limited is acked too: a retryable status would only buy a redelivery of
something already dropped. The message handling is api.whatsapp.webhook, the question list in the chat api.whatsapp.list_question.

What an event of the question list makes the chat say runs on the worker once the event's transaction has committed: the message reads the
question as it was written, and no transaction of the emitter waits on Meta."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.context import DBContext, set_session_context
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.own_session import own_session
from api.common.switches.company_questions_switch import is_company_questions_enabled
from api.common.zod import ZodModel, ZodValidationError, ZString, parse, uuid
from api.events.types import CompanyQuestionAnswered, CompanyQuestionClosed, CompanyQuestionFiled, CompanyQuestionPrepared
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext, ExtensionEventHandler
from api.mailer.community_templates import encode_uri_component
from api.settings import settings
from api.supplier_invoices.inbox_common import BodyError, read_json, respond, unauthorized
from api.whatsapp import graph_api, list_question, process_inbound, repository, webhook
from api.whatsapp.last_event import summarize_inbound_event
from api.whatsapp.linking import LinkCodeRateLimitError, mint_link_code
from api.whatsapp.list_question import LIST_QUESTION_FILED, LIST_QUESTION_PREPARED, LIST_QUESTION_SETTLED
from api.whatsapp.phone_crypto import normalize_phone
from api.whatsapp.webhook_parse import parse_webhook_envelope
from api.whatsapp.webhook_verify import verify_challenge_token, verify_meta_signature
from api.worker import enqueue_job

log = create_logger("whatsapp-inbox")


def _error(message: str, status: int) -> Response:
  return respond({"error": message}, status)


# ── Meta webhook ──────────────────────────────────────────────────────────────────────────────────────────────────


async def webhook_handshake(request: Request, _ctx: ExtensionContext | None) -> Response:
  """GET /webhook: the one-time subscription handshake."""
  expected = settings.WHATSAPP_VERIFY_TOKEN
  if not expected:
    return _error("Webhook not configured", 503)

  def param(name: str) -> str | None:
    return next(iter(request.query_params.getlist(name)), None)

  challenge = param("hub.challenge")
  if param("hub.mode") == "subscribe" and verify_challenge_token(param("hub.verify_token"), expected) and challenge is not None:
    return Response(challenge, headers={"Content-Type": "text/plain"})
  return _error("Verification failed", 403)


async def webhook_events(request: Request, _ctx: ExtensionContext | None) -> Response:
  """POST /webhook: inbound messages and delivery statuses. Accounted wrote with the service role: the request's session acts as the
  system."""
  app_secret = settings.WHATSAPP_APP_SECRET
  if not app_secret:
    log.error("WHATSAPP_APP_SECRET not configured", None)
    return _error("Webhook not configured", 503)

  # The signature is over the raw body, before any parsing.
  raw_body = await request.body()
  if not verify_meta_signature(raw_body, request.headers.get("x-hub-signature-256"), app_secret):
    return _error("Invalid signature", 401)
  try:
    body = json_parse(raw_body)
  except (ValueError, RecursionError):
    # Signed but unparseable: acked, so Meta does not redeliver garbage.
    return respond({"data": {"ignored": "unparseable"}})

  parsed = parse_webhook_envelope(body)
  session: AsyncSession = request.state.async_session
  await set_session_context(session, DBContext(actor_type="system", actor_label="whatsapp-webhook"))

  # Outbound delivery lifecycle (sent, delivered, read). Meta's error on a 'failed' status is the only record of why a reply never
  # reached the sender.
  for status in parsed.statuses:
    await repository.set_delivery_status(session, status.wamid, status.status, status.error_detail if status.status == "failed" else None)

  deferred: list[UUID] = []
  for message in parsed.messages:
    try:
      await webhook.handle_message(session, message, deferred)
    except Exception as err:
      # One bad message must not take down the batch or trigger a redelivery of the messages already handled.
      log.error("WhatsApp message handling failed", err, {"wamid": message.wamid})  # noqa: TRY400 (the TS log line)

  process_inbound.kick_inbound_processing(deferred)
  return respond({"data": {"received": len(parsed.messages), "statuses": len(parsed.statuses), "queued": len(deferred)}})


# ── Phone linking (the settings panel) ────────────────────────────────────────────────────────────────────────────


async def start_link(_request: Request, ctx: ExtensionContext | None) -> Response:
  """POST /link/start: a fresh one-time code, and the wa.me link that sends it."""
  if ctx is None:
    return unauthorized()
  if not settings.WHATSAPP_ACCESS_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID:
    return _error("WhatsApp-kanalen är inte konfigurerad på den här installationen.", 503)
  try:
    minted = await mint_link_code(ctx.session, UUID(ctx.user_id))
  except LinkCodeRateLimitError:
    return _error("För många koder begärda. Vänta en stund och försök igen.", 429)

  # The link needs the real number, not the Graph object id: the configured one, else what Meta says it is.
  number = normalize_phone(settings.WHATSAPP_PUBLIC_NUMBER) or await graph_api.get_display_phone_number()
  wa_link = f"https://wa.me/{number}?text={encode_uri_component(minted.code)}" if number else None
  return respond({"data": {"code": minted.code, "expiresAt": minted.expires_at, "waLink": wa_link}})


async def get_link(_request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /link: the caller's own link, when it last heard from them and what happened to that message. Only a closed enum, counts and
  timestamps leave the server, never message content."""
  if ctx is None:
    return unauthorized()
  link = (await repository.find_link_of_user(ctx.session, UUID(ctx.user_id))).first
  if link is None:
    return respond({"data": {"linked": False}})

  inbound = await repository.read_last_message(ctx.session, link["id"], "inbound")
  outbound = await repository.read_last_message(ctx.session, link["id"], "outbound")
  outbound_failed, parked_inbound = await repository.count_link_health(ctx.session, link["id"], datetime.now(UTC) - timedelta(days=7))
  data: dict[str, Any] = {
    "linked": True,
    "phoneMasked": link["phone_masked"],
    "defaultCompanyId": link["default_company_id"],
    "muted": link["muted_at"] is not None,
    "verifiedAt": link["verified_at"],
    "lastInboundAt": inbound["created_at"] if inbound else None,
    "lastInboundEvent": summarize_inbound_event(inbound) if inbound else None,
    "lastReplyFailed": outbound is not None and outbound["delivery_status"] == "failed",
    "health": {"outboundFailed7d": outbound_failed, "parkedInbound7d": parked_inbound},
  }
  return respond({"data": data})


async def revoke_link(_request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  await repository.revoke_links_of_user(ctx.session, UUID(ctx.user_id), datetime.now(UTC))
  return respond({"data": {"revoked": True}})


async def unmute_link(_request: Request, ctx: ExtensionContext | None) -> Response:
  """POST /link/unmute: clears a stopp pause from the app (in the chat the word is `start`). Idempotent on an unpaused link; only a
  missing one is a 404."""
  if ctx is None:
    return unauthorized()
  if not (await repository.update_link_of_user(ctx.session, UUID(ctx.user_id), {"muted_at": None})).rows:
    return _error("Ingen aktiv WhatsApp-koppling hittades.", 404)
  return respond({"data": {"unmuted": True}})


class DefaultCompanySchema(ZodModel):
  companyId: Annotated[ZString, uuid()] | None


async def set_default_company(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  try:
    company_id = parse(DefaultCompanySchema, await read_json(request)).companyId
  except (BodyError, ZodValidationError):
    return _error("Ogiltig förfrågan.", 400)

  user_id = UUID(ctx.user_id)
  if company_id:
    # The caller must be a member of the company, and it must be live: otherwise a user could point their intake at someone else's
    # books, or at a company intake ignores.
    membership = await repository.find_live_membership(ctx.session, user_id, company_id)
    if membership.error:
      return _error("Kunde inte kontrollera medlemskapet. Försök igen om en stund.", 500)
    if membership.first is None:
      return _error("Du är inte medlem i det företaget, eller så är det arkiverat.", 403)
  saved = await repository.update_link_of_user(ctx.session, user_id, {"default_company_id": UUID(company_id) if company_id else None})
  if saved.error:
    return _error("Kunde inte spara standardföretaget.", 500)
  return respond({"data": {"defaultCompanyId": company_id}})


# ── The question list in the chat ─────────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def _event_session(ctx: ExtensionContext | None) -> AsyncIterator[AsyncSession]:
  """The emitter's session, or one of its own when the event names no person."""
  if ctx is not None:
    yield ctx.session
    return
  async with own_session() as session:
    yield session


async def _question_filed(payload: CompanyQuestionFiled, _ctx: ExtensionContext | None) -> None:
  if is_company_questions_enabled(str(payload.company_id)):
    enqueue_job(LIST_QUESTION_FILED, str(payload.company_id), payload.question_id)


async def _clear_question(question_id: str, ctx: ExtensionContext | None) -> None:
  async with _event_session(ctx) as session:
    await list_question.clear_ended_list_question(session, question_id)


async def _question_answered(payload: CompanyQuestionAnswered, ctx: ExtensionContext | None) -> None:
  await _clear_question(payload.question_id, ctx)


async def _question_closed(payload: CompanyQuestionClosed, ctx: ExtensionContext | None) -> None:
  if payload.close_reason == "settled":
    enqueue_job(LIST_QUESTION_SETTLED, str(payload.company_id), payload.question_id)
  else:
    await _clear_question(payload.question_id, ctx)


async def _question_prepared(payload: CompanyQuestionPrepared, _ctx: ExtensionContext | None) -> None:
  if is_company_questions_enabled(str(payload.company_id)):
    enqueue_job(LIST_QUESTION_PREPARED, str(payload.company_id), payload.question_id, payload.operation_id)


whatsapp_inbox_extension = Extension(
  id="whatsapp-inbox",
  name="WhatsApp-inkorg",
  version="1.0.0",
  sector="general",
  event_handlers=[
    ExtensionEventHandler("company_question.filed", _question_filed),
    ExtensionEventHandler("company_question.answered", _question_answered),
    ExtensionEventHandler("company_question.closed", _question_closed),
    ExtensionEventHandler("company_question.prepared", _question_prepared),
  ],
  api_routes=[
    ApiRouteDefinition(method="GET", path="/webhook", handler=webhook_handshake, skip_auth=True),
    ApiRouteDefinition(method="POST", path="/webhook", handler=webhook_events, skip_auth=True),
    ApiRouteDefinition(method="POST", path="/link/start", handler=start_link),
    ApiRouteDefinition(method="GET", path="/link", handler=get_link),
    # Only revokes the caller's own phone link: taking away one's own access.
    ApiRouteDefinition(method="POST", path="/link/revoke", handler=revoke_link, viewer_may=True),
    ApiRouteDefinition(method="POST", path="/link/unmute", handler=unmute_link),
    ApiRouteDefinition(method="POST", path="/link/default-company", handler=set_default_company),
  ],
)
