"""Inbound and v1 webhook routes.

- POST /webhooks/billo, /webhooks/kivra: digital-mailbox callbacks (api.webhooks.mailbox_endpoints, included here).
- POST /webhooks/peppol/qvalia: Qvalia's delivery-status callback (port of src/app/api/webhooks/peppol/qvalia/route.ts).
- POST /v1/webhook-deliveries/{id}/retry (also /api/v1/...): re-enqueue a dead or delivered delivery (port of
  src/app/api/v1/webhook-deliveries/[id]/retry/route.ts). The handler runs behind public_api's withApiV1 port.
"""

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.api_keys import service as api_keys_service
from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.invoices import service as invoices_service
from api.postgres import DBSession
from api.public_v1 import service as public_v1
from api.webhooks import dispatch_kick
from api.webhooks import service as url_guard
from api.webhooks.handler import minimise_payload
from api.webhooks.mailbox_endpoints import billo_webhook, kivra_webhook
from api.webhooks.public_events import refused_event_family
from api.webhooks.verification import verification_allows_delivery, webhook_verification_status

router = APIRouter(tags=["webhooks"])
router.add_api_route("/webhooks/billo", billo_webhook, methods=["POST"], summary="Billo Mailbox API callback", response_model=None)
router.add_api_route("/webhooks/kivra", kivra_webhook, methods=["POST"], summary="Kivra Partner API event", response_model=None)

log = create_logger("peppol.qvalia.webhook")

EVIDENCE_STATUSES = frozenset({"transport_succeeded", "recipient_acknowledged", "business_accepted", "business_rejected", "failed"})
"""Statuses worth fetching the provider's message record for."""


async def find_peppol_delivery(session: AsyncSession, provider: str, provider_submission_id: str) -> Any:
  """The delivery a provider event belongs to: (company_id, idempotency_key), or None."""
  async with session.begin_nested():
    return (
      await session.execute(
        text("SELECT company_id, idempotency_key FROM peppol_deliveries WHERE provider = :provider AND provider_submission_id = :id"),
        {"provider": provider, "id": provider_submission_id},
      )
    ).first()


@router.post("/webhooks/peppol/qvalia", summary="Qvalia delivery-status callback", response_model=None)
async def qvalia_webhook(request: Request, session: DBSession) -> Response:
  """No session auth by design: authenticity comes from the provider.

  - QVALIA_WEBHOOK_SIGNING_SECRET set (the target state, ADA CASA 7.2): every delivery must carry
    `X-Qvalia-Signature: t=<unix>,v1=<hex>` over `<t>.<raw body>`, 5-minute window; the shared header is not consulted.
  - Only QVALIA_WEBHOOK_SECRET set (transition): the shared-secret header, compared constant-time, with a warning on
    every request that signatures are not verified.

  The raw body is hashed before parsing. Replays are harmless (the event table dedupes on the provider event id), and
  unknown submissions answer 200."""
  config = invoices_service.read_qvalia_config_from_env()
  if not config or (not config.webhook_secret and not config.webhook_signing_secret):
    return JSONResponse({"error": "webhook_not_configured"}, status_code=503)
  if not config.webhook_signing_secret:
    log.warn("Qvalia webhook authenticated by the shared-secret header only: signatures are not verified until QVALIA_WEBHOOK_SIGNING_SECRET is set")
  transport = invoices_service.create_qvalia_transport(config)

  raw_body = await request.body()
  try:
    events = await transport.verify_webhook(headers=request.headers, raw_body=raw_body)
  except Exception as err:
    if isinstance(err, invoices_service.QvaliaApiError) and err.kind == "auth":
      log.warn("Qvalia webhook authentication failed", {"reason": str(err)})
      return JSONResponse({"error": "unauthorized"}, status_code=401)
    log.warn("Qvalia webhook rejected", {"reason": str(err)})
    return JSONResponse({"error": "invalid_payload"}, status_code=400)

  recorded = unmatched = failed = 0

  for event in events:
    if not event.provider_submission_id:
      unmatched += 1
      continue
    try:
      delivery = await find_peppol_delivery(session, invoices_service.QVALIA_PROVIDER, event.provider_submission_id)
    except Exception as err:
      failed += 1
      log.error("Qvalia webhook delivery lookup failed", err, {"providerSubmissionId": event.provider_submission_id})  # noqa: TRY400 (create_logger, not logging)
      continue
    if delivery is None:
      unmatched += 1
      log.warn("Qvalia webhook for unknown submission", {"providerSubmissionId": event.provider_submission_id, "eventCode": event.event_code})
      continue

    try:
      async with session.begin_nested():
        await invoices_service.persist_verified_peppol_event(
          session, company_id=delivery.company_id, event=event, idempotency_key=str(delivery.idempotency_key)
        )
      recorded += 1
    except Exception as err:
      failed += 1
      log.error(  # noqa: TRY400 (create_logger, not logging)
        "Qvalia webhook event persistence failed", err, {"providerSubmissionId": event.provider_submission_id, "eventCode": event.event_code}
      )
      continue

    if event.normalized_status in EVIDENCE_STATUSES:
      try:
        evidence = await transport.retrieve_evidence(event.provider_submission_id)
        for item in evidence:
          async with session.begin_nested():
            await invoices_service.persist_peppol_evidence(
              session, company_id=delivery.company_id, idempotency_key=str(delivery.idempotency_key), evidence=item
            )
      except Exception as err:
        # Evidence is best-effort: the verified event is already on record.
        log.warn("Qvalia evidence retrieval failed", {"providerSubmissionId": event.provider_submission_id, "reason": str(err)})

  # A persistence failure is ours: 500 so it shows as a failed delivery on Qvalia's side. Qvalia does not retry, so the
  # status poll cron is what recovers the transition.
  body = {"received": True, "recorded": recorded, "unmatched": unmatched, "failed": failed}
  if failed > 0 and recorded == 0:
    return JSONResponse(body, status_code=500)
  return JSONResponse(body)


# ── POST /api/v1/webhook-deliveries/{id}/retry ───────────────────────────────────────────────────────────────────

RETRY_OPERATION = "webhook_deliveries.retry"

RETRY_ENDPOINT: dict[str, Any] = {
  "operation": RETRY_OPERATION,
  "method": "POST",
  "path": "/api/v1/webhook-deliveries/:id/retry",
  "summary": "Retry a webhook delivery.",
  "description": (
    "Re-enqueues a dead (or delivered) delivery as a fresh pending row. The new delivery references the same webhook + payload; "  # noqa: ISC002
    "the dispatcher is kicked at once, and the per-minute cron picks it up if that attempt is missed. The original row is preserved in the audit log."
  ),
  "useWhen": "After a receiver outage you want to replay deliveries that died, or after fixing a receiver-side bug you want to redeliver a successful one.",
  "doNotUseFor": "Retrying live deliveries (pending / in_flight / failed): the dispatcher is already managing them.",
  "pitfalls": [
    "Retrying a delivered delivery causes the receiver to see the event twice. Receivers MUST be idempotent (check the X-Gnubok-Delivery header).",
    (
      "Every call queues a new delivery with its own X-Gnubok-Delivery id. Send an Idempotency-Key: a repeat with the same key answers "  # noqa: ISC002
      "the first call's webhook_delivery_id (Idempotent-Replayed: true) instead of queueing another."
    ),
    (
      "The webhook must be deliverable: an endpoint whose verification_status is 'pending' or 'paused' answers 409 "  # noqa: ISC002
      "WEBHOOK_NOT_VERIFIED until it passes POST /webhooks/{id}/verify."
    ),
  ],
  "example": {
    "response": {
      "data": {"webhook_delivery_id": "wh_dlv_NEW", "status": "pending"},
      "meta": {"request_id": "req_…", "api_version": "2026-05-12"},
    }
  },
  "scope": "webhooks:manage",
  "risk": "medium",
  "idempotent": False,
  "reversible": False,
  "dryRunSupported": False,
}
"""The v1 registry entry (registerEndpoint) for public_api's OpenAPI document."""


async def retry_delivery(ctx: public_v1.V1RouteContext, id: str, request: Request | None = None) -> Response:  # noqa: A002 (the v1 path parameter)
  """Re-enqueue a `dead` (or `delivered`) delivery by INSERTing a fresh pending row with the same payload: the
  immutability trigger forbids mutating the terminal row. Tenancy comes from the delivery's own company_id, run
  through the wrapper's company gate."""
  session = ctx.session
  try:
    async with session.begin_nested():
      original = (
        await session.execute(
          text(
            "SELECT id, webhook_id, company_id, event_type, payload, previous_attributes, api_version, status FROM webhook_deliveries "  # noqa: ISC002
            "WHERE id = CAST(:id AS uuid)"
          ).columns(payload=JSONB, previous_attributes=JSONB),
          {"id": id},
        )
      ).first()
  except Exception as err:
    return await public_v1.v1_error_response(err, ctx.log, request_id=ctx.request_id)
  if original is None:
    return await public_v1.v1_error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)

  # A non-member and a company outside the key's allowlist get the same 404 as an unknown delivery id.
  denied = await ctx.check_company_access(original.company_id)
  if denied is not None:
    return denied

  # Idempotency-Key. The wrapper's claim is keyed by a URL company this route does not have, so it claims here, keyed by
  # the delivery's company once the gate above has passed. Each retry inserts a NEW delivery with its own
  # X-Gnubok-Delivery id; a repeat with the same key answers the first retry's delivery instead, and one sent while
  # the first still runs answers 409 IDEMPOTENCY_KEY_IN_PROGRESS. The route takes no body: the hash is method + path.
  idempotency_key = getattr(ctx, "idempotency_key", None)
  claim: public_v1.IdempotencyClaim | None = None
  if idempotency_key:
    claimed = await public_v1.claim_v1_idempotency_key(
      session,
      user_id=ctx.user_id,
      company_id=original.company_id,
      scope="api_route",
      key=idempotency_key,
      request_hash=public_v1.v1_request_hash(request, None, False),  # type: ignore[arg-type]
      request_id=ctx.request_id,
      log=ctx.log,
    )
    if isinstance(claimed, public_v1.IdempotencyAnswered):
      return claimed.response
    claim = claimed.claim

  try:
    response = await _queue_redelivery(ctx, original)
  except BaseException:
    if claim is not None:
      await claim.release()
    raise
  # Only a queued delivery is stored. A refusal stores nothing, so a retry with the same key is judged again.
  if claim is not None:
    if 200 <= response.status_code < 300:
      await claim.complete("success", json.loads(bytes(response.body)))
    else:
      await claim.release()
  return response


async def _queue_redelivery(ctx: public_v1.V1RouteContext, original: Any) -> Response:
  """Everything the retry checks and writes once the key (if any) is held: the delivery's state, the scope its event
  family needs, the webhook itself, its URL, then the new pending row. The caller settles the key."""
  session = ctx.session
  if original.status not in ("dead", "delivered"):
    return await public_v1.v1_error_response_from_code(
      "VALIDATION_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      details={"field": "status", "message": f"Only dead or delivered deliveries can be retried (current: {original.status})."},
    )

  # The create route's elevated-scope gate, checked against the CALLING key's scopes: salary_run.* and agi.* need
  # payroll:read, company_question.* agent:read (SCOPED_EVENT_FAMILIES).
  refused = refused_event_family([original.event_type], lambda scope: api_keys_service.has_scope(ctx.scopes, scope))
  if refused is not None:
    return await public_v1.v1_error_response_from_code(
      "INSUFFICIENT_SCOPE",
      ctx.log,
      request_id=ctx.request_id,
      details={"required_scope": refused.scope, "reason": f"Retrying {original.event_type} requires {refused.scope} in addition to webhooks:manage."},
    )

  # Re-verify, right before the INSERT, that the webhook still exists in the delivery's company and is active: closes
  # the window in which it was deleted or re-registered elsewhere.
  try:
    async with session.begin_nested():
      webhook = (
        await session.execute(
          text(
            "SELECT id, webhook_url, active, disabled_at, verified_at, verification_grace_ends_at FROM webhooks WHERE id = :id AND company_id = :company_id"
          ),
          {"id": original.webhook_id, "company_id": original.company_id},
        )
      ).first()
  except Exception as err:
    return await public_v1.v1_error_response(err, ctx.log, request_id=ctx.request_id)
  if webhook is None:
    # Nothing to redeliver to: the targeted resource is gone.
    return await public_v1.v1_error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  if not webhook.active or webhook.disabled_at:
    return await public_v1.v1_error_response_from_code(
      "VALIDATION_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      details={"field": "webhook.active", "message": "Webhook is disabled: re-enable before retrying."},
    )

  # Ownership gate (ADA CASA 7.1.2): a replay is a delivery.
  if not verification_allows_delivery(webhook._mapping):
    return await public_v1.v1_error_response_from_code(
      "WEBHOOK_NOT_VERIFIED", ctx.log, request_id=ctx.request_id, details={"verification_status": webhook_verification_status(webhook._mapping)}
    )

  # The SSRF guard on the CURRENT url (it may have changed since the original delivery): refuse up front rather than
  # queue a row the dispatcher would kill.
  url_check = await url_guard.validate_webhook_url(webhook.webhook_url)
  if not url_check.ok:
    return await public_v1.v1_error_response_from_code(
      "VALIDATION_ERROR",
      ctx.log,
      request_id=ctx.request_id,
      details={"field": "webhook.webhook_url", "reason": url_check.reason, "message": url_check.detail},  # type: ignore[union-attr]
    )

  # Re-run the minimisation: a payload older than a tightening must not be re-delivered unminimised.
  minimised = minimise_payload(original.payload) if isinstance(original.payload, dict) else original.payload

  try:
    async with session.begin_nested():
      replay = (
        await session.execute(
          text(
            "INSERT INTO webhook_deliveries (webhook_id, company_id, event_type, payload, previous_attributes, api_version, request_id) "  # noqa: ISC002
            "VALUES (:webhook_id, :company_id, :event_type, CAST(:payload AS jsonb), CAST(:previous_attributes AS jsonb), :api_version, :request_id) "  # noqa: ISC002
            "RETURNING id"
          ),
          {
            "webhook_id": original.webhook_id,
            "company_id": original.company_id,
            "event_type": original.event_type,
            "payload": js_stringify(minimised),
            "previous_attributes": js_stringify(original.previous_attributes) if original.previous_attributes is not None else None,
            "api_version": original.api_version,
            # The retry gets a fresh correlation pointing at the :retry call.
            "request_id": ctx.request_id,
          },
        )
      ).first()
  except Exception as err:
    return await public_v1.v1_error_response(err, ctx.log, request_id=ctx.request_id)
  if replay is None:
    return await public_v1.v1_error_response(Exception("insert returned no row"), ctx.log, request_id=ctx.request_id)

  # Deliver now rather than on the next cron tick: someone is watching this delivery.
  dispatch_kick.kick_webhook_dispatch()

  return public_v1.ok({"webhook_delivery_id": str(replay.id), "status": "pending"}, request_id=ctx.request_id)


@router.post("/v1/webhook-deliveries/{id}/retry", summary="Retry a webhook delivery.", response_model=None)
async def retry_webhook_delivery(request: Request, id: str) -> Response:  # noqa: A002 (the v1 path parameter)
  return await public_v1.run_v1(request, RETRY_OPERATION, retry_delivery, handler_idempotency=True, id=id, request=request)


api_v1_alias = APIRouter(tags=["webhooks"])
"""The same v1 route at /api/v1 (PLAN section 1, decision 4), out of the schema: one operation per endpoint."""
api_v1_alias.add_api_route("/api/v1/webhook-deliveries/{id}/retry", retry_webhook_delivery, methods=["POST"], include_in_schema=False, response_model=None)
