"""Inbound digital-mailbox callbacks (ports of src/app/api/webhooks/billo/route.ts and src/app/api/webhooks/kivra/route.ts).

No session: authenticity is the provider's signature over the raw body. Both providers want a quick 200 and retry
anything else for a long time, so a received document is filed after the response: where the TS used next/server's
after(), Fortknox enqueues the `webhooks.digital_mailbox_document` actor on the request's JobQueueManager, which runs once
the request has answered (the pattern of DECISIONS 2026-11-15 for the dispatch kick). A failure there is caught by the
digital-mailbox sweep cron, which files every document the arrivals do not yet record, so a redelivery is harmless.

The digital-mailbox code these call (providers, parsers, connections, delivery) is the channels module's
(api.notifications.digital_mailboxes): stubs until it lands.
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.mailer.standard_webhook import verify_standard_webhook_signature
from api.notifications import digital_mailboxes as mailboxes
from api.postgres import DBSession

router = APIRouter(tags=["webhooks"])

billo_log = create_logger("digital-mailboxes.billo.webhook")
kivra_log = create_logger("digital-mailboxes.kivra.webhook")

DOCUMENT_ACTOR = "webhooks.digital_mailbox_document"
"""Files one received document after the response (the TS's after())."""


def _reason(err: BaseException) -> str:
  return error_message(err)


def _file_after_response(provider: str, lookup: dict[str, str | None], ref: str, fields: dict[str, Any]) -> None:
  from api.worker import enqueue_job

  enqueue_job(DOCUMENT_ACTOR, provider, lookup, ref, fields)


@router.post("/webhooks/billo", summary="Billo Mailbox API callback", response_model=None)
async def billo_webhook(request: Request, session: DBSession) -> JSONResponse:
  """Only PartnerDocumentReceived is acted on: the document is filed after the response (Billo retries five times over
  six hours, so the answer stays quick). The older snake_case body names the document but not its enrolment, so it is
  left to the cron sweep, as is any failure here; the arrival keeps a document from being filed twice."""
  billo = mailboxes.get_digital_mailbox_providers().get("billo")
  secret = (billo or {}).get("config", {}).get("webhookSecret")
  if not billo or billo.get("receiver") is None or not secret:
    return JSONResponse({"error": "webhook_not_configured"}, status_code=503)

  payload = (await request.body()).decode("utf-8", errors="replace")
  verified = verify_standard_webhook_signature(
    secret=secret,
    payload=payload,
    id=request.headers.get("webhook-id"),
    timestamp=request.headers.get("webhook-timestamp"),
    signature=request.headers.get("webhook-signature"),
  )
  if not verified:
    billo_log.warn("billo webhook signature refused")
    return JSONResponse({"error": "unauthorized"}, status_code=401)

  try:
    event = mailboxes.parse_billo_webhook(request.headers.get("x-billo-event-type"), payload)
  except Exception as err:
    billo_log.warn("billo webhook body refused", {"reason": _reason(err)})
    return JSONResponse({"error": "invalid_payload"}, status_code=400)
  if event.get("eventType") != "PartnerDocumentReceived" or not event.get("documentId"):
    return JSONResponse({"data": {"ignored": True}})
  if not event.get("enrollmentId"):
    billo_log.info("billo document event without its enrolment; the sweep files it")
    return JSONResponse({"data": {"routed": False}})

  lookup: dict[str, str | None] = {"mailboxRef": event["enrollmentId"]}
  connection = await mailboxes.find_receiving_connection(session, "billo", lookup)
  if not connection or connection.get("receive_state") != "active":
    billo_log.info("billo document for no active connection")
    return JSONResponse({"data": {"routed": False}})
  _file_after_response("billo", lookup, str(event["documentId"]), {})
  return JSONResponse({"data": {"routed": True}})


@router.post("/webhooks/kivra", summary="Kivra Partner API event", response_model=None)
async def kivra_webhook(request: Request, session: DBSession) -> JSONResponse:
  """X-KIVRA-TIMESTAMP and X-KIVRA-SIGNATURE (v1=<hex HMAC-SHA256 of "<t>:<raw body>">) with KIVRA_WEBHOOK_SECRET, a
  five-minute replay window.

    integration.created  the company activated the integration: bind it
    integration.deleted  the company switched it off: stop reading
    content.created      a new content: file it (after the answer)
  """
  kivra = mailboxes.get_digital_mailbox_providers().get("kivra")
  secret = (kivra or {}).get("config", {}).get("webhookSecret")
  if not kivra or kivra.get("receiver") is None or not secret:
    return JSONResponse({"error": "webhook_not_configured"}, status_code=503)

  payload = (await request.body()).decode("utf-8", errors="replace")
  signatures = [value for key, value in request.headers.items() if key.lower() == "x-kivra-signature"]
  if not mailboxes.verify_kivra_webhook_signature(secret=secret, payload=payload, timestamp=request.headers.get("x-kivra-timestamp"), signatures=signatures):
    kivra_log.warn("kivra webhook signature refused")
    return JSONResponse({"error": "unauthorized"}, status_code=401)

  try:
    event = mailboxes.parse_kivra_webhook(payload)
  except Exception as err:
    kivra_log.warn("kivra webhook body refused", {"reason": _reason(err)})
    return JSONResponse({"error": "invalid_payload"}, status_code=400)
  if not event:
    return JSONResponse({"data": {"ignored": True}})

  if event.get("type") == "integration.created":
    company_id = await mailboxes.on_kivra_integration_created(session, event, kivra_log)
    kivra_log.info("kivra integration created", {"eventId": event.get("id"), "companyId": company_id})
    return JSONResponse({"data": {"bound": company_id is not None}})
  if event.get("type") == "integration.deleted":
    ended = await mailboxes.on_kivra_integration_deleted(session, str(event.get("companyKey")))
    kivra_log.info("kivra integration deleted", {"eventId": event.get("id"), "ended": ended})
    return JSONResponse({"data": {"ended": ended}})

  # content.created
  content_key = event.get("contentKey")
  lookup: dict[str, str | None] = {"accountRef": event.get("companyKey")}
  connection = await mailboxes.find_receiving_connection(session, "kivra", lookup)
  if not connection or connection.get("receive_state") != "active" or not content_key:
    kivra_log.info("kivra content for no active connection", {"eventId": event.get("id")})
    return JSONResponse({"data": {"routed": False}})
  _file_after_response("kivra", lookup, str(content_key), {"eventId": event.get("id")})
  return JSONResponse({"data": {"routed": True}})


_LABELS = {"billo": "Billo", "kivra": "Kivra"}
_FILED = {"billo": "billo document filed", "kivra": "kivra content filed"}
_NOT_FILED = {"billo": "billo document not filed; the sweep retries", "kivra": "kivra content not filed; the sweep retries"}


async def file_received_document(session: AsyncSession, provider: str, lookup: dict[str, str | None], ref: str, fields: dict[str, Any]) -> None:
  """The after-response half of a callback: find the connection again, resolve who owns the inbox and file the
  document. Never raises: a failure is a warning, and the sweep files what is left."""
  log = billo_log if provider == "billo" else kivra_log
  company_id: Any = None
  try:
    connection = await mailboxes.find_receiving_connection(session, provider, lookup)
    if not connection or connection.get("receive_state") != "active":
      return
    company_id = connection.get("company_id")
    receiver = (mailboxes.get_digital_mailbox_providers().get(provider) or {}).get("receiver")
    owner_id = await mailboxes.resolve_inbox_owner(session, connection)
    if not owner_id:
      return
    outcome = await mailboxes.deliver_mailbox_document(
      session, connection=connection, receiver=receiver, ref=ref, owner_id=owner_id, actor={"type": "webhook", "label": _LABELS[provider]}, log=log
    )
    log.info(_FILED[provider], {**fields, "companyId": company_id, "outcome": outcome})
  except Exception as err:
    log.warn(_NOT_FILED[provider], {**fields, "companyId": company_id, "reason": _reason(err)})
