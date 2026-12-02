"""Webhook event-bus handler (port of src/lib/webhooks/handler.ts).

Subscribes to every event of the public catalogue and turns each emission into one `webhook_deliveries` row per
active, deliverable webhook of the company whose event_types lists the emitted type (a subscription carries one or more
types), then schedules a dispatch cycle at once (api.webhooks.dispatch_kick); the per-minute cron stays the retry and
sweep path.

- The emitting route never waits on delivery: the bus logs a failing handler and carries on.
- `previous_attributes` is null for everything (filled in once emit sites capture the prior row).
- The rows are written in the emitter's transaction (api.events.bus), so they exist exactly when the emitter's work
  committed, and the kick is flushed after that commit.
- From the event outbox (FORTKNOX_EVENT_DELIVERY_WEBHOOKS=outbox) the dispatcher calls fan_out_event with the
  delivery: it runs on the dispatcher's session, writes each row with the event's outbox id and inserts or ignores on
  (webhook_id, outbox_id), so a delivery the outbox runs twice fans out once; and it raises on a failure, so the
  outbox retries it.
"""

import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.events.bus import EventBus, event_bus
from api.events.consumers import OutboxDeliveryContext
from api.events.types import EventPayload
from api.public_v1 import service as public_v1
from api.webhooks import dispatch_kick
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS
from api.webhooks.verification import verification_allows_delivery

log = create_logger("webhooks/handler")

WEBHOOK_EVENT_TYPES: tuple[str, ...] = tuple(dict.fromkeys(PUBLIC_WEBHOOK_EVENTS))
"""The event types the webhook consumer subscribes to, once each."""

_registered: list[Callable[[], None]] = []


def register_webhook_handler(bus: EventBus = event_bus) -> None:
  """Subscribe the fan-out to every event in the public catalogue. Idempotent."""
  if _registered:
    return
  for event_type in WEBHOOK_EVENT_TYPES:
    _registered.append(bus.on(event_type, deliver_to_webhooks, consumer_id="webhooks"))
  log.info("webhook handler registered", {"eventCount": len(WEBHOOK_EVENT_TYPES)})


def unregister_webhook_handler() -> None:
  """Tests: undo register_webhook_handler."""
  while _registered:
    _registered.pop()()


async def deliver_to_webhooks(payload: EventPayload, session: AsyncSession | None) -> None:
  """The bus subscription: the inline fan-out of one event in the emitter's session."""
  await fan_out_event(payload.event_type, payload, session=session)


async def fan_out_event(
  event_type: str,
  payload: EventPayload | Mapping[str, Any],
  *,
  session: AsyncSession | None = None,
  outbox: OutboxDeliveryContext | None = None,
) -> None:
  """The handler for one public event: one webhook_deliveries row per matching webhook of the company.

  Inline (no outbox delivery): never raises. From the outbox: keyed by outbox.outbox_id (insert or ignore per webhook)
  and raises when the lookup or the insert fails, so the dispatcher retries the delivery; an event without a company
  is logged and finished, since no retry can give it one."""
  wire = payload.to_wire() if isinstance(payload, EventPayload) else dict(payload)
  # The payload depends on the event type, but every variant carries companyId: the only field needed here.
  company_id = wire.get("companyId")
  if not company_id:
    # Every payload variant requires companyId, so a missing one is an emit-site bug that silently breaks delivery:
    # error level, so it shows in monitoring.
    log.error("event missing companyId: webhook fanout skipped", Exception("missing companyId"), {"eventType": event_type})
    return

  try:
    target = outbox.session if outbox is not None else session
    if target is None:
      raise RuntimeError("webhook fanout needs the emitter's session")
    await fan_out_to_webhooks(target, event_type=event_type, company_id=str(company_id), payload=minimise_payload(wire), outbox=outbox)
  except Exception as err:
    if outbox is not None:
      raise
    log.error("webhook fanout failed", err, {"eventType": event_type, "companyId": str(company_id)})  # noqa: TRY400 (create_logger, not logging)


class WebhookFanOutError(Exception):
  """A fan-out from the outbox that failed and is to be retried."""

  js_name = "WebhookFanOutError"

  def __init__(self, step: Literal["lookup", "insert"], error: BaseException) -> None:
    fields = database_error_fields(error) or {}
    code = fields.get("code") or None
    message = fields.get("message") or str(error) or None
    super().__init__(f"webhook fanout {step} failed: {message or 'unknown error'}{f' ({code})' if code else ''}")
    self.code: str | None = code


STRIPPED_PAYLOAD_KEYS: frozenset[str] = frozenset(
  {
    "userId",
    "user_id",
    "personal_number",
    "personnummer",
    "deduction_personnummer_encrypted",
    "deduction_personnummer_last4",
    "personnummer_encrypted",
    "personnummer_last4",
    "keepLearnedTemplates",
  }
)
"""Keys dropped from an outbound event payload at any depth. Emit sites pass whole rows with their joins
(invoice.created carries the customer row and the items), so a top-level check misses the nested copies.

- userId / user_id: internal user ids that identify the actor, not the resource. companyId stays (the tenant scope,
  useful for multi-tenant receivers).
- personnummer in every stored form: the customer's personal_number, the ROT/RUT claimant's ciphertext and last four
  digits on the invoice, and the employee's ciphertext and last four digits.
- keepLearnedTemplates: an in-process instruction to the template consumer on journal_entry.corrected, not part of the
  event."""


def minimise_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
  """Drop STRIPPED_PAYLOAD_KEYS from an event payload, recursing into nested objects and arrays. Returns a copy: the
  in-process payload other bus handlers read is left untouched.

  Every outbound surface runs this one projection (the webhook fan-out, the webhook retry and GET /events), so a
  tightening lands in one place rather than per emit site. GDPR Art.5(1)(c) data minimisation."""
  return _minimise_value(dict(payload))


def _minimise_value(value: Any) -> Any:
  if isinstance(value, list):
    return [_minimise_value(item) for item in value]
  if not isinstance(value, dict):
    return value
  return {key: _minimise_value(child) for key, child in value.items() if key not in STRIPPED_PAYLOAD_KEYS}


async def fan_out_to_webhooks(
  session: AsyncSession, *, event_type: str, company_id: str, payload: dict[str, Any], outbox: OutboxDeliveryContext | None = None
) -> None:
  """Look up the company's active webhooks that list event_type and insert one pending delivery per deliverable match.
  From the outbox: keyed by the outbox id, and a lookup or insert failure raises."""
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          # event_types @> {event_type}: a subscription matches any type it lists. The sync trigger fills event_types
          # for writers that set only the legacy event_type, so no OR over the single column is needed.
          text(
            "SELECT id, api_version_pinned, verified_at, verification_grace_ends_at FROM webhooks "  # noqa: ISC002
            "WHERE company_id = :company_id AND event_types @> ARRAY[CAST(:event_type AS text)] AND active = true AND disabled_at IS NULL"
          ),
          {"company_id": company_id, "event_type": event_type},
        )
      ).all()
  except Exception as err:
    log.error("webhook lookup failed", err, {"companyId": company_id, "eventType": event_type})  # noqa: TRY400 (create_logger, not logging)
    if outbox is not None:
      raise WebhookFanOutError("lookup", err) from err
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
      if outbox is not None:
        # Insert or ignore on (webhook_id, outbox_id), the unique key webhook_deliveries_webhook_outbox_key, so a
        # rerun of the same outbox delivery adds no second row for a webhook that already has one. Inline rows never
        # name outbox_id.
        await session.execute(
          text(
            "INSERT INTO webhook_deliveries (webhook_id, company_id, event_type, payload, api_version, previous_attributes, request_id, outbox_id) "  # noqa: ISC002
            "VALUES (:webhook_id, :company_id, :event_type, CAST(:payload AS jsonb), :api_version, NULL, :request_id, :outbox_id) "  # noqa: ISC002
            "ON CONFLICT (webhook_id, outbox_id) DO NOTHING"
          ),
          [{**row, "outbox_id": outbox.outbox_id} for row in rows],
        )
      else:
        await session.execute(
          text(
            "INSERT INTO webhook_deliveries (webhook_id, company_id, event_type, payload, api_version, previous_attributes, request_id) "  # noqa: ISC002
            "VALUES (:webhook_id, :company_id, :event_type, CAST(:payload AS jsonb), :api_version, NULL, :request_id)"
          ),
          rows,
        )
  except Exception as err:
    log.error("webhook_deliveries insert failed", err, {"companyId": company_id, "eventType": event_type, "webhookCount": len(rows)})  # noqa: TRY400 (create_logger, not logging)
    if outbox is not None:
      raise WebhookFanOutError("insert", err) from err
    return

  # Deliver now instead of on the next cron tick. Scheduled, never awaited (api.webhooks.dispatch_kick).
  dispatch_kick.kick_webhook_dispatch()
