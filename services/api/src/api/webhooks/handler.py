"""Webhook event-bus handler (port of src/lib/webhooks/handler.ts).

Subscribes to every event of the public catalogue and turns each emission into one `webhook_deliveries` row per
active, deliverable webhook subscribed to (company_id, event_type), then schedules a dispatch cycle at once
(api.webhooks.dispatch_kick); the per-minute cron stays the retry and sweep path.

- The emitting route never waits on delivery: the bus logs a failing handler and carries on.
- `previous_attributes` is null for everything (filled in once emit sites capture the prior row).
- The rows are written in the emitter's transaction (api.events.bus), so they exist exactly when the emitter's work
  committed, and the kick is flushed after that commit.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.events.bus import EventBus, event_bus
from api.events.types import EventPayload
from api.public_v1 import service as public_v1
from api.webhooks import dispatch_kick
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS
from api.webhooks.verification import verification_allows_delivery

log = create_logger("webhooks/handler")

_registered: list[Callable[[], None]] = []


def minimise_payload(payload: dict[str, Any]) -> dict[str, Any]:
  """Drop the fields that have no value to an external receiver: `userId` (an internal user id that identifies the
  actor, not the resource). companyId stays (the tenant scope). One place for future tightening, GDPR Art.5(1)(c)."""
  return {key: value for key, value in payload.items() if key != "userId"}


async def deliver_to_webhooks(payload: EventPayload, session: AsyncSession | None) -> None:
  event_type = payload.event_type
  company_id = getattr(payload, "company_id", None)
  if not company_id:
    # Every payload variant requires companyId, so a missing one is an emit-site bug that silently breaks delivery:
    # error level, so it shows in monitoring.
    log.error("event missing companyId: webhook fanout skipped", Exception("missing companyId"), {"eventType": event_type})
    return

  try:
    if session is None:
      raise RuntimeError("webhook fanout needs the emitter's session")
    await fan_out_to_webhooks(session, event_type=event_type, company_id=str(company_id), payload=minimise_payload(payload.to_wire()))
  except Exception as err:
    log.error("webhook fanout failed", err, {"eventType": event_type, "companyId": str(company_id)})  # noqa: TRY400 (create_logger, not logging)


def register_webhook_handler(bus: EventBus = event_bus) -> None:
  """Subscribe the fan-out to every event in the public catalogue. Idempotent."""
  if _registered:
    return
  for event_type in PUBLIC_WEBHOOK_EVENTS:
    _registered.append(bus.on(event_type, deliver_to_webhooks, consumer_id="webhooks"))
  log.info("webhook handler registered", {"eventCount": len(set(PUBLIC_WEBHOOK_EVENTS))})


def unregister_webhook_handler() -> None:
  """Tests: undo register_webhook_handler."""
  while _registered:
    _registered.pop()()


async def fan_out_to_webhooks(session: AsyncSession, *, event_type: str, company_id: str, payload: dict[str, Any]) -> None:
  """Insert one pending delivery per active, deliverable webhook of (company_id, event_type)."""
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text(
            "SELECT id, api_version_pinned, verified_at, verification_grace_ends_at FROM webhooks "  # noqa: ISC002
            "WHERE company_id = :company_id AND event_type = :event_type AND active = true AND disabled_at IS NULL"
          ),
          {"company_id": company_id, "event_type": event_type},
        )
      ).all()
  except Exception as err:
    log.error("webhook lookup failed", err, {"companyId": company_id, "eventType": event_type})  # noqa: TRY400 (create_logger, not logging)
    return

  # Ownership gate (ADA CASA 7.1.2): nothing is enqueued for an endpoint that has not passed the handshake, unless it
  # predates verification and is still inside its grace window. Events are not parked for later either.
  now = datetime.now(UTC)
  webhooks = [w for w in found if verification_allows_delivery(w._mapping, now)]
  if not webhooks:
    return

  # A correlation id for the fan-out batch: the originating request is gone by now, and request_id must never be
  # NULL on a fresh row (BFNAR 2013:2 kap 8 § behandlingshistorik).
  fanout_id = f"whfan_{uuid.uuid4()}"
  body = js_stringify(payload)
  rows = [
    {
      "webhook_id": w.id,
      "company_id": company_id,
      "event_type": event_type,
      "payload": body,
      "api_version": w.api_version_pinned if w.api_version_pinned is not None else public_v1.API_V1_VERSION,
      "request_id": fanout_id,
    }
    for w in webhooks
  ]

  try:
    async with session.begin_nested():
      await session.execute(
        text(
          "INSERT INTO webhook_deliveries (webhook_id, company_id, event_type, payload, api_version, previous_attributes, request_id) "  # noqa: ISC002
          "VALUES (:webhook_id, :company_id, :event_type, CAST(:payload AS jsonb), :api_version, NULL, :request_id)"
        ),
        rows,
      )
  except Exception as err:
    log.error("webhook_deliveries insert failed", err, {"companyId": company_id, "eventType": event_type, "webhookCount": len(rows)})  # noqa: TRY400 (create_logger, not logging)
    return

  # Deliver now instead of on the next cron tick. Scheduled, never awaited (api.webhooks.dispatch_kick).
  dispatch_kick.kick_webhook_dispatch()
