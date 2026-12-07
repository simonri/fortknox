"""Webhook delivery dispatcher (port of src/lib/webhooks/dispatcher.ts).

Run by the per-minute cron actor and by the emit-triggered kick (api.webhooks.dispatch_kick). Picks up pending and
retry-due deliveries (FOR UPDATE SKIP LOCKED, so a kick racing the cron claims disjoint rows), POSTs each with the HMAC
signature, and moves the row to:

  - delivered (2xx)                               terminal
  - failed (5xx, network, 4xx other than 410)     until attempts run out; next_attempt_at by exponential backoff
  - dead (410, or attempts exhausted)             terminal

Receivers get 10 s. On 410 (and on a redirect or an unsafe URL) the webhook is also disabled. A delivery whose endpoint
has not passed the ownership handshake (and is not in a grace window) is withheld: no request, a failed attempt with
error 'endpoint_unverified'.

Deliveries given up on for good (dead) are warnings per delivery, and each cycle reports them per webhook and reason
(_report_given_up): an error when the webhook had no other dead delivery in the 24 hours before (a streak starts), a
warning while the streak goes on, and always an error when the cycle disabled the webhook (410, unsafe URL, redirect).
An error per dead delivery, or per cycle, would be an alert per event for an endpoint that stays down. An endpoint that
stays down is NOT disabled here: that changes what API users see and is the operators' decision.

Every database step commits on its own (the claim before any POST, each re-stamp before its attempt, each outcome
after it), as the TS's PostgREST calls each committed.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.webhooks import pinned_fetch as pinned_fetch_module
from api.webhooks import repository
from api.webhooks.pinned_fetch import PinnedFetch, PinnedFetchInit
from api.webhooks.repository import DueDelivery
from api.webhooks.signing import sign_payload
from api.webhooks.verification import iso, verification_allows_delivery

log = create_logger("webhooks/dispatcher")

RETRY_BACKOFF_SECONDS: tuple[int, ...] = (
  60,  # 1m: first retry
  5 * 60,  # 5m
  30 * 60,  # 30m
  2 * 60 * 60,  # 2h
  12 * 60 * 60,  # 12h
  24 * 60 * 60,  # 24h
  48 * 60 * 60,  # 48h: final retry
)
"""7 retries over ~87h (about 3.6 days). Index = attempts BEFORE this one."""

MAX_ATTEMPTS = len(RETRY_BACKOFF_SECONDS) + 1  # initial + 7 retries = 8
REQUEST_TIMEOUT_MS = 10_000
MAX_RESPONSE_BODY_BYTES = 4096

DEFAULT_BATCH_SIZE = 50
"""Rows claimed per cycle when the caller passes nothing: the cron."""

CYCLE_BUDGET_MS = 120_000
"""Wall-clock ceiling on one cycle's serial attempt loop (50 rows at 10 s is 500 s of worst case). The cron actor's time
limit stays comfortably above it (api.webhooks.jobs)."""

STUCK_RECOVERY_SLACK_MS = 30_000
"""Slack over the cycle bound: claim round trip, re-stamp, terminal write, clock skew."""

STUCK_IN_FLIGHT_AFTER_MS = CYCLE_BUDGET_MS + REQUEST_TIMEOUT_MS + STUCK_RECOVERY_SLACK_MS
"""How long an in_flight row may legitimately sit before the sweep treats it as abandoned: 160 s. Derived from the
budget, not the batch size, so a 5-row kick and a 50-row cron use the same window and neither re-arms a row the other
still owns."""

ENDPOINT_UNVERIFIED_ERROR = "endpoint_unverified: withheld until the endpoint passes the verification handshake (POST /webhooks/{id}/verify)"
"""Recorded on a delivery withheld because its endpoint is not verified. It retries on the normal backoff, so it goes
out once the endpoint passes the handshake within the retry window."""


@dataclass(slots=True)
class DispatchSummary:
  picked: int = 0
  delivered: int = 0
  failed: int = 0
  dead: int = 0
  skipped: int = 0
  """Claimed but no longer ours by the time the attempt was due to start."""
  released: int = 0
  """Claimed but handed back unattempted because the cycle budget ran out."""
  withheld: int = 0
  """Not sent because the endpoint is not verified (no request). Those that thereby ran out of attempts are also in
  `dead`."""
  recovered: int = 0
  """Rows this tick's sweep pulled out of an abandoned in_flight state."""
  recovered_dead: int = 0
  """Subset of `recovered` the sweep took terminal (attempts exhausted)."""

  def to_dict(self) -> dict[str, int]:
    return {
      "picked": self.picked,
      "delivered": self.delivered,
      "failed": self.failed,
      "dead": self.dead,
      "skipped": self.skipped,
      "released": self.released,
      "withheld": self.withheld,
      "recovered": self.recovered,
      "recoveredDead": self.recovered_dead,
    }


@dataclass(frozen=True, slots=True)
class WebhookForDelivery:
  id: UUID
  company_id: UUID
  webhook_url: str
  secret: str
  verified_at: datetime | None
  verification_grace_ends_at: datetime | None


@dataclass(frozen=True, slots=True)
class DeliveredOutcome:
  attempts: int
  response_status: int
  response_body: str | None
  response_headers: dict[str, str] | None
  kind: Literal["delivered"] = "delivered"


@dataclass(frozen=True, slots=True)
class FailedOutcome:
  attempts: int
  response_status: int | None
  response_body: str | None
  response_headers: dict[str, str] | None
  error: str
  kind: Literal["failed"] = "failed"


@dataclass(frozen=True, slots=True)
class DeadOutcome:
  reason: str
  disable_webhook: bool
  attempts: int
  response_status: int | None
  response_body: str | None
  response_headers: dict[str, str] | None
  error: str | None = None
  kind: Literal["dead"] = "dead"


type AttemptOutcome = DeliveredOutcome | FailedOutcome | DeadOutcome


def _sqlstate(error: BaseException) -> str | None:
  return getattr(getattr(error, "orig", None), "sqlstate", None) or getattr(error, "sqlstate", None)


async def dispatch_due_deliveries(
  session: AsyncSession,
  *,
  batch_size: int | None = None,
  now: datetime | None = None,
  pinned_fetch_impl: PinnedFetch | None = None,
  monotonic_ms: Callable[[], float] | None = None,
) -> DispatchSummary:
  """Run one dispatch cycle: up to `batch_size` due deliveries, attempted one after another (gentler on a receiver
  that many events fan out to)."""
  batch_size = batch_size if batch_size is not None else DEFAULT_BATCH_SIZE
  now = now or datetime.now(UTC)
  fetch = pinned_fetch_impl or pinned_fetch_module.pinned_https_fetch
  clock = monotonic_ms or (lambda: time.monotonic() * 1000)
  summary = DispatchSummary()

  # Recover rows a killed cycle left in_flight, on the same backoff a normal failure gets. The window is wider than
  # any live cycle can be, so a row still queued behind an earlier cycle's serial loop is never re-armed under it.
  recovered, recovered_dead, dead_ids = await _recover_stuck_in_flight(session, now)
  summary.recovered = recovered
  summary.recovered_dead = recovered_dead

  # What this cycle gave up on, per webhook and reason, for the report.
  given_up: dict[UUID, _GivenUp] = {}

  def note_given_up(webhook_id: UUID, company_id: UUID, reason: str, delivery_id: UUID, disabled: bool = False) -> None:
    entry = given_up.setdefault(webhook_id, _GivenUp(webhook_id=webhook_id, company_id=company_id))
    entry.dead += 1
    entry.reasons[reason] = entry.reasons.get(reason, 0) + 1
    entry.delivery_ids.append(delivery_id)
    entry.disabled = entry.disabled or disabled

  # The rows the stuck sweep took dead, under their webhooks too.
  swept_unattributed = await _note_swept_dead(session, dead_ids, note_given_up)

  async def report() -> None:
    await _report_given_up(session, given_up, swept_unattributed, now)

  # A real clock, not the injectable `now`: the budget bounds this run's wall time.
  cycle_started_at = clock()

  due = await _claim_due_deliveries(session, batch_size, now)
  summary.picked = len(due)
  if not due:
    await report()
    return summary

  webhook_ids = list(dict.fromkeys(d.webhook_id for d in due))
  webhooks = await _load_webhooks_by_ids(session, webhook_ids)
  if webhooks is None:
    # The lookup failed, not the webhooks: read as an empty map, every claimed row would die as 'webhook_deleted', a
    # terminal state for an endpoint that still exists. Hand the claims back for the next tick instead.
    await _release_unattempted(session, due, now)
    summary.released = len(due)
    await report()
    return summary

  for index, delivery in enumerate(due):
    # Out of budget: hand back what this cycle will not reach instead of stranding it in in_flight.
    if clock() - cycle_started_at >= CYCLE_BUDGET_MS - REQUEST_TIMEOUT_MS:
      remaining = due[index:]
      await _release_unattempted(session, remaining, now)
      summary.released = len(remaining)
      log.warn("cycle budget exhausted: unattempted claims released", {"count": len(remaining)})
      break

    webhook = webhooks.get(delivery.webhook_id)
    if webhook is None:
      # Deleted between enqueue and dispatch: no receiver. The FK is ON DELETE SET NULL, so the row stays in the
      # audit trail as dead.
      await _mark_dead(session, delivery.id, "webhook_deleted")
      summary.dead += 1
      continue

    # Defense in depth: the webhook must belong to the delivery's company, or the row is poisoned (it would be
    # signed with another tenant's secret and POSTed to another tenant's receiver).
    if webhook.company_id != delivery.company_id:
      log.error(
        "cross-tenant delivery refused",
        Exception("company_id mismatch"),
        {
          "deliveryId": str(delivery.id),
          "deliveryCompanyId": str(delivery.company_id),
          "webhookId": str(webhook.id),
          "webhookCompanyId": str(webhook.company_id),
        },
      )
      await _mark_dead(session, delivery.id, "cross_tenant_mismatch")
      summary.dead += 1
      continue

    # Re-stamp updated_at right before this row's own attempt, which is also the ownership check.
    if not await _touch_in_flight(session, delivery.id):
      log.info("delivery skipped: no longer in_flight", {"deliveryId": str(delivery.id), "webhookId": str(webhook.id), "companyId": str(delivery.company_id)})
      summary.skipped += 1
      continue

    # Ownership gate (ADA CASA 7.1.2), dispatch side: rows enqueued while the endpoint was still deliverable. No
    # request; the attempt counts, so the row keeps the backoff and ends terminal if the endpoint never verifies.
    if not verification_allows_delivery(webhook, now):
      withheld = FailedOutcome(attempts=delivery.attempts + 1, response_status=None, response_body=None, response_headers=None, error=ENDPOINT_UNVERIFIED_ERROR)
      summary.withheld += 1
      if delivery.attempts + 1 >= MAX_ATTEMPTS:
        await _mark_dead(session, delivery.id, "endpoint_unverified", withheld)
        summary.dead += 1
        note_given_up(webhook.id, webhook.company_id, "endpoint_unverified", delivery.id)
      else:
        await _mark_failed_for_retry(session, delivery.id, delivery.attempts, withheld, now)
      log.info(
        "delivery withheld: endpoint not verified",
        {
          "deliveryId": str(delivery.id),
          "webhookId": str(webhook.id),
          "companyId": str(delivery.company_id),
          "eventType": delivery.event_type,
          "attempt": delivery.attempts + 1,
        },
      )
      continue

    outcome = await _attempt_delivery(delivery, webhook, fetch, now)

    log_ctx = {
      "deliveryId": str(delivery.id),
      "webhookId": str(webhook.id),
      "companyId": str(delivery.company_id),
      "eventType": delivery.event_type,
      "attempt": delivery.attempts + 1,
    }

    if isinstance(outcome, DeliveredOutcome):
      await _mark_delivered(session, delivery.id, outcome)
      log.info("delivery succeeded", {**log_ctx, "responseStatus": outcome.response_status})
      summary.delivered += 1
    elif isinstance(outcome, DeadOutcome):
      await _mark_dead(session, delivery.id, outcome.reason, outcome)
      log.warn("delivery dead", {**log_ctx, "reason": outcome.reason, "responseStatus": outcome.response_status})
      summary.dead += 1
      note_given_up(webhook.id, webhook.company_id, outcome.reason, delivery.id, outcome.disable_webhook)
      if outcome.disable_webhook:
        await _disable_webhook(session, webhook.id, webhook.company_id, outcome.reason)
        log.warn("webhook auto-disabled", {**log_ctx, "reason": outcome.reason})
    elif delivery.attempts + 1 >= MAX_ATTEMPTS:
      await _mark_dead(session, delivery.id, "attempts_exhausted", outcome)
      log.warn("delivery dead: attempts exhausted", {**log_ctx, "lastError": outcome.error})
      summary.dead += 1
      note_given_up(webhook.id, webhook.company_id, "attempts_exhausted", delivery.id)
    else:
      await _mark_failed_for_retry(session, delivery.id, delivery.attempts, outcome, now)
      log.info("delivery failed: retry scheduled", {**log_ctx, "error": outcome.error, "responseStatus": outcome.response_status})
      summary.failed += 1

  await report()
  return summary


@dataclass(slots=True)
class _GivenUp:
  webhook_id: UUID
  company_id: UUID
  dead: int = 0
  reasons: dict[str, int] = field(default_factory=dict)
  """Dead deliveries by reason: attempts_exhausted, endpoint_unverified, http_410_gone, redirect_blocked,
  url_unsafe:<class>, stalled."""
  delivery_ids: list[UUID] = field(default_factory=list)
  """The deliveries this cycle took dead, so the 24-hour look-back leaves them out."""
  disabled: bool = False
  """This cycle disabled the webhook (410, unsafe URL, redirect): always an error."""


GIVEN_UP_ERROR_WINDOW = timedelta(hours=24)
"""A dead delivery is an error when its webhook had no other in this window before it (a streak starts), a warning
while the streak goes on."""


async def _note_swept_dead(session: AsyncSession, dead_ids: list[UUID], note: Callable[[UUID, UUID, str, UUID], None]) -> int:
  """The rows the stuck sweep took dead (its function answers ids only): read their webhooks and note them as
  'stalled'. Answers how many could not be put under a webhook (the read failed), which the report names as an error."""
  if not dead_ids:
    return 0
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT id, webhook_id, company_id FROM webhook_deliveries WHERE id IN :ids").bindparams(bindparam("ids", expanding=True)),
          {"ids": dead_ids},
        )
      ).all()
  except Exception:
    # The report must never break the cycle: the rows are named as unattributed.
    return len(dead_ids)
  unattributed = len(dead_ids) - len(rows)
  for row in rows:
    if row.webhook_id:
      note(row.webhook_id, row.company_id, "stalled", row.id)
    else:
      unattributed += 1
  return unattributed


async def _dead_in_window_before(session: AsyncSession, entry: _GivenUp, since: datetime) -> bool:
  """Whether the webhook had another dead delivery since `since`, this cycle's own left out. A failed read answers
  False: the report must never break the cycle, and unknown counts as first."""
  try:
    async with session.begin_nested():
      found = (
        await session.execute(
          text(
            "SELECT id FROM webhook_deliveries WHERE webhook_id = :webhook_id AND status = 'dead' AND updated_at >= :since "  # noqa: ISC002
            "AND NOT (id IN :ids) LIMIT 1"
          ).bindparams(bindparam("ids", expanding=True)),
          {"webhook_id": entry.webhook_id, "since": since, "ids": entry.delivery_ids},
        )
      ).first()
  except Exception:
    return False
  return found is not None


async def _report_given_up(session: AsyncSession, given_up: Mapping[UUID, _GivenUp], swept_unattributed: int, now: datetime) -> None:
  """The cycle's report of what it gave up on, per webhook and reason: an error for each webhook with no other dead
  delivery in the 24 hours before (read from webhook_deliveries, leaving out this cycle's), so a streak of deaths is one
  error when it starts and warnings while it goes on, never one error per event. A webhook this cycle disabled is
  always an error. When the look-back fails the webhook counts as first: never quiet on a guess. Nothing is logged for
  a cycle that gave up on none. A delivery whose webhook was deleted is not in it: nobody is waiting for that event."""
  if not given_up and swept_unattributed == 0:
    return
  since = now - GIVEN_UP_ERROR_WINDOW
  first: list[_GivenUp] = []
  again: list[_GivenUp] = []
  for entry in given_up.values():
    if await _dead_in_window_before(session, entry, since) and not entry.disabled:
      again.append(entry)
    else:
      first.append(entry)

  def shape(entries: list[_GivenUp]) -> list[dict[str, Any]]:
    return [
      {
        "webhookId": str(entry.webhook_id),
        "companyId": str(entry.company_id),
        "dead": entry.dead,
        "reasons": entry.reasons,
        **({"disabled": True} if entry.disabled else {}),
      }
      for entry in entries
    ]

  if first or swept_unattributed > 0:
    log.error(
      "webhook deliveries given up on",
      {
        "dead": sum(entry.dead for entry in first),
        **({"sweptDeadUnattributed": swept_unattributed} if swept_unattributed > 0 else {}),
        "webhooks": shape(first),
      },
    )
  if again:
    log.warn(
      "webhook deliveries given up on: each webhook had another dead delivery in the 24 hours before",
      {"dead": sum(entry.dead for entry in again), "webhooks": shape(again)},
    )


# ── DB ops ───────────────────────────────────────────────────────────────────────────────────────────────────────


async def _recover_stuck_in_flight(session: AsyncSession, now: datetime) -> tuple[int, int, list[UUID]]:
  """Best effort: a failure is logged and does not block the rest of the cycle. MAX_ATTEMPTS and the backoff are
  passed in so the cap and the schedule stay single-sourced here."""
  stuck_before = now - timedelta(milliseconds=STUCK_IN_FLIGHT_AFTER_MS)
  try:
    async with session.begin_nested():
      rows = await repository.recover_stuck_webhook_deliveries(
        session, stuck_before=stuck_before, max_attempts=MAX_ATTEMPTS, backoff=list(RETRY_BACKOFF_SECONDS), now=now
      )
    await session.commit()
  except Exception as e:
    log.warn("stuck in_flight recovery failed", {"code": _sqlstate(e)})
    return 0, 0, []
  dead_ids = [r.id for r in rows if r.status == "dead"]
  dead = len(dead_ids)
  if rows:
    log.warn("recovered stuck in_flight rows", {"count": len(rows), "dead": dead, "retrying": len(rows) - dead})
  # Returned as well as logged: a tick that takes deliveries terminal is the event worth alerting on. The dead ids go
  # to the cycle's report, under their webhooks.
  return len(rows), dead, dead_ids


async def _claim_due_deliveries(session: AsyncSession, batch_size: int, now: datetime) -> list[DueDelivery]:
  try:
    async with session.begin_nested():
      due = await repository.claim_due_webhook_deliveries(session, batch_size, now)
    await session.commit()
  except Exception as e:
    log.error("claim_due_webhook_deliveries rpc failed", e)  # noqa: TRY400 (create_logger, not logging)
    return []
  return due


async def _load_webhooks_by_ids(session: AsyncSession, ids: list[UUID]) -> dict[UUID, WebhookForDelivery] | None:
  """None when the lookup itself failed, so a read error is never mistaken for deleted webhooks."""
  # company_id is loaded so the loop can assert the delivery's company matches the webhook's (the
  # assert_webhook_delivery_company_match trigger enforces the same at INSERT).
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT id, company_id, webhook_url, secret, verified_at, verification_grace_ends_at FROM webhooks WHERE id IN :ids").bindparams(
            bindparam("ids", expanding=True)
          ),
          {"ids": ids},
        )
      ).all()
    await session.commit()
  except Exception as e:
    log.error("webhook lookup for dispatch failed", e)  # noqa: TRY400 (create_logger, not logging)
    return None
  return {row.id: WebhookForDelivery(**row._mapping) for row in rows}


async def _update(session: AsyncSession, sql: str, params: dict[str, Any], failure: str, delivery_id: Any) -> list[Any] | None:
  """One committed write; on a database error, log `failure` at warn and return None."""
  try:
    async with session.begin_nested():
      result = await session.execute(text(sql), params)
      rows = result.all() if result.returns_rows else []
    await session.commit()
  except Exception as e:
    log.warn(failure, {"id": str(delivery_id), "code": _sqlstate(e)})
    return None
  return rows


async def _mark_delivered(session: AsyncSession, delivery_id: UUID, outcome: DeliveredOutcome) -> None:
  await _update(
    session,
    "UPDATE webhook_deliveries SET status = 'delivered', delivered_at = :delivered_at, attempts = :attempts, response_status = :response_status, "  # noqa: ISC002
    "response_body = :response_body, response_headers = CAST(:response_headers AS jsonb), error = NULL WHERE id = :id",
    {
      "id": delivery_id,
      # The real clock: when the receiver acknowledged.
      "delivered_at": datetime.now(UTC),
      "attempts": outcome.attempts,
      "response_status": outcome.response_status,
      "response_body": outcome.response_body,
      "response_headers": js_stringify(outcome.response_headers) if outcome.response_headers is not None else None,
    },
    "mark delivered update failed",
    delivery_id,
  )


async def _mark_failed_for_retry(session: AsyncSession, delivery_id: UUID, prior_attempts: int, outcome: FailedOutcome, now: datetime) -> None:
  backoff_seconds = RETRY_BACKOFF_SECONDS[min(prior_attempts, len(RETRY_BACKOFF_SECONDS) - 1)]
  await _update(
    session,
    "UPDATE webhook_deliveries SET status = 'failed', attempts = :attempts, next_attempt_at = :next_attempt_at, response_status = :response_status, "  # noqa: ISC002
    "response_body = :response_body, response_headers = CAST(:response_headers AS jsonb), error = :error WHERE id = :id",
    {
      "id": delivery_id,
      "attempts": prior_attempts + 1,
      "next_attempt_at": now + timedelta(seconds=backoff_seconds),
      "response_status": outcome.response_status,
      "response_body": outcome.response_body,
      "response_headers": js_stringify(outcome.response_headers) if outcome.response_headers is not None else None,
      "error": outcome.error,
    },
    "mark failed-for-retry update failed",
    delivery_id,
  )


async def _touch_in_flight(session: AsyncSession, delivery_id: UUID) -> bool:
  """Re-stamp a claimed row's updated_at right before its own attempt, and report whether it is still ours.

  `status` is written back unchanged: Postgres runs the UPDATE anyway, so the BEFORE UPDATE updated_at trigger
  re-stamps the row, which is what makes its in_flight age measure its attempt instead of the batch claim. The
  `status = 'in_flight'` filter keeps the write off terminal rows; zero rows means another cycle owns it now."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("UPDATE webhook_deliveries SET status = 'in_flight' WHERE id = :id AND status = 'in_flight' RETURNING id"), {"id": delivery_id}
      )
      rows = result.all()
    await session.commit()
  except Exception as e:
    # An infrastructure hiccup, not lost ownership: proceed. Worst case a later sweep re-arms the row.
    log.warn("in_flight touch failed", {"id": str(delivery_id), "code": _sqlstate(e)})
    return True
  return len(rows) > 0


async def _release_unattempted(session: AsyncSession, rows: list[DueDelivery], now: datetime) -> None:
  """Hand back claimed rows this cycle will not attempt, re-claimable at once. Attempts are not bumped (never
  attempted) and `error` is not written (a release is not a failure).

  The status written back is the row's PRE-CLAIM status, reconstructed from attempts: every path that writes 'failed'
  also writes attempts >= 1, and rows enter as 'pending' with 0. A brand-new delivery handed back without a POST must
  not read as 'failed' in the delivery history."""
  if not rows:
    return
  groups: list[tuple[str, list[UUID]]] = [
    ("pending", [r.id for r in rows if r.attempts == 0]),
    ("failed", [r.id for r in rows if r.attempts > 0]),
  ]
  for status, ids in groups:
    if not ids:
      continue
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE webhook_deliveries SET status = :status, next_attempt_at = :now WHERE id IN :ids AND status = 'in_flight'").bindparams(
            bindparam("ids", expanding=True)
          ),
          {"status": status, "now": now, "ids": ids},
        )
      await session.commit()
    except Exception as e:
      log.warn("release of unattempted claims failed", {"count": len(ids), "status": status, "code": _sqlstate(e)})


async def _mark_dead(session: AsyncSession, delivery_id: UUID, reason: str, outcome: AttemptOutcome | None = None) -> None:
  """delivered_at stays NULL: the receiver did not acknowledge (an auditor's `delivered_at IS NOT NULL` sees only real
  deliveries); the terminal timestamp is updated_at. `attempts` is only written when the outcome carries it."""
  sets = ["status = 'dead'"]
  params: dict[str, Any] = {"id": delivery_id, "error": reason}
  if outcome is not None:
    sets.append("attempts = :attempts")
    params["attempts"] = outcome.attempts
  sets += ["response_status = :response_status", "response_body = :response_body", "response_headers = CAST(:response_headers AS jsonb)", "error = :error"]
  params["response_status"] = outcome.response_status if outcome is not None else None
  params["response_body"] = outcome.response_body if outcome is not None else None
  headers = outcome.response_headers if outcome is not None else None
  params["response_headers"] = js_stringify(headers) if headers is not None else None
  await _update(session, f"UPDATE webhook_deliveries SET {', '.join(sets)} WHERE id = :id", params, "mark dead update failed", delivery_id)


async def _disable_webhook(session: AsyncSession, webhook_id: UUID, company_id: UUID, reason: str) -> None:
  # Snapshot before the disable so the audit entry records the prior state. `webhooks` has no user_id column; tenancy
  # is company_id and the only actor attribution is created_by_api_key_id.
  prior: Any = None
  try:
    async with session.begin_nested():
      prior = (
        await session.execute(text("SELECT company_id, name, active, disabled_at, disabled_reason FROM webhooks WHERE id = :id"), {"id": webhook_id})
      ).first()
  except Exception as e:
    log.warn("webhook prior-state snapshot failed", {"webhookId": str(webhook_id), "code": _sqlstate(e)})

  disabled = await _update(
    session,
    "UPDATE webhooks SET disabled_at = :now, disabled_reason = :reason, active = false WHERE id = :id",
    {"id": webhook_id, "now": datetime.now(UTC), "reason": reason},
    "webhook auto-disable failed",
    webhook_id,
  )
  if disabled is None:
    return

  # V16 security event log. The dispatcher itself took the action: user_id and actor_id stay null, attribution is
  # actor_type 'system' / actor_label 'webhook-dispatcher'. company_id comes from the tenancy-checked webhook row, so
  # the entry stays company-scoped even when the snapshot failed, and it is written unconditionally
  # (A.8.15 / V16.1.1 / CC7.2).
  old_state = (
    js_stringify(
      {
        "active": prior.active,
        "disabled_at": postgres_json_timestamptz(prior.disabled_at) if prior.disabled_at else None,
        "disabled_reason": prior.disabled_reason,
      }
    )
    if prior
    else None
  )
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          "INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, actor_type, actor_label, description, old_state, new_state) "  # noqa: ISC002
          "VALUES (NULL, :company_id, 'SECURITY_EVENT', 'webhooks', :record_id, NULL, 'system', 'webhook-dispatcher', :description, "  # noqa: ISC002
          "CAST(:old_state AS jsonb), CAST(:new_state AS jsonb))"
        ),
        {
          "company_id": company_id,
          "record_id": webhook_id,
          "description": f'Webhook auto-disabled by dispatcher: {reason} (was "{prior.name}")'
          if prior
          else f"Webhook auto-disabled by dispatcher: {reason} (prior snapshot unavailable)",
          "old_state": old_state,
          "new_state": js_stringify({"active": False, "disabled_reason": reason, "disabled_at": iso(datetime.now(UTC))}),
        },
      )
    await session.commit()
  except Exception as e:
    # Error, not warn: a dropped SECURITY_EVENT is an operational audit gap that must be alertable (CC7.2); the cycle
    # carries on.
    log.error(  # noqa: TRY400 (create_logger, not logging)
      "audit_log insert failed for webhook auto-disable",
      Exception(str(getattr(e, "orig", None) or e) or "audit_log insert failed"),
      {"webhookId": str(webhook_id), "companyId": str(company_id), "reason": reason, "code": _sqlstate(e)},
    )


# ── HTTP attempt ─────────────────────────────────────────────────────────────────────────────────────────────────


async def _attempt_delivery(delivery: DueDelivery, webhook: WebhookForDelivery, fetch: PinnedFetch, now: datetime) -> AttemptOutcome:
  attempts = delivery.attempts + 1
  created = int(now.timestamp())
  body = js_stringify(
    {
      "id": str(delivery.id),
      "type": delivery.event_type,
      "api_version": delivery.api_version,
      "created": created,
      "data": {"object": delivery.payload},
      "previous_attributes": delivery.previous_attributes,
    }
  )
  signed = sign_payload(body=body, secret=webhook.secret, timestamp=created)

  # DNS validation and the socket against the validated IP in one call: no rebinding window. SNI and Host carry the
  # original hostname.
  result = await fetch(
    webhook.webhook_url,
    PinnedFetchInit(
      method="POST",
      headers={
        "Content-Type": "application/json",
        "X-Gnubok-Signature": signed.header,
        "X-Gnubok-Event": delivery.event_type,
        "X-Gnubok-Delivery": str(delivery.id),
        "X-Gnubok-Api-Version": delivery.api_version,
        "X-Request-Id": f"whdel_{delivery.id}",
        "User-Agent": "gnubok-webhook/1",
      },
      body=body,
      timeout_ms=REQUEST_TIMEOUT_MS,
      max_response_bytes=MAX_RESPONSE_BODY_BYTES,
    ),
  )

  match result.kind:
    case "unsafe_url":
      return DeadOutcome(
        reason=f"url_unsafe:{result.reason}",  # type: ignore[union-attr]
        disable_webhook=True,
        attempts=attempts,
        response_status=None,
        response_body=None,
        response_headers=None,
        error=result.detail,
      )
    case "redirect_blocked":
      return DeadOutcome(
        reason="redirect_blocked",
        disable_webhook=True,
        attempts=attempts,
        response_status=result.status,  # type: ignore[union-attr]
        response_body=None,
        response_headers=None,
        error=_truncate_error(result.detail),
      )
    case "timeout" | "transport_error":
      return FailedOutcome(attempts=attempts, response_status=None, response_body=None, response_headers=None, error=_truncate_error(result.detail))
    case _:
      headers: dict[str, str] = result.headers  # type: ignore[union-attr]
      status: int = result.status  # type: ignore[union-attr]
      response_headers = _filter_response_headers(headers)
      response_body = result.body if _is_safe_content_type(headers.get("content-type", "")) else None  # type: ignore[union-attr]

      # 410: the receiver explicitly asks us to stop.
      if status == 410:
        return DeadOutcome(
          reason="http_410_gone", disable_webhook=True, attempts=attempts, response_status=410, response_body=response_body, response_headers=response_headers
        )
      if 200 <= status < 300:
        return DeliveredOutcome(attempts=attempts, response_status=status, response_body=response_body, response_headers=response_headers)
      return FailedOutcome(attempts=attempts, response_status=status, response_body=response_body, response_headers=response_headers, error=f"HTTP {status}")


def _truncate_error(message: str) -> str:
  return f"{message[:497]}..." if len(message) > 500 else message


SAFE_BODY_CONTENT_TYPE_PREFIXES = ("text/plain", "application/json")
"""Content types whose response body is persisted verbatim; others (HTML error pages, octet streams) routinely echo PII
from receiver-side error renderers (Art.32(1)(b), A.8.12)."""


def _is_safe_content_type(content_type: str) -> bool:
  lower = content_type.lower()
  return any(lower.startswith(p) for p in SAFE_BODY_CONTENT_TYPE_PREFIXES)


SAFE_RESPONSE_HEADERS = frozenset({"content-type", "content-length", "date", "x-request-id", "cf-ray"})
"""Response headers persisted for diagnostics. Set-Cookie, auth, tracing and vendor headers can carry credentials;
'server' leaks receiver infrastructure versions (A.8.12)."""


def _filter_response_headers(headers: dict[str, str]) -> dict[str, str]:
  return {k: v for k, v in headers.items() if k.lower() in SAFE_RESPONSE_HEADERS}
