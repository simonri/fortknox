"""The event outbox dispatcher (port of src/lib/events/outbox-dispatcher.ts; step E2 shadow mode, step E3 async
consumers).

Claims due deliveries from event_deliveries (claim_event_deliveries: FOR UPDATE SKIP LOCKED, a lease, the attempt count
as fencing token) and finishes them:

- A delivery the bus deferred (inline_result 'deferred': the consumer's switch said outbox on the instance that emitted
  the event) of a consumer in ASYNC_EVENT_CONSUMERS (api.common.async_event_consumers, webhooks only) is run here: the
  consumer's handle() with the dispatcher's session and the outbox id (ctx.outbox), bounded by HANDLER_TIMEOUT_MS. On
  success it is marked done (complete_event_deliveries); on a failure it goes back to pending after a backoff that
  doubles per attempt, and dead after DISPATCH_MAX_ATTEMPTS (fail_event_delivery). The decision is the delivery's,
  never this instance's switch.
- A deferred delivery of a consumer this code cannot run (a deploy of other code enqueued it) is failed, retried and
  finally dead, never marked done unrun.
- Every other delivery (shadow: the consumer already ran inline in the emitting request) is marked done without running
  anything.

With EVENT_OUTBOX_MODE off it does nothing at all.

A delivery whose lease runs out on its last attempt goes dead inside the claim's SQL, which answers claimed rows only.
The cycle reads the deliveries on their last attempt before it claims and reports, as an error, the ones the claim took
dead (report_dead_on_lease_expiry).

Transactions: the SQL functions were SECURITY DEFINER RPCs that each committed on their own. The dispatcher commits
after the claim (so a killed run keeps the attempt it was charged, which is what makes a delivery dead after 8 expired
leases), after each consumer run and after each finish. Each consumer runs in a savepoint, so one that fails leaves the
others' writes intact; after a consumer raises or times out the session is rolled back before its failure is recorded,
as a timeout can cancel it mid-statement and leave the session refusing every statement until then (the claim and the
runs before it are committed already). The TS ran up to ASYNC_CONCURRENCY consumers at once; one AsyncSession runs one statement at a
time, so they run one after another here, in input order (DECISIONS 2026-12-05, events.api.03).

Two callers: the per-minute cron (the events.dispatch actor) and the kick after an emit that enqueued something
(api.events.outbox). SKIP LOCKED keeps their claims disjoint.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.async_event_consumers import ASYNC_EVENT_CONSUMERS
from api.common.js_error import database_error_fields, prop
from api.common.logger import create_logger
from api.events import repository
from api.events.consumer_index import EventOutboxMode, event_outbox_mode
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, OutboxDeliveryContext
from api.events.repository import ClaimedDelivery

log = create_logger("event-outbox-dispatcher")

DISPATCH_BATCH_SIZE = 200
"""Deliveries claimed per round trip by the cron."""

DISPATCH_LEASE_SECONDS = 60
"""How long a claim owns its deliveries before another dispatcher may take them."""

DISPATCH_MAX_ATTEMPTS = 8
"""Claims a delivery gets before an expired lease makes it dead."""

DISPATCH_BUDGET_MS = 25_000
"""Wall-clock budget of one cycle: well inside the cron actor's time limit."""

HANDLER_TIMEOUT_MS = 20_000
"""Longest one async consumer run may take before it counts as failed (and is retried). Below the lease, so a run that
times out is failed by the claim that owns it."""

ASYNC_CONCURRENCY = 8
"""Async consumer runs at once within a batch in the TS; one at a time here (one session), see the module docstring."""

RETRY_BASE_SECONDS = 30
"""Backoff after the first failed attempt; doubles per attempt up to RETRY_MAX_SECONDS."""
RETRY_MAX_SECONDS = 3600


def retry_after_seconds(attempt: int) -> int:
  """Seconds before a delivery whose attempt-th run failed is due again: 30, 60, 120, ... up to an hour."""
  exponent = max(0, min(attempt - 1, 16))
  return min(RETRY_BASE_SECONDS * 2**exponent, RETRY_MAX_SECONDS)


def _async_by_id() -> dict[str, EventConsumer]:
  """The consumers this dispatcher runs, by id (read per cycle, so a test can swap the list)."""
  return {consumer.id: consumer for consumer in ASYNC_EVENT_CONSUMERS}


@dataclass(slots=True)
class OutboxDispatchSummary:
  mode: EventOutboxMode
  batches: int = 0
  """Claim round trips made."""
  claimed: int = 0
  completed: int = 0
  ran: int = 0
  """Deferred deliveries whose consumer ran here (succeeded or not)."""
  retried: int = 0
  """Deferred deliveries failed back to pending, to be retried after their backoff."""
  dead: int = 0
  """Deferred deliveries failed for the last time (dead)."""
  dead_on_lease_expiry: int = 0
  """Deliveries the claim took dead because their lease ran out on the last attempt."""
  oldest_age_ms: int | float | None = None
  """Age of the oldest delivery claimed (its event's age at the claim), or None with none claimed."""
  not_deployed: bool = False
  """The outbox functions are not in the database yet (code deployed before the migration)."""

  def to_dict(self) -> dict[str, Any]:
    return {
      "mode": self.mode,
      "batches": self.batches,
      "claimed": self.claimed,
      "completed": self.completed,
      "ran": self.ran,
      "retried": self.retried,
      "dead": self.dead,
      "deadOnLeaseExpiry": self.dead_on_lease_expiry,
      "oldestAgeMs": self.oldest_age_ms,
      "notDeployed": self.not_deployed,
    }


NOT_DEPLOYED_CODES = frozenset({"PGRST202", "PGRST205", "42883", "42P01"})
"""PostgREST and Postgres codes for an outbox function or table that does not exist."""


def _error_code(error: Any) -> str | None:
  if error is None:
    return None
  fields = database_error_fields(error) or error
  code = prop(fields, "code")
  return code if isinstance(code, str) and code else None


def is_outbox_not_deployed(error: Any) -> bool:
  return error is not None and (_error_code(error) or "") in NOT_DEPLOYED_CODES


class OutboxError(Exception):
  def __init__(self, step: str, error: Any) -> None:
    fields = database_error_fields(error) or error
    message = prop(fields, "message")
    code = _error_code(error)
    text_ = message if isinstance(message, str) and message else str(error) or "unknown error"
    super().__init__(f"event outbox {step} failed: {text_}{f' ({code})' if code else ''}")
    self.code = code


def _now_ms() -> float:
  return time.time() * 1000


async def dispatch_event_outbox(
  session: AsyncSession,
  *,
  batch_size: int | None = None,
  max_batches: int | None = None,
  budget_ms: int | None = None,
  now: Callable[[], float] | None = None,
) -> OutboxDispatchSummary:
  """Run one dispatch cycle: claim and finish until a claim comes back short, max_batches round trips were made or the
  budget is spent. Raises an OutboxError when a claim or a finish fails for any reason other than the outbox not being
  deployed; claimed deliveries left unfinished are claimed again when their lease runs out."""
  if event_outbox_mode() == "off":
    return await _claim_and_finish(session, batch_size, max_batches, budget_ms, now)

  last_attempt = await _deliveries_on_last_attempt(session)
  summary: OutboxDispatchSummary | None = None
  try:
    summary = await _claim_and_finish(session, batch_size, max_batches, budget_ms, now)
    return summary
  finally:
    # Also after a claim or finish that raised: the deliveries the claims of this cycle took dead are no longer live,
    # so no later cycle finds them.
    dead = await _report_dead_on_lease_expiry(session, last_attempt)
    if summary is not None:
      summary.dead_on_lease_expiry = dead


async def _claim_and_finish(
  session: AsyncSession, batch_size: int | None, max_batches: int | None, budget_ms: int | None, now: Callable[[], float] | None
) -> OutboxDispatchSummary:
  mode = event_outbox_mode()
  summary = OutboxDispatchSummary(mode=mode)
  if mode == "off":
    return summary

  size = batch_size if batch_size is not None else DISPATCH_BATCH_SIZE
  most = max_batches if max_batches is not None else float("inf")
  budget = budget_ms if budget_ms is not None else DISPATCH_BUDGET_MS
  clock = now or _now_ms
  started = clock()
  consumers = _async_by_id()

  while summary.batches < most and clock() - started < budget:
    try:
      async with session.begin_nested():
        rows = await repository.claim_event_deliveries(session, limit=size, lease_seconds=DISPATCH_LEASE_SECONDS, max_attempts=DISPATCH_MAX_ATTEMPTS)
    except Exception as error:
      if is_outbox_not_deployed(error):
        summary.not_deployed = True
        break
      raise OutboxError("claim", error) from error
    await session.commit()
    summary.batches += 1
    if not rows:
      break
    summary.claimed += len(rows)

    claimed_at = clock()
    for row in rows:
      age = claimed_at - row.created_at.timestamp() * 1000
      if summary.oldest_age_ms is None or age > summary.oldest_age_ms:
        summary.oldest_age_ms = _ms(max(0, age))

    # Deferred deliveries run their consumer; every other one already ran inline in the emitting request (shadow) and
    # is only marked done.
    deferred = [row for row in rows if row.inline_result == "deferred"]
    finished = [row for row in rows if row.inline_result != "deferred"]
    failures: list[tuple[ClaimedDelivery, str]] = []
    outcomes = [await _run_deferred(session, consumers, row) for row in deferred]
    summary.ran += sum(1 for row in deferred if row.consumer_id in consumers)
    for row, outcome in zip(deferred, outcomes, strict=True):
      if outcome is None:
        finished.append(row)
      else:
        failures.append((row, outcome))

    if finished:
      try:
        async with session.begin_nested():
          completed = await repository.complete_event_deliveries(
            session, [row.outbox_id for row in finished], [row.consumer_id for row in finished], [row.attempts for row in finished]
          )
      except Exception as error:
        raise OutboxError("complete", error) from error
      await session.commit()
      summary.completed += completed

    for row, error_text in failures:
      try:
        async with session.begin_nested():
          status = await repository.fail_event_delivery(
            session,
            outbox_id=row.outbox_id,
            consumer_id=row.consumer_id,
            attempt=row.attempts,
            error=error_text[:1000],
            retry_after_seconds=retry_after_seconds(row.attempts),
            max_attempts=DISPATCH_MAX_ATTEMPTS,
          )
      except Exception as error:
        raise OutboxError("fail", error) from error
      await session.commit()
      if status == "dead":
        summary.dead += 1
      elif status == "pending":
        summary.retried += 1
      fields: dict[str, Any] = {
        "outboxId": row.outbox_id,
        "consumerId": row.consumer_id,
        "eventType": row.event_type,
        **({"companyId": str(row.company_id)} if row.company_id is not None else {}),
        "attempt": row.attempts,
        "status": status,
        "error": error_text,
      }
      if status == "dead":
        log.error("event outbox delivery dead", Exception(error_text), fields)
      elif status == "pending":
        log.warn("event outbox delivery failed; retried after backoff", fields)
      else:
        # lease_lost: the lease ran out mid-run and a newer claim owns the delivery.
        log.warn("event outbox delivery failed after its claim was lost; the newer claim owns it", fields)

    if len(rows) < size:
      break

  return summary


def _ms(value: float) -> int | float:
  return int(value) if float(value).is_integer() else value


LEASE_EXPIRED_ERROR = "lease expired on the last attempt"
"""What claim_event_deliveries writes on a delivery it takes dead."""


async def _deliveries_on_last_attempt(session: AsyncSession) -> list[tuple[int, str]]:
  """The claimed deliveries on their last attempt: the only ones the next claim can take dead. Normally none. Best
  effort: a failed read is a warning and reports nothing, it never stops the dispatch."""
  try:
    async with session.begin_nested():
      return await repository.deliveries_on_last_attempt(session, max_attempts=DISPATCH_MAX_ATTEMPTS, limit=DISPATCH_BATCH_SIZE)
  except Exception as error:
    if not is_outbox_not_deployed(error):
      log.warn("event outbox last-attempt read failed", {"code": _error_code(error)})
    return []


async def _report_dead_on_lease_expiry(session: AsyncSession, candidates: list[tuple[int, str]]) -> int:
  """Log, once each, the deliveries of `candidates` that a claim of this cycle took dead: they are dead with the claim's
  own error text. A delivery that died in fail_event_delivery carries another text and was logged there."""
  if not candidates:
    return 0
  try:
    async with session.begin_nested():
      rows = await repository.dead_deliveries_with_error(session, list(dict.fromkeys(outbox_id for outbox_id, _ in candidates)), LEASE_EXPIRED_ERROR)
  except Exception as error:
    log.warn("event outbox dead-on-lease-expiry read failed", {"code": _error_code(error)})
    return 0
  wanted = set(candidates)
  dead = [row for row in rows if (row[0], row[1]) in wanted]
  for outbox_id, consumer_id, attempts in dead:
    log.error(
      "event outbox delivery dead",
      Exception(LEASE_EXPIRED_ERROR),
      {"outboxId": outbox_id, "consumerId": consumer_id, "attempt": attempts, "status": "dead", "error": LEASE_EXPIRED_ERROR},
    )
  return len(dead)


async def _run_deferred(session: AsyncSession, consumers: Mapping[str, EventConsumer], row: ClaimedDelivery) -> str | None:
  """Run one deferred delivery's consumer. Answers None on success, or why it failed: the consumer raised or timed out,
  or this code has no async consumer by that id."""
  consumer = consumers.get(row.consumer_id)
  if consumer is None:
    return f"no async consumer '{row.consumer_id}' in this deployment"
  if row.event_type not in consumer.event_types:
    return f"consumer '{row.consumer_id}' does not handle {row.event_type}"
  ctx = EventConsumerContext(consumer_id=consumer.id, outbox=OutboxDeliveryContext(outbox_id=int(row.outbox_id), attempt=row.attempts, session=session))
  event = ConsumerEvent(type=row.event_type, payload=row.payload)

  async def run() -> None:
    result = consumer.handle(event, ctx, session)
    if result is not None:
      await result

  try:
    async with session.begin_nested():
      await asyncio.wait_for(run(), HANDLER_TIMEOUT_MS / 1000)
  except TimeoutError:
    await session.rollback()
    return f"timed out after {HANDLER_TIMEOUT_MS} ms"
  except Exception as error:
    await session.rollback()
    return str(error)
  await session.commit()
  return None
